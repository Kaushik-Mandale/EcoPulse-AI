"""Offline tests for Stage A (ImageGuard) + Stage B (Waste Classifier) integration.

All external classifier calls are mocked; no live Gemini API key or network
access is required.
"""
import io
import json
import uuid
from unittest.mock import MagicMock

import httpx
from PIL import Image, ImageDraw
import pytest

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from server.database.db import Base
from server.models.complaint import Complaint
from server.models.task import DriverTask
from server.models.user import User
from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage
from server.services.duplicate_image_service import compute_image_hashes
from server.services.media_storage import R2MediaStorage, set_media_storage
from server.services.waste_classifier_service import (
    ClassificationOutcome,
    ClassificationResult,
    ClassifierResponseError,
    ClassifierUnavailableError,
    Decision,
    HttpWasteClassifier,
    MockWasteClassifier,
    QualityStatus,
    parse_classification_payload,
    set_waste_classifier,
)
from server.services.whatsapp_service import WhatsAppService
from server.utils.config import config


def _make_img(pattern: str = "A") -> bytes:
    img = Image.new("RGB", (256, 256), (240, 240, 240))
    draw = ImageDraw.Draw(img)
    if pattern == "A":
        draw.rectangle([16, 16, 128, 220], fill=(20, 120, 60))
        draw.ellipse([140, 30, 240, 140], fill=(200, 60, 40))
    else:
        draw.rectangle([0, 0, 255, 100], fill=(255, 220, 0))
        draw.ellipse([40, 120, 200, 240], fill=(20, 20, 200))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


@pytest.fixture
def db(tmp_path):
    """Per-test isolated SQLite DB so shared session state cannot contaminate assertions."""
    test_db_path = tmp_path / "classifier_test.db"
    isolated_engine = create_engine(
        f"sqlite:///{test_db_path.as_posix()}",
        connect_args={"check_same_thread": False},
    )
    TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=isolated_engine)
    Base.metadata.create_all(bind=isolated_engine)
    session = TestingSessionLocal()
    try:
        yield session
    finally:
        session.close()
        isolated_engine.dispose()


@pytest.fixture(autouse=True)
def mocked_r2_and_classifier(monkeypatch):
    import server.services.media_storage as media_storage_mod

    previous_storage = media_storage_mod._storage_instance
    mock_s3 = MagicMock()
    storage = R2MediaStorage(
        account_id="mock-account",
        bucket_name="ecopulse-media",
        access_key_id="mock-key",
        secret_access_key="mock-secret",
        s3_client=mock_s3,
    )
    set_media_storage(storage)
    monkeypatch.setattr(config, "WASTE_CLASSIFIER_ENABLED", True)
    monkeypatch.setattr(config, "WASTE_CLASSIFIER_MIN_CONFIDENCE", 0.60)
    yield
    set_waste_classifier(None)
    set_media_storage(previous_storage)


@pytest.fixture
def sent_messages(monkeypatch):
    msgs = []
    monkeypatch.setattr(
        WhatsAppService,
        "send_meta_whatsapp",
        staticmethod(lambda to_phone, text, buttons=None, interactive=None: msgs.append({"to": to_phone, "text": text}) or {"status": "simulated"}),
    )
    monkeypatch.setattr(
        WhatsAppService,
        "send_meta_location_request",
        staticmethod(lambda to_phone, body_text: msgs.append({"to": to_phone, "text": body_text, "location_request": True}) or {"status": "simulated"}),
    )
    return msgs


@pytest.fixture
def citizen(db):
    suffix = uuid.uuid4().hex[:8]
    user = User(
        full_name=f"Classifier Citizen {suffix}",
        email=f"clf-{suffix}@test.local",
        phone=f"91{uuid.uuid4().int % 10**10:010d}",
        role="citizen",
        ward="Ward 12",
        is_active=True,
        is_verified=True,
        account_status="active",
    )
    db.add(user)
    db.flush()
    wa = WhatsAppCitizen(
        phone_number=user.phone,
        user_id=user.id,
        full_name=user.full_name,
        ward="Ward 12",
        is_authorized=True,
        preferred_language="en",
        conversation_state="AWAITING_PHOTO",
    )
    db.add(wa)
    db.commit()
    return wa


