import io
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from server.main import app
from server.services.media_storage import (
    MediaObjectNotFoundError,
    R2MediaStorage,
    UnsupportedMediaReferenceError,
    get_media_storage,
    normalize_complaint_image_reference,
    normalize_presigned_r2_url,
    set_media_storage,
)
from server.utils.config import config

client = TestClient(app)
SAMPLE_JPEG = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00"
    b"\x01\x00\x01\x00\x00" + b"\x00" * 100
)


@pytest.fixture(autouse=True)
def reset_storage_instance():
    set_media_storage(None)
    yield
    set_media_storage(None)


@pytest.fixture
def r2_storage():
    mock_s3 = MagicMock()
    mock_s3.generate_presigned_url.return_value = "https://r2.test/signed"
    storage = R2MediaStorage(
        account_id="test-account",
        bucket_name="ecopulse-test",
        access_key_id="mock-key",
        secret_access_key="mock-secret",
        s3_client=mock_s3,
    )
    return storage, mock_s3


def _not_found_error():
    error = Exception("object missing")
    error.response = {
        "Error": {"Code": "NoSuchKey"},
        "ResponseMetadata": {"HTTPStatusCode": 404},
    }
    return error


def test_r2_missing_credentials_fail_closed():
    with pytest.raises(ValueError, match="R2_ACCOUNT_ID"):
        R2MediaStorage(
            account_id="",
            bucket_name="",
            access_key_id="",
            secret_access_key="",
        )


def test_storage_provider_refuses_local_or_supabase_fallback(monkeypatch):
    monkeypatch.setenv("MEDIA_STORAGE_BACKEND", "local")
    with pytest.raises(RuntimeError, match="must be set to 'r2'"):
        get_media_storage()

    monkeypatch.setenv("MEDIA_STORAGE_BACKEND", "supabase")
    with pytest.raises(RuntimeError, match="must be set to 'r2'"):
        get_media_storage()


def test_r2_upload_returns_stable_private_reference(r2_storage):
    storage, mock_s3 = r2_storage
    reference = storage.save_image(SAMPLE_JPEG, ".jpg", "image/jpeg", "wa-media-id")

    assert reference.startswith("r2:complaints/wa_")
    assert reference.endswith(".jpg")
    mock_s3.put_object.assert_called_once()
    assert mock_s3.put_object.call_args.kwargs["Bucket"] == "ecopulse-test"
    assert mock_s3.put_object.call_args.kwargs["Body"] == SAMPLE_JPEG
    assert mock_s3.put_object.call_args.kwargs["ContentType"] == "image/jpeg"
    mock_s3.generate_presigned_url.assert_not_called()


def test_r2_presigned_url_normalizes_to_stable_reference(r2_storage):
    storage, mock_s3 = r2_storage
    presigned_url = (
        f"{storage.endpoint_url}/{storage.bucket_name}/complaints/wa_photo.jpg"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        "&X-Amz-Credential=test-credential"
        "&X-Amz-Signature=test-signature"
    )

    reference = storage.normalize_storage_reference(presigned_url)

    assert reference == "r2:complaints/wa_photo.jpg"
    assert len(reference) <= 255
    assert "X-Amz-" not in reference
    mock_s3.generate_presigned_url.assert_not_called()


def test_unsigned_and_signed_r2_urls_normalize_to_same_stable_reference(r2_storage):
    storage, mock_s3 = r2_storage
    set_media_storage(storage)
    object_key = "complaints/wa_photo.jpg"

    unsigned_url = f"{storage.endpoint_url}/{storage.bucket_name}/{object_key}"
    signed_url = (
        unsigned_url
        + "?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        "&X-Amz-Signature=test-only-signature"
    )

    assert normalize_presigned_r2_url(unsigned_url) == f"r2:{object_key}"
    assert normalize_presigned_r2_url(signed_url) == f"r2:{object_key}"
    mock_s3.generate_presigned_url.assert_not_called()


def test_unconfigured_external_url_is_rejected_at_persistence_boundary(r2_storage):
    storage, mock_s3 = r2_storage
    set_media_storage(storage)

    with pytest.raises(UnsupportedMediaReferenceError):
        normalize_presigned_r2_url("https://example.com/complaints/photo.jpg")

    with pytest.raises(UnsupportedMediaReferenceError):
        normalize_complaint_image_reference(
            "supabase:complaints/legacy.jpg",
            max_length=255,
        )
    mock_s3.generate_presigned_url.assert_not_called()


def test_r2_rejects_foreign_presigned_url_normalization(r2_storage):
    storage, _ = r2_storage
    presigned_url = (
        "https://untrusted.example.test/ecopulse-test/complaints/photo.jpg"
        "?X-Amz-Signature=test-signature"
    )

    with pytest.raises(UnsupportedMediaReferenceError):
        storage.normalize_storage_reference(presigned_url)


