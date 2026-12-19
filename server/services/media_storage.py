import hashlib
import logging
import os
import time
import uuid
from abc import ABC, abstractmethod
from typing import Any, Optional
from urllib.parse import unquote, urlsplit

from server.utils.config import config

logger = logging.getLogger(__name__)


class MediaReferenceError(Exception):
    """Base error for a stored media reference that cannot be resolved."""


class MediaObjectNotFoundError(MediaReferenceError):
    """The referenced object does not exist in private R2 storage."""


class UnsupportedMediaReferenceError(MediaReferenceError):
    """The reference is not a supported stable R2 object reference."""


class BaseMediaStorage(ABC):
    @abstractmethod
    def save_image(
        self,
        content: bytes,
        extension: str,
        mime_type: str,
        media_id: Optional[str] = None,
    ) -> str:
        """Store an image and return its stable database reference."""

    @abstractmethod
    def get_url(self, storage_ref: str, expires_in: int = 900) -> str:
        """Resolve an authorized stable reference to a temporary access URL."""


class R2MediaStorage(BaseMediaStorage):
    """Private Cloudflare R2 storage with stable references and signed retrieval."""

    REF_PREFIX = "r2:"
    PRESIGNED_URL_TTL_SECONDS = 900
    ALLOWED_EXTENSIONS = {".jpg", ".jpeg", ".png", ".webp"}

    def __init__(
        self,
        account_id: Optional[str] = None,
        endpoint_url: Optional[str] = None,
        bucket_name: Optional[str] = None,
        access_key_id: Optional[str] = None,
        secret_access_key: Optional[str] = None,
        prefix: str = "complaints",
        s3_client: Optional[Any] = None,
    ):
        self.account_id = (
            account_id if account_id is not None
            else (getattr(config, "R2_ACCOUNT_ID", "") or os.getenv("R2_ACCOUNT_ID", ""))
        ).strip()
        self.endpoint_url = (
            endpoint_url if endpoint_url is not None
            else (getattr(config, "R2_ENDPOINT_URL", "") or os.getenv("R2_ENDPOINT_URL", ""))
        ).strip()
        if not self.endpoint_url and self.account_id:
            self.endpoint_url = f"https://{self.account_id}.r2.cloudflarestorage.com"

        self.bucket_name = (
            bucket_name if bucket_name is not None
            else (getattr(config, "R2_BUCKET_NAME", "") or os.getenv("R2_BUCKET_NAME", ""))
        ).strip()
        self.access_key_id = (
            access_key_id if access_key_id is not None
            else (getattr(config, "R2_ACCESS_KEY_ID", "") or os.getenv("R2_ACCESS_KEY_ID", ""))
        ).strip()
        self.secret_access_key = (
            secret_access_key if secret_access_key is not None
            else (getattr(config, "R2_SECRET_ACCESS_KEY", "") or os.getenv("R2_SECRET_ACCESS_KEY", ""))
        ).strip()
        self.prefix = prefix.strip().strip("/")

        if s3_client is not None:
            self.s3_client = s3_client
            return

        missing = [
            name for name, value in (
                ("R2_ACCOUNT_ID", self.account_id),
                ("R2_BUCKET_NAME", self.bucket_name),
                ("R2_ACCESS_KEY_ID", self.access_key_id),
                ("R2_SECRET_ACCESS_KEY", self.secret_access_key),
            ) if not value
        ]
        if missing:
            raise ValueError(
                "Cloudflare R2 configuration is incomplete: " + ", ".join(missing)
            )

        try:
            import boto3
            from botocore.config import Config as BotoConfig

            self.s3_client = boto3.client(
                "s3",
                endpoint_url=self.endpoint_url,
                aws_access_key_id=self.access_key_id,
                aws_secret_access_key=self.secret_access_key,
                region_name="auto",
                config=BotoConfig(
                    signature_version="s3v4",
                    s3={"addressing_style": "path"},
                ),
            )
        except ImportError as err:
            raise RuntimeError(
                "boto3 is required for Cloudflare R2 storage."
            ) from err

    @staticmethod
    def _is_not_found(exc: Exception) -> bool:
        response = getattr(exc, "response", {})
        error = response.get("Error", {}) if isinstance(response, dict) else {}
        metadata = (
            response.get("ResponseMetadata", {})
            if isinstance(response, dict) else {}
        )
        return (
            error.get("Code") in {"404", "NoSuchKey", "NotFound"}
            or metadata.get("HTTPStatusCode") == 404
        )

    def _object_key(self, storage_ref: str) -> str:
        if not isinstance(storage_ref, str) or not storage_ref.startswith(self.REF_PREFIX):
            raise UnsupportedMediaReferenceError(
                "Media reference is not a supported R2 object reference."
            )
        key = storage_ref[len(self.REF_PREFIX):]
        if (
            not key
            or key.startswith("/")
            or any(part in {"", ".", ".."} for part in key.split("/"))
        ):
            raise UnsupportedMediaReferenceError(
                "Media reference is not a valid R2 object reference."
            )
        return key

    def normalize_storage_reference(self, reference: str) -> str:
        """Convert an R2 object URL to its stable reference without retaining query credentials."""
        if not isinstance(reference, str) or not reference.strip():
            raise UnsupportedMediaReferenceError(
                "Media reference is not a supported R2 object reference."
            )

        reference = reference.strip()
        if reference.startswith(self.REF_PREFIX):
            self._object_key(reference)
            return reference

        parsed = urlsplit(reference)
        endpoint = urlsplit(self.endpoint_url)
        if (
            parsed.scheme.lower() != "https"
            or parsed.username is not None
            or parsed.password is not None
            or parsed.fragment
        ):
            raise UnsupportedMediaReferenceError(
                "Media URL does not belong to the configured private R2 endpoint."
            )

        host = parsed.netloc.casefold()
        endpoint_host = endpoint.netloc.casefold()
        account_host = (
            f"{self.account_id}.r2.cloudflarestorage.com"
            if self.account_id else ""
        ).casefold()
        virtual_host = (
            f"{self.bucket_name}.{account_host}"
            if self.bucket_name and account_host else ""
        )
        if host not in {endpoint_host, account_host, virtual_host}:
            raise UnsupportedMediaReferenceError(
                "Media URL does not belong to the configured private R2 endpoint."
            )

        endpoint_path = endpoint.path.rstrip("/")
        path = parsed.path
        if host == virtual_host:
            object_key = unquote(path.lstrip("/"))
        elif endpoint_path:
            if not path.startswith(f"{endpoint_path}/"):
                raise UnsupportedMediaReferenceError(
                    "Media URL does not match the configured R2 endpoint path."
                )
            path = path[len(endpoint_path):]
            bucket_prefix = f"/{self.bucket_name}/"
            if not path.startswith(bucket_prefix):
                raise UnsupportedMediaReferenceError(
                    "Media URL does not identify an object in the configured R2 bucket."
                )
            object_key = unquote(path[len(bucket_prefix):])
        else:
            bucket_prefix = f"/{self.bucket_name}/"
            if not path.startswith(bucket_prefix):
                raise UnsupportedMediaReferenceError(
                    "Media URL does not identify an object in the configured R2 bucket."
                )
            object_key = unquote(path[len(bucket_prefix):])
        storage_ref = f"{self.REF_PREFIX}{object_key}"
        normalized_key = self._object_key(storage_ref)
        if self.prefix and not normalized_key.startswith(f"{self.prefix}/"):
            raise UnsupportedMediaReferenceError(
                "Media URL does not identify an object in the complaint image prefix."
            )
        return storage_ref

    def save_image(
        self,
        content: bytes,
        extension: str,
        mime_type: str,
        media_id: Optional[str] = None,
    ) -> str:
        ext = extension.strip().lower()
        if not ext.startswith("."):
            ext = f".{ext}"
        if ext not in self.ALLOWED_EXTENSIONS:
            raise ValueError(f"Unsupported media extension '{ext}' for R2 storage.")

        timestamp = int(time.time())
        unique_token = uuid.uuid4().hex[:12]
        if media_id:
            safe_hash = hashlib.sha256(media_id.encode("utf-8")).hexdigest()[:8]
            filename = f"wa_{timestamp}_{safe_hash}_{unique_token}{ext}"
        else:
            filename = f"img_{timestamp}_{unique_token}{ext}"
        object_key = f"{self.prefix}/{filename}" if self.prefix else filename

        try:
            self.s3_client.put_object(
                Bucket=self.bucket_name,
                Key=object_key,
                Body=content,
                ContentType=mime_type,
            )
        except Exception as exc:
            logger.error(
                "[R2 STORAGE] Upload failed for %s: %s",
                object_key,
                type(exc).__name__,
            )
            raise RuntimeError(
                f"Failed to store media in Cloudflare R2: {type(exc).__name__}"
            ) from exc

        return f"{self.REF_PREFIX}{object_key}"

    def _generate_presigned_url(
        self, object_key: str, expires_in: int = PRESIGNED_URL_TTL_SECONDS
    ) -> str:
        ttl = min(max(int(expires_in), 1), self.PRESIGNED_URL_TTL_SECONDS)
        try:
            return self.s3_client.generate_presigned_url(
                "get_object",
                Params={"Bucket": self.bucket_name, "Key": object_key},
                ExpiresIn=ttl,
            )
        except Exception as exc:
            logger.error(
                "[R2 STORAGE] Presigned URL generation failed for %s: %s",
                object_key,
                type(exc).__name__,
            )
            raise RuntimeError(
                f"Failed to generate R2 presigned URL: {type(exc).__name__}"
            ) from exc

    def get_object(self, storage_ref: str) -> bytes:
        object_key = self._object_key(storage_ref)
        try:
            response = self.s3_client.get_object(
                Bucket=self.bucket_name,
                Key=object_key,
            )
            return response["Body"].read()
        except Exception as exc:
            if self._is_not_found(exc):
                raise MediaObjectNotFoundError(
                    "The referenced R2 object does not exist."
                ) from None
            logger.error(
                "[R2 STORAGE] Retrieval failed for %s: %s",
                object_key,
                type(exc).__name__,
            )
            raise RuntimeError(
                f"Failed to retrieve media from R2: {type(exc).__name__}"
            ) from exc

    def delete_object(self, storage_ref: str) -> None:
        object_key = self._object_key(storage_ref)
        try:
            self.s3_client.delete_object(
                Bucket=self.bucket_name,
                Key=object_key,
            )
        except Exception as exc:
            logger.error(
                "[R2 STORAGE] Deletion failed for %s: %s",
                object_key,
                type(exc).__name__,
            )
            raise RuntimeError(
                f"Failed to delete media from R2: {type(exc).__name__}"
            ) from exc

    def get_url(self, storage_ref: str, expires_in: int = PRESIGNED_URL_TTL_SECONDS) -> str:
        object_key = self._object_key(storage_ref)
        try:
            self.s3_client.head_object(
                Bucket=self.bucket_name,
                Key=object_key,
            )
        except Exception as exc:
            if self._is_not_found(exc):
                raise MediaObjectNotFoundError(
                    "The referenced R2 object does not exist."
                ) from None
            logger.error(
                "[R2 STORAGE] Existence check failed for %s: %s",
                object_key,
                type(exc).__name__,
            )
            raise RuntimeError(
                f"Failed to verify media in R2: {type(exc).__name__}"
            ) from exc
        return self._generate_presigned_url(object_key, expires_in)