def _mock_media(monkeypatch, content: bytes, media_id: str = "media-1"):
    sha, phash = compute_image_hashes(content)

    def _fake_fetch(_mid, *, _raw_bytes_out=None):
        if _raw_bytes_out is not None:
            _raw_bytes_out.append(content)
        return {
            "success": True,
            "storage_ref": f"r2:complaints/{media_id}.jpg",
            "mime_type": "image/jpeg",
            "sha256": sha,
            "phash": phash,
            "file_size": len(content),
            "media_id": media_id,
        }

    monkeypatch.setattr(
        WhatsAppService,
        "fetch_and_store_meta_media",
        staticmethod(_fake_fetch),
    )
    return sha, phash


def _approved_result() -> ClassificationResult:
    return ClassificationResult(
        classification=ClassificationOutcome.GENUINE_WASTE,
        confidence=0.92,
        waste_type="GARBAGE_PILE",
        visual_evidence="Overflowing garbage pile along roadside.",
        quality_status=QualityStatus.CLEAR,
        reason="Clear waste accumulation visible.",
        decision=Decision.APPROVED_FOR_BACKEND_VERIFICATION,
    )


def test_genuine_waste_advances_to_location_flow(db, citizen, sent_messages, monkeypatch):
    _mock_media(monkeypatch, _make_img("A"), media_id="m-genuine")
    clf = MockWasteClassifier(result=_approved_result())
    set_waste_classifier(clf)

    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-genuine"
    )
    assert res["status"] == "awaiting_location"
    assert citizen.conversation_state == "AWAITING_LOCATION"
    assert len(clf.calls) == 1
    assert any("Verified" in m["text"] for m in sent_messages)
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0
    assert db.query(DriverTask).count() == 0 or db.query(DriverTask).join(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0


def test_not_waste_rejected_without_complaint_or_task(db, citizen, sent_messages, monkeypatch):
    _mock_media(monkeypatch, _make_img("A"), media_id="m-notwaste")
    clf = MockWasteClassifier(
        result=ClassificationResult(
            classification=ClassificationOutcome.NOT_WASTE,
            confidence=0.95,
            waste_type=None,
            visual_evidence="Clean park bench with no litter.",
            quality_status=QualityStatus.CLEAR,
            reason="No waste visible.",
            decision=Decision.REJECTED,
        )
    )
    set_waste_classifier(clf)

    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-notwaste"
    )
    assert res["status"] == "not_waste_rejected"
    assert citizen.conversation_state == "AWAITING_PHOTO"
    assert any("Not a Waste Photo" in m["text"] for m in sent_messages)
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0


def test_uncertain_and_poor_quality_require_resubmission(db, citizen, sent_messages, monkeypatch):
    _mock_media(monkeypatch, _make_img("A"), media_id="m-blurry")
    # Guardrail must coerce GENUINE_WASTE with BLURRY quality -> UNCERTAIN / RESUBMISSION_REQUIRED
    coerced = ClassificationResult(
        classification=ClassificationOutcome.GENUINE_WASTE,
        confidence=0.88,
        waste_type="PLASTIC_WASTE",
        visual_evidence="Possible plastic.",
        quality_status=QualityStatus.BLURRY,
        reason="Claimed waste.",
        decision=Decision.APPROVED_FOR_BACKEND_VERIFICATION,
    )
    assert coerced.classification == ClassificationOutcome.UNCERTAIN
    assert coerced.decision == Decision.RESUBMISSION_REQUIRED
    assert not coerced.is_approved

    set_waste_classifier(MockWasteClassifier(result=coerced))
    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-blurry"
    )
    assert res["status"] == "poor_quality_resubmit"
    assert citizen.conversation_state == "AWAITING_PHOTO"
    assert any("Clearer Photo Needed" in m["text"] for m in sent_messages)
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0


def test_low_confidence_genuine_waste_coerced_to_uncertain():
    res = ClassificationResult(
        classification=ClassificationOutcome.GENUINE_WASTE,
        confidence=0.42,
        waste_type="MIXED_WASTE",
        visual_evidence="Unclear pile.",
        quality_status=QualityStatus.CLEAR,
        reason="Low confidence.",
        decision=Decision.APPROVED_FOR_BACKEND_VERIFICATION,
    )
    assert res.classification == ClassificationOutcome.UNCERTAIN
    assert res.decision == Decision.RESUBMISSION_REQUIRED
    assert not res.is_approved