def test_complaint_image_reference_rejects_external_and_oversized_values(r2_storage):
    storage, _ = r2_storage
    set_media_storage(storage)

    with pytest.raises(UnsupportedMediaReferenceError):
        normalize_complaint_image_reference(
            "https://untrusted.example.test/complaints/photo.jpg",
            max_length=255,
        )

    with pytest.raises(UnsupportedMediaReferenceError):
        normalize_complaint_image_reference(
            "r2:private/photo.jpg",
            max_length=255,
        )

    with pytest.raises(UnsupportedMediaReferenceError):
        normalize_complaint_image_reference(
            f"r2:complaints/{'a' * 260}.jpg",
            max_length=255,
        )


def test_r2_rejects_unsupported_extensions(r2_storage):
    storage, _ = r2_storage
    with pytest.raises(ValueError, match="Unsupported media extension"):
        storage.save_image(b"not an image", ".exe", "application/octet-stream")


def test_r2_retrieves_and_deletes_by_stable_reference(r2_storage):
    storage, mock_s3 = r2_storage
    reference = "r2:complaints/test.jpg"
    mock_s3.get_object.return_value = {"Body": io.BytesIO(b"stored")}

    assert storage.get_object(reference) == b"stored"
    storage.delete_object(reference)

    mock_s3.get_object.assert_called_once_with(
        Bucket="ecopulse-test",
        Key="complaints/test.jpg",
    )
    mock_s3.delete_object.assert_called_once_with(
        Bucket="ecopulse-test",
        Key="complaints/test.jpg",
    )


def test_r2_missing_object_is_reported_as_unavailable(r2_storage):
    storage, mock_s3 = r2_storage
    mock_s3.head_object.side_effect = _not_found_error()

    with pytest.raises(MediaObjectNotFoundError):
        storage.get_url("r2:complaints/missing.jpg")
    mock_s3.generate_presigned_url.assert_not_called()


def test_r2_legacy_reference_is_not_resolved_or_signed(r2_storage):
    storage, mock_s3 = r2_storage

    with pytest.raises(UnsupportedMediaReferenceError):
        storage.get_url("supabase:complaints/legacy.jpg")

    mock_s3.head_object.assert_not_called()
    mock_s3.generate_presigned_url.assert_not_called()


def test_r2_presigned_urls_are_short_lived_and_require_existing_object(r2_storage):
    storage, mock_s3 = r2_storage
    mock_s3.head_object.return_value = {}

    resolved = storage.get_url("r2:complaints/photo.jpg", expires_in=3600)

    assert resolved == "https://r2.test/signed"
    mock_s3.head_object.assert_called_once_with(
        Bucket="ecopulse-test",
        Key="complaints/photo.jpg",
    )
    mock_s3.generate_presigned_url.assert_called_once_with(
        "get_object",
        Params={"Bucket": "ecopulse-test", "Key": "complaints/photo.jpg"},
        ExpiresIn=R2MediaStorage.PRESIGNED_URL_TTL_SECONDS,
    )


def test_r2_upload_route_persists_reference_not_public_url(r2_storage):
    storage, mock_s3 = r2_storage
    set_media_storage(storage)

    response = client.post(
        "/api/uploads",
        files={"file": ("photo.jpg", SAMPLE_JPEG, "image/jpeg")},
    )

    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["url"].startswith("r2:complaints/img_")
    assert payload["filename"].endswith(".jpg")
    mock_s3.put_object.assert_called_once()
    mock_s3.generate_presigned_url.assert_not_called()


def test_production_requires_r2_and_rejects_public_url(monkeypatch):
    monkeypatch.setenv("ENV", "production")
    monkeypatch.setenv("SECRET_KEY", "a" * 40)
    monkeypatch.setenv("CORS_ORIGINS", "https://example.test")
    monkeypatch.setenv("MEDIA_STORAGE_BACKEND", "r2")
    monkeypatch.setenv("R2_ACCOUNT_ID", "test-account")
    monkeypatch.setenv("R2_BUCKET_NAME", "test-bucket")
    monkeypatch.setenv("R2_ACCESS_KEY_ID", "test-key")
    monkeypatch.setenv("R2_SECRET_ACCESS_KEY", "test-secret")
    monkeypatch.setenv("R2_PUBLIC_URL", "https://public.example.test")

    with pytest.raises(RuntimeError, match="R2_PUBLIC_URL"):
        config.validate_production_settings()

    monkeypatch.delenv("R2_PUBLIC_URL")
    monkeypatch.setenv("ENV", "test")
    config.reload()