_storage_instance: Optional[BaseMediaStorage] = None


def get_media_storage() -> BaseMediaStorage:
    """Return the sole supported media provider; never fall back to local storage."""
    global _storage_instance
    if _storage_instance is None:
        backend = (
            os.getenv("MEDIA_STORAGE_BACKEND")
            or getattr(config, "MEDIA_STORAGE_BACKEND", "")
        ).strip().lower()
        if backend != "r2":
            raise RuntimeError(
                "MEDIA_STORAGE_BACKEND must be set to 'r2'; no storage fallback is available."
            )
        _storage_instance = R2MediaStorage()
    return _storage_instance


def normalize_presigned_r2_url(reference: str) -> str:
    """Strip R2 signing parameters from legacy pending media URLs before persistence."""
    if not isinstance(reference, str) or not reference.strip():
        raise UnsupportedMediaReferenceError(
            "Media reference is not a supported R2 object reference."
        )

    reference = reference.strip()
    if reference.startswith(R2MediaStorage.REF_PREFIX):
        storage = get_media_storage()
        if not isinstance(storage, R2MediaStorage):
            raise UnsupportedMediaReferenceError(
                "Stable media references require the configured R2 storage provider."
            )
        storage._object_key(reference)
        normalized_key = storage._object_key(reference)
        if storage.prefix and not normalized_key.startswith(f"{storage.prefix}/"):
            raise UnsupportedMediaReferenceError(
                "Media reference does not identify an object in the complaint image prefix."
            )
        return reference

    storage = get_media_storage()
    if not isinstance(storage, R2MediaStorage):
        raise UnsupportedMediaReferenceError(
            "Media URLs can only be normalized by the configured R2 storage provider."
        )
    return storage.normalize_storage_reference(reference)


def normalize_complaint_image_reference(reference: str, max_length: int) -> str:
    """Validate a complaint image reference at the database persistence boundary."""
    storage = get_media_storage()
    if not isinstance(storage, R2MediaStorage):
        raise UnsupportedMediaReferenceError(
            "Complaint images require the configured private R2 storage provider."
        )

    stable_reference = storage.normalize_storage_reference(reference)
    object_key = storage._object_key(stable_reference)
    if (
        storage.prefix != "complaints"
        or not object_key.startswith("complaints/")
        or "?" in object_key
        or "#" in object_key
        or "x-amz-signature" in stable_reference.casefold()
    ):
        raise UnsupportedMediaReferenceError(
            "Media reference is not a valid complaint image object."
        )
    if len(stable_reference) > max_length:
        raise UnsupportedMediaReferenceError(
            "Complaint image reference exceeds the database column limit."
        )
    return stable_reference


def set_media_storage(storage: Optional[BaseMediaStorage]) -> None:
    """Override the R2 provider in tests or controlled application setup."""
    global _storage_instance
    _storage_instance = storage