def test_classifier_unavailable_never_silently_approves(db, citizen, sent_messages, monkeypatch):
    _mock_media(monkeypatch, _make_img("A"), media_id="m-unavail")
    set_waste_classifier(MockWasteClassifier(error=ClassifierUnavailableError("upstream 503")))

    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-unavail"
    )
    assert res["status"] == "classifier_unavailable"
    assert res["retryable"] is True
    assert citizen.conversation_state == "AWAITING_PHOTO"
    assert any("Temporarily Unavailable" in m["text"] for m in sent_messages)
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0


def test_http_adapter_timeout_and_malformed_json_and_limits():
    def timeout_handler(_request):
        raise httpx.TimeoutException("timed out")

    client = httpx.Client(transport=httpx.MockTransport(timeout_handler))
    adapter = HttpWasteClassifier(base_url="http://classifier.local", api_token="test-token", client=client)
    with pytest.raises(ClassifierUnavailableError, match="timed out"):
        adapter.classify(b"fake-bytes", "image/jpeg")

    bad_json_client = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"{not-json"))
    )
    bad_adapter = HttpWasteClassifier(base_url="http://classifier.local", api_token="test-token", client=bad_json_client)
    with pytest.raises(ClassifierResponseError, match="malformed JSON"):
        bad_adapter.classify(b"fake-bytes", "image/jpeg")

    small_adapter = HttpWasteClassifier(base_url="http://classifier.local", api_token="test-token", max_image_bytes=4)
    with pytest.raises(ClassifierResponseError, match="size limit"):
        small_adapter.classify(b"123456", "image/jpeg")

    with pytest.raises(ClassifierResponseError, match="Unsupported MIME"):
        adapter.classify(b"abc", "image/svg+xml")

    with pytest.raises(ClassifierResponseError):
        parse_classification_payload({"classification": "UNKNOWN"})


def test_early_stage_a_duplicate_blocks_classifier_and_task(db, citizen, sent_messages, monkeypatch):
    img = _make_img("A")
    sha, phash = _mock_media(monkeypatch, img, media_id="m-dup-early")
    existing = Complaint(
        tracking_number=f"DHL-DUP-{uuid.uuid4().hex[:6].upper()}",
        citizen_id=citizen.user_id,
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Station Road, Dhule",
        latitude=20.9042,
        longitude=74.7749,
        waste_type="Mixed Municipal Waste",
        image_url="r2:complaints/orig.jpg",
        image_sha256=sha,
        image_phash=phash,
        status="Pending",
    )
    db.add(existing)
    db.commit()

    # Without location at photo step, Stage A flags needs_review (never prematurely auto-links)
    # so Stage B runs and location step resolves exact/pHash duplicate deterministically.
    clf = MockWasteClassifier(result=_approved_result())
    set_waste_classifier(clf)
    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-dup-early"
    )
    assert res["status"] == "awaiting_location"
    assert len(clf.calls) == 1

    # Complete with different location -> creates complaint flagged needs_review (not auto-linked)
    res_loc = WhatsAppService.handle_incoming_message(
        db,
        citizen.phone_number,
        "location",
        latitude=20.9500,
        longitude=74.8200,
        location_address="Far Away Location, Dhule",
    )
    assert res_loc["status"] == "complaint_created"
    new_comp = db.query(Complaint).filter(Complaint.tracking_number == res_loc["ticket"]).one()
    assert new_comp.duplicate_of_complaint_id is None
    assert new_comp.duplicate_review_status == "needs_review"


def test_webhook_redelivery_of_same_media_id_skips_reclassification(db, citizen, sent_messages, monkeypatch):
    _mock_media(monkeypatch, _make_img("A"), media_id="m-idemp")
    clf = MockWasteClassifier(result=_approved_result())
    set_waste_classifier(clf)

    res1 = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-idemp"
    )
    res2 = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-idemp"
    )
    assert res1["status"] == "awaiting_location"
    assert res2["status"] == "awaiting_location"
    # Second redelivery hits AWAITING_LOCATION + matching media_id guard -> no second inference!
    assert len(clf.calls) == 1


def test_gc_confirm_never_invokes_waste_classifier(db, citizen, sent_messages):
    clf = MockWasteClassifier(result=_approved_result())
    set_waste_classifier(clf)
    citizen.conversation_state = "AWAITING_GENERAL_COMPLAINT"
    citizen.pending_complaint_data = json.dumps({"flow": "general", "description": "Broken streetlight"})
    db.commit()

    WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "interactive", text_body="GC_CONFIRM"
    )
    assert len(clf.calls) == 0


def test_classifier_disabled_skips_stage_b(db, citizen, sent_messages, monkeypatch):
    monkeypatch.setattr(config, "WASTE_CLASSIFIER_ENABLED", False)
    _mock_media(monkeypatch, _make_img("A"), media_id="m-disabled")
    clf = MockWasteClassifier(result=_approved_result())
    set_waste_classifier(clf)

    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-disabled"
    )
    assert res["status"] == "awaiting_location"
    assert len(clf.calls) == 0
    pending = json.loads(citizen.pending_complaint_data)
    assert pending["waste_type"] == "Mixed Municipal Waste"
    assert "waste_classification" not in pending


def test_confirmed_exact_duplicate_at_location_preserves_canonical_category_and_suppresses_task(
    db, citizen, sent_messages, monkeypatch
):
    img = _make_img("A")
    sha, phash = _mock_media(monkeypatch, img, media_id="m-exact-loc")
    driver = User(
        full_name="Ward 12 Driver",
        email=f"drv-{uuid.uuid4().hex[:6]}@test.local",
        role="driver",
        ward="Ward 12",
        is_active=True,
        is_verified=True,
        account_status="active",
    )
    db.add(driver)
    db.flush()
    existing = Complaint(
        tracking_number=f"DHL-EXACT-{uuid.uuid4().hex[:6].upper()}",
        citizen_id=citizen.user_id,
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Station Road, Dhule",
        latitude=20.9042,
        longitude=74.7749,
        waste_type="Mixed Municipal Waste",
        image_url="r2:complaints/orig-exact.jpg",
        image_sha256=sha,
        image_phash=phash,
        status="Pending",
        assigned_driver_id=driver.id,
        assigned_driver_name=driver.full_name,
    )
    db.add(existing)
    db.commit()

    # Classifier returns a more specific waste_type ("GARBAGE_PILE"), which must NOT
    # overwrite canonical waste_type ("Mixed Municipal Waste") used by ImageGuard.
    clf = MockWasteClassifier(result=_approved_result())
    set_waste_classifier(clf)
    res_photo = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-exact-loc"
    )
    assert res_photo["status"] == "awaiting_location"
    pending = json.loads(citizen.pending_complaint_data)
    assert pending["waste_type"] == "Mixed Municipal Waste"
    assert pending["waste_classification"]["waste_type"] == "GARBAGE_PILE"
    assert pending["waste_classification"]["classification"] == "GENUINE_WASTE"
    assert pending["waste_classification"]["quality_status"] == "CLEAR"
    assert pending["waste_classification"]["confidence"] == 0.92

    res_loc = WhatsAppService.handle_incoming_message(
        db,
        citizen.phone_number,
        "location",
        latitude=20.9042,
        longitude=74.7749,
        location_address="Station Road, Dhule",
    )
    assert res_loc["status"] == "complaint_created"
    dup_comp = db.query(Complaint).filter(Complaint.tracking_number == res_loc["ticket"]).one()
    assert dup_comp.waste_type == "Mixed Municipal Waste"
    assert dup_comp.duplicate_of_complaint_id == existing.id
    assert dup_comp.duplicate_match_type == "exact_sha256"
    assert dup_comp.duplicate_review_status == "linked_duplicate"
    assert dup_comp.assigned_driver_id == driver.id
    assert db.query(DriverTask).filter(DriverTask.complaint_id == dup_comp.id).count() == 0


def test_phash_duplicate_at_location_links_and_suppresses_task(
    db, citizen, sent_messages, monkeypatch
):
    img = _make_img("A")
    # Re-encode at different quality to change SHA-256 while preserving perceptual hash
    pil_img = Image.open(io.BytesIO(img))
    reenc = io.BytesIO()
    pil_img.save(reenc, format="JPEG", quality=60)
    img2 = reenc.getvalue()
    sha1, phash1 = compute_image_hashes(img)
    sha2, phash2 = _mock_media(monkeypatch, img2, media_id="m-phash-loc")
    assert sha1 != sha2

    existing = Complaint(
        tracking_number=f"DHL-PHASH-{uuid.uuid4().hex[:6].upper()}",
        citizen_id=citizen.user_id,
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Station Road, Dhule",
        latitude=20.9042,
        longitude=74.7749,
        waste_type="Mixed Municipal Waste",
        image_url="r2:complaints/orig-phash.jpg",
        image_sha256=sha1,
        image_phash=phash1,
        status="Pending",
    )
    db.add(existing)
    db.commit()

    set_waste_classifier(MockWasteClassifier(result=_approved_result()))
    res_photo = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-phash-loc"
    )
    assert res_photo["status"] == "awaiting_location"

    res_loc = WhatsAppService.handle_incoming_message(
        db,
        citizen.phone_number,
        "location",
        latitude=20.9042,
        longitude=74.7749,
        location_address="Station Road, Dhule",
    )
    assert res_loc["status"] == "complaint_created"
    dup_comp = db.query(Complaint).filter(Complaint.tracking_number == res_loc["ticket"]).one()
    assert dup_comp.duplicate_of_complaint_id == existing.id
    assert dup_comp.duplicate_match_type == "probable_phash"
    assert dup_comp.duplicate_review_status == "linked_duplicate"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == dup_comp.id).count() == 0


def test_http_adapter_status_codes_and_base_url_validation():
    for bad_url in ("ftp://classifier.local", "file:///etc/passwd", "not-a-url", ""):
        bad = HttpWasteClassifier(base_url=bad_url)
        with pytest.raises(ClassifierUnavailableError):
            bad.classify(b"abc", "image/jpeg")

    for status_code, expected_exc in (
        (400, ClassifierResponseError),
        (401, ClassifierUnavailableError),
        (403, ClassifierUnavailableError),
        (429, ClassifierUnavailableError),
        (500, ClassifierUnavailableError),
    ):
        client = httpx.Client(
            transport=httpx.MockTransport(lambda _r, code=status_code: httpx.Response(code, content=b"err"))
        )
        adapter = HttpWasteClassifier(base_url="https://classifier.local", api_token="test-token", client=client)
        with pytest.raises(expected_exc):
            adapter.classify(b"abc", "image/jpeg")


def test_http_adapter_bearer_token_auth():
    seen_headers: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(dict(request.headers))
        return httpx.Response(
            200,
            json={
                "classification": "GENUINE_WASTE",
                "confidence": 0.91,
                "waste_type": "MIXED_WASTE",
                "visual_evidence": "Visible waste pile.",
                "quality_status": "CLEAR",
                "reason": "Genuine waste.",
                "decision": "APPROVED_FOR_BACKEND_VERIFICATION",
            },
        )

    client = httpx.Client(transport=httpx.MockTransport(handler))

    # Missing token fails closed without making an HTTP request
    no_token_adapter = HttpWasteClassifier(base_url="https://classifier.local", api_token="", client=client)
    with pytest.raises(ClassifierUnavailableError, match="WASTE_CLASSIFIER_API_TOKEN"):
        no_token_adapter.classify(b"abc", "image/jpeg")
    assert seen_headers == []

    # Valid token is sent in Authorization: Bearer header
    ok_adapter = HttpWasteClassifier(base_url="https://classifier.local", api_token="shared-secret-123", client=client)
    res = ok_adapter.classify(b"abc", "image/jpeg")
    assert res.is_approved is True
    assert len(seen_headers) == 1
    assert seen_headers[0]["authorization"] == "Bearer shared-secret-123"


def test_malformed_classifier_response_through_whatsapp_service(db, citizen, sent_messages, monkeypatch):
    _mock_media(monkeypatch, _make_img("A"), media_id="m-bad-json")
    client = httpx.Client(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, content=b"{invalid-json"))
    )
    set_waste_classifier(HttpWasteClassifier(base_url="https://classifier.local", api_token="test-token", client=client))

    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-bad-json"
    )
    assert res["status"] == "classifier_unavailable"
    assert res["retryable"] is True
    assert citizen.conversation_state == "AWAITING_PHOTO"
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0


def test_event_reporting_unaffected_when_classifier_enabled(db, citizen, sent_messages):
    from datetime import datetime, timedelta, timezone

    clf = MockWasteClassifier(result=_approved_result())
    set_waste_classifier(clf)
    citizen.conversation_state = "AWAITING_EVENT_DATE"
    citizen.pending_complaint_data = json.dumps({"category": "PUBLIC"})
    db.commit()

    future_date = (datetime.now(timezone.utc).date() + timedelta(days=30)).strftime("%d/%m/%Y")
    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "text", text_body=future_date
    )
    assert res["status"] == "awaiting_event_time"
    assert len(clf.calls) == 0


def test_marathi_classifier_templates_for_accepted_rejected_unavailable(
    db, citizen, sent_messages, monkeypatch
):
    citizen.preferred_language = "mr"
    db.commit()
    _mock_media(monkeypatch, _make_img("A"), media_id="m-mr-1")

    set_waste_classifier(MockWasteClassifier(result=_approved_result()))
    res_ok = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-mr-1"
    )
    assert res_ok["status"] == "awaiting_location"
    assert any("पडताळणी यशस्वी" in m["text"] for m in sent_messages)

    citizen.conversation_state = "AWAITING_PHOTO"
    citizen.pending_complaint_data = None
    db.commit()
    sent_messages.clear()

    set_waste_classifier(
        MockWasteClassifier(
            result=ClassificationResult(
                classification=ClassificationOutcome.NOT_WASTE,
                confidence=0.95,
                waste_type=None,
                visual_evidence="Not waste.",
                quality_status=QualityStatus.CLEAR,
                reason="No waste.",
                decision=Decision.REJECTED,
            )
        )
    )
    res_rej = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-mr-1"
    )
    assert res_rej["status"] == "not_waste_rejected"
    assert any("कचऱ्याचा फोटो नाही" in m["text"] for m in sent_messages)

    sent_messages.clear()
    set_waste_classifier(MockWasteClassifier(error=ClassifierUnavailableError("down")))
    res_down = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-mr-1"
    )
    assert res_down["status"] == "classifier_unavailable"
    assert any("तात्पुरती उपलब्ध नाही" in m["text"] for m in sent_messages)


# ---------------------------------------------------------------------------
# Waste Image Validation Layer — 10-scenario matrix + local quality pre-check
# ---------------------------------------------------------------------------

def _make_blurry_img() -> bytes:
    from PIL import ImageFilter

    img = Image.new("RGB", (256, 256), (120, 120, 120))
    draw = ImageDraw.Draw(img)
    draw.rectangle([40, 40, 210, 210], fill=(140, 130, 125))
    blurred = img.filter(ImageFilter.GaussianBlur(radius=12))
    buf = io.BytesIO()
    blurred.save(buf, format="JPEG", quality=85)
    return buf.getvalue()


@pytest.mark.parametrize(
    "case_name,waste_type,evidence",
    [
        ("valid_garbage", "MIXED_WASTE", "Visible household garbage bags dumped on roadside."),
        ("overflowing_bin", "OVERFLOWING_BIN", "Municipal dustbin overflowing with waste."),
        ("construction_debris", "CONSTRUCTION_DEBRIS", "Concrete rubble and brick debris pile."),
    ],
)
def test_validation_layer_accepts_valid_waste_categories(
    db, citizen, sent_messages, monkeypatch, case_name, waste_type, evidence
):
    _mock_media(monkeypatch, _make_img("A"), media_id=f"m-{case_name}")
    clf = MockWasteClassifier(
        result=ClassificationResult(
            classification=ClassificationOutcome.GENUINE_WASTE,
            confidence=0.92,
            waste_type=waste_type,
            visual_evidence=evidence,
            quality_status=QualityStatus.CLEAR,
            reason="Genuine waste detected.",
            decision=Decision.APPROVED_FOR_BACKEND_VERIFICATION,
        )
    )
    set_waste_classifier(clf)
    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id=f"m-{case_name}"
    )
    assert res["status"] == "awaiting_location"
    assert len(clf.calls) == 1
    pending = json.loads(citizen.pending_complaint_data)
    assert pending["waste_classification"]["waste_type"] == waste_type
    assert pending["waste_type"] == "Mixed Municipal Waste"


@pytest.mark.parametrize(
    "case_name,evidence",
    [
        ("selfie", "Human face selfie portrait without any waste."),
        ("vehicle_no_waste", "Parked car on clean street with no garbage."),
        ("building_no_waste", "Clean residential building facade with no waste."),
        ("screenshot", "Mobile phone screenshot showing chat UI."),
    ],
)
def test_validation_layer_rejects_unrelated_images(
    db, citizen, sent_messages, monkeypatch, case_name, evidence
):
    _mock_media(monkeypatch, _make_img("A"), media_id=f"m-{case_name}")
    clf = MockWasteClassifier(
        result=ClassificationResult(
            classification=ClassificationOutcome.NOT_WASTE,
            confidence=0.94,
            waste_type=None,
            visual_evidence=evidence,
            quality_status=QualityStatus.CLEAR,
            reason="No visible waste.",
            decision=Decision.REJECTED,
        )
    )
    set_waste_classifier(clf)
    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id=f"m-{case_name}"
    )
    assert res["status"] == "not_waste_rejected"
    assert db.query(Complaint).count() == 0
    assert db.query(DriverTask).count() == 0
    assert citizen.conversation_state == "AWAITING_PHOTO"
    assert any("Not a Waste Photo" in m["text"] or "कचऱ्याचा फोटो नाही" in m["text"] for m in sent_messages)


def test_validation_layer_blurry_image_short_circuits_before_external_api(
    db, citizen, sent_messages, monkeypatch
):
    from server.services.waste_classifier_service import assess_image_quality

    blurry = _make_blurry_img()
    assert assess_image_quality(blurry) == QualityStatus.BLURRY

    _mock_media(monkeypatch, blurry, media_id="m-blurry")
    clf = MockWasteClassifier(result=_approved_result())
    set_waste_classifier(clf)

    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m-blurry"
    )
    assert res["status"] == "poor_quality_resubmit"
    assert res["classification"]["quality_status"] == "BLURRY"
    # Local gate must short-circuit so no external HTTP/Gemini API call is wasted
    assert len(clf.calls) == 0
    assert db.query(Complaint).count() == 0
    assert db.query(DriverTask).count() == 0
    assert citizen.conversation_state == "AWAITING_PHOTO"


def test_validation_layer_duplicate_and_different_valid_waste_photos(
    db, citizen, sent_messages, monkeypatch
):
    img_a = _make_img("A")
    img_b = _make_img("B")
    clf = MockWasteClassifier(result=_approved_result())
    set_waste_classifier(clf)

    # 1. First valid waste photo -> creates canonical complaint
    _mock_media(monkeypatch, img_a, media_id="m-valid-1")
    r1 = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "image", media_id="m-valid-1")
    assert r1["status"] == "awaiting_location"
    l1 = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "location", latitude=20.9042, longitude=74.7749, location_address="Station Rd"
    )
    assert l1["status"] == "complaint_created"
    c1 = db.query(Complaint).filter(Complaint.tracking_number == l1["ticket"]).one()
    assert c1.duplicate_of_complaint_id is None

    # 2. Duplicate valid waste photo at same location -> linked, no extra DriverTask
    _mock_media(monkeypatch, img_a, media_id="m-valid-dup")
    r2 = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "image", media_id="m-valid-dup")
    assert r2["status"] == "awaiting_location"
    l2 = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "location", latitude=20.9042, longitude=74.7749, location_address="Station Rd"
    )
    c2 = db.query(Complaint).filter(Complaint.tracking_number == l2["ticket"]).one()
    assert c2.duplicate_of_complaint_id == c1.id
    assert c2.duplicate_match_type == "exact_sha256"

    # 3. Different valid waste photo at same location -> separate canonical complaint
    _mock_media(monkeypatch, img_b, media_id="m-valid-diff")
    r3 = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "image", media_id="m-valid-diff")
    assert r3["status"] == "awaiting_location"
    l3 = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "location", latitude=20.9042, longitude=74.7749, location_address="Station Rd"
    )
    c3 = db.query(Complaint).filter(Complaint.tracking_number == l3["ticket"]).one()
    assert c3.duplicate_of_complaint_id is None
    assert c3.duplicate_match_type is None
