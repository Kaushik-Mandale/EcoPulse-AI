"""Tests for lightweight SHA-256 + pHash duplicate image detection (ImageGuard).

Recovered from reviewed commit 94e1ea6 and adapted to current origin/main:
- ward-based driver assignment (linked User ward + matching driver)
- migration 013 schema
- waste photo → location path only (no interactive general-complaint ImageGuard)
- R2 stable references preserved
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
import uuid
from unittest.mock import MagicMock
import pytest
from PIL import Image, ImageDraw
from sqlalchemy import inspect, text

from server.database.db import Base, SessionLocal, engine
from server.models.complaint import Complaint
from server.models.task import DriverTask
from server.models.user import User
from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage
import server.services.whatsapp_service as whatsapp_service_mod
from server.services.duplicate_image_service import (
    MAX_PHASH_IMAGE_PIXELS,
    _advisory_lock_key,
    acquire_duplicate_advisory_locks,
    compute_image_hashes,
    compute_phash,
    compute_sha256,
    find_duplicate_complaint,
    phash_hamming_distance,
)
from server.services.whatsapp_service import WhatsAppService
from server.services.media_storage import R2MediaStorage, set_media_storage
from server.utils.security import hash_password


def _make_test_image_bytes(*, pattern: str = "A", size=(256, 256), fmt="JPEG", quality=92) -> bytes:
    img = Image.new("RGB", (256, 256), (240, 240, 240))
    draw = ImageDraw.Draw(img)
    if pattern == "A":
        draw.rectangle([16, 16, 128, 220], fill=(20, 120, 60))
        draw.ellipse([140, 30, 240, 140], fill=(200, 60, 40))
        draw.polygon([(40, 240), (140, 160), (240, 240)], fill=(30, 80, 180))
    elif pattern == "B":
        draw.rectangle([0, 0, 255, 80], fill=(255, 220, 0))
        draw.rectangle([0, 81, 255, 170], fill=(10, 10, 10))
        draw.ellipse([20, 180, 100, 250], fill=(255, 0, 200))
    if size != (256, 256):
        img = img.resize(size, Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, format=fmt, quality=quality)
    return buf.getvalue()


@pytest.fixture
def db():
    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "sqlite":
        insp = inspect(engine)
        if "complaints" in insp.get_table_names():
            cols = {c["name"] for c in insp.get_columns("complaints")}
            with engine.connect() as conn:
                if "image_sha256" not in cols:
                    conn.execute(text("ALTER TABLE complaints ADD COLUMN image_sha256 VARCHAR(64)"))
                if "image_phash" not in cols:
                    conn.execute(text("ALTER TABLE complaints ADD COLUMN image_phash VARCHAR(32)"))
                if "duplicate_of_complaint_id" not in cols:
                    conn.execute(text("ALTER TABLE complaints ADD COLUMN duplicate_of_complaint_id INTEGER"))
                if "duplicate_match_type" not in cols:
                    conn.execute(text("ALTER TABLE complaints ADD COLUMN duplicate_match_type VARCHAR(20)"))
                if "duplicate_review_status" not in cols:
                    conn.execute(text("ALTER TABLE complaints ADD COLUMN duplicate_review_status VARCHAR(20)"))
                conn.commit()
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def sent_messages(monkeypatch):
    messages = []

    def _capture(to_phone, message_text, buttons=None, interactive=None):
        messages.append({"to": to_phone, "text": message_text, "interactive": interactive})
        return {"status": "simulated"}

    monkeypatch.setattr(WhatsAppService, "send_meta_whatsapp", staticmethod(_capture))
    monkeypatch.setattr(
        WhatsAppService,
        "send_meta_location_request",
        staticmethod(lambda to_phone, body_text: messages.append({"to": to_phone, "text": body_text, "location_request": True}) or {"status": "simulated"}),
    )
    return messages


@pytest.fixture(autouse=True)
def mocked_r2_storage():
    """Satisfy current main's private R2 requirement without live credentials."""
    mock_s3 = MagicMock()
    storage = R2MediaStorage(
        account_id="mock-account",
        bucket_name="ecopulse-media",
        access_key_id="mock-key",
        secret_access_key="mock-secret",
        s3_client=mock_s3,
    )
    set_media_storage(storage)
    yield storage, mock_s3
    set_media_storage(None)


@pytest.fixture
def ward_driver(db):
    """Eligible driver matched to Ward 12 for current main assignment rules."""
    email = f"imgguard-driver-{uuid.uuid4().hex[:8]}@test.local"
    driver = User(
        email=email,
        hashed_password=hash_password("TestPass123!"),
        full_name="ImageGuard Test Driver",
        phone=f"98{uuid.uuid4().int % 10**8:08d}",
        role="driver",
        employee_id=f"EMP-IG-{uuid.uuid4().hex[:6].upper()}",
        ward="Ward 12",
        is_active=True,
        is_locked=False,
        is_verified=True,
        account_status="active",
    )
    db.add(driver)
    db.commit()
    db.refresh(driver)
    yield driver
    db.query(DriverTask).filter(DriverTask.driver_id == driver.id).delete(synchronize_session=False)
    db.query(User).filter(User.id == driver.id).delete(synchronize_session=False)
    db.commit()


@pytest.fixture
def citizen(db, ward_driver):
    """Linked WhatsApp citizen whose profile ward is Ward 12 (assignment authority)."""
    run_id = uuid.uuid4().hex[:10]
    phone = f"91{int(run_id, 16) % 10**10:010d}"
    short_phone = phone[2:] if phone.startswith("91") and len(phone) == 12 else phone

    linked_user = User(
        email=f"imgguard-citizen-{run_id}@test.local",
        hashed_password=hash_password("TestPass123!"),
        full_name="Duplicate Test Citizen",
        phone=short_phone,
        role="citizen",
        ward="Ward 12",
        is_active=True,
        is_locked=False,
        is_verified=True,
        account_status="active",
    )
    db.add(linked_user)
    db.flush()

    c = WhatsAppCitizen(
        phone_number=phone,
        full_name="Duplicate Test Citizen",
        ward="Ward 12",
        user_id=linked_user.id,
        is_authorized=True,
        preferred_language="en",
        conversation_state="IDLE",
        pending_complaint_data=None,
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    yield c
    comp_ids = [r[0] for r in db.query(Complaint.id).filter(Complaint.whatsapp_citizen_id == c.id).all()]
    if comp_ids:
        db.query(DriverTask).filter(DriverTask.complaint_id.in_(comp_ids)).delete(synchronize_session=False)
        db.query(Complaint).filter(Complaint.id.in_(comp_ids)).delete(synchronize_session=False)
    db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.phone_number == c.phone_number).delete(synchronize_session=False)
    db.query(WhatsAppCitizen).filter(WhatsAppCitizen.id == c.id).delete(synchronize_session=False)
    db.query(User).filter(User.id == linked_user.id).delete(synchronize_session=False)
    db.commit()


def _submit_waste_with_hashes(db, citizen, *, sha256, phash, lat, lng, image_url, waste_type="Mixed Municipal Waste"):
    citizen.conversation_state = "AWAITING_LOCATION"
    citizen.pending_complaint_data = json.dumps({
        "flow": "waste",
        "image_url": image_url,
        "sha256": sha256,
        "phash": phash,
        "waste_type": waste_type,
    })
    db.commit()
    return WhatsAppService.handle_incoming_message(
        db=db,
        sender_phone=citizen.phone_number,
        message_type="location",
        latitude=lat,
        longitude=lng,
        message_id=f"wamid.dup_{uuid.uuid4().hex}",
    )


def test_missing_or_corrupt_image_bytes_handled_safely():
    assert compute_sha256(b"") is None
    assert compute_sha256(None) is None
    assert compute_phash(b"") is None
    assert compute_phash(None) is None
    assert compute_phash(b"not-a-valid-image-payload") is None
    assert phash_hamming_distance("invalid", "abcd") is None


def test_identical_images_linked_without_duplicate_driver_task(db, citizen, sent_messages):
    img_bytes = _make_test_image_bytes(pattern="A")
    sha, ph = compute_image_hashes(img_bytes)
    assert sha and ph

    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/dup_orig.jpg")
    r2 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/dup_copy.jpg")
    assert r1["status"] == "complaint_created"
    assert r2["status"] == "complaint_created"

    c1 = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()
    assert c1.duplicate_of_complaint_id is None
    assert c2.duplicate_of_complaint_id == c1.id
    assert c2.duplicate_match_type == "exact_sha256"
    assert c2.duplicate_review_status == "linked_duplicate"
    assert c2.image_url == "r2:complaints/dup_copy.jpg"

    assert db.query(DriverTask).filter(DriverTask.complaint_id == c1.id).count() == 1
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 0

    assert sha not in r2["reply"]
    assert ph not in r2["reply"]


def test_linked_duplicate_of_unassigned_canonical_remains_unassigned(db, citizen, sent_messages):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    canonical = Complaint(
        tracking_number=f"DHL-2026-W12-CAN{uuid.uuid4().hex[:5].upper()}",
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Block 12, Dhule",
        latitude=20.9042,
        longitude=74.7749,
        waste_type="Mixed Municipal Waste",
        description="Unassigned canonical complaint",
        image_url="r2:complaints/unassigned_canonical.jpg",
        image_sha256=sha,
        image_phash=ph,
        status="Pending",
    )
    db.add(canonical)
    db.commit()
    db.refresh(canonical)

    duplicate_result = _submit_waste_with_hashes(
        db,
        citizen,
        sha256=sha,
        phash=ph,
        lat=20.9042,
        lng=74.7749,
        image_url="r2:complaints/unassigned_duplicate.jpg",
    )
    assert duplicate_result["status"] == "complaint_created"
    assert duplicate_result["ticket"]
    assert duplicate_result["ticket"] in duplicate_result["reply"]
    assert sent_messages[-1]["text"] == duplicate_result["reply"]

    db.refresh(canonical)
    duplicate = db.query(Complaint).filter(
        Complaint.tracking_number == duplicate_result["ticket"]
    ).one()
    assert duplicate.duplicate_of_complaint_id == canonical.id
    assert duplicate.assigned_driver_id is None
    assert duplicate.assigned_driver_name is None
    assert db.query(DriverTask).filter(DriverTask.complaint_id == duplicate.id).count() == 0
    assert canonical.assigned_driver_id is None
    assert canonical.assigned_driver_name is None


def test_resized_compressed_image_same_location_and_category_links(db, citizen, sent_messages):
    orig = _make_test_image_bytes(pattern="A", size=(256, 256), quality=95)
    resized = _make_test_image_bytes(pattern="A", size=(128, 128), quality=55)
    sha1, ph1 = compute_image_hashes(orig)
    sha2, ph2 = compute_image_hashes(resized)
    assert sha1 != sha2
    assert ph1 and ph2

    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha1, phash=ph1, lat=20.9042, lng=74.7749, image_url="r2:complaints/phash_orig.jpg")
    r2 = _submit_waste_with_hashes(db, citizen, sha256=sha2, phash=ph2, lat=20.9043, lng=74.7750, image_url="r2:complaints/phash_resized.jpg")
    assert r1["status"] == "complaint_created"
    assert r2["status"] == "complaint_created"

    c1 = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()
    assert c2.duplicate_of_complaint_id == c1.id
    assert c2.duplicate_match_type == "probable_phash"
    assert c2.duplicate_review_status == "linked_duplicate"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 0


def test_different_images_do_not_match(db, citizen, sent_messages):
    sha_a, ph_a = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    sha_b, ph_b = compute_image_hashes(_make_test_image_bytes(pattern="B"))
    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha_a, phash=ph_a, lat=20.9042, lng=74.7749, image_url="r2:complaints/a.jpg")
    r2 = _submit_waste_with_hashes(db, citizen, sha256=sha_b, phash=ph_b, lat=20.9042, lng=74.7749, image_url="r2:complaints/b.jpg")
    c1 = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()
    assert c2.duplicate_of_complaint_id is None
    assert c2.duplicate_match_type is None
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c1.id).count() == 1
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 1


def test_similar_image_different_location_flagged_for_review(db, citizen, sent_messages):
    img = _make_test_image_bytes(pattern="A")
    sha, ph = compute_image_hashes(img)
    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/loc1.jpg")
    r2 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9500, lng=74.7749, image_url="r2:complaints/loc2.jpg")
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()
    assert c2.duplicate_of_complaint_id is None
    assert c2.duplicate_match_type == "exact_sha256"
    assert c2.duplicate_review_status == "needs_review"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 1


def test_similar_image_different_category_flagged_for_review(db, citizen, sent_messages):
    img = _make_test_image_bytes(pattern="A")
    sha, ph = compute_image_hashes(img)
    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/cat1.jpg", waste_type="Mixed Municipal Waste")
    r2 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/cat2.jpg", waste_type="Plastic Waste")
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()
    assert c2.duplicate_of_complaint_id is None
    assert c2.duplicate_match_type == "exact_sha256"
    assert c2.duplicate_review_status == "needs_review"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 1


def test_detection_window_ignores_submissions_older_than_30_days(db, citizen):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    old = Complaint(
        tracking_number=f"DHL-2026-W12-OLD{uuid.uuid4().hex[:5].upper()}",
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Old Road, Dhule",
        latitude=20.9042,
        longitude=74.7749,
        waste_type="Mixed Municipal Waste",
        description="Old complaint",
        image_url="r2:complaints/old.jpg",
        image_sha256=sha,
        image_phash=ph,
        status="Pending",
    )
    db.add(old)
    db.commit()
    old.created_at = datetime.now(timezone.utc) - timedelta(days=31)
    db.commit()

    res = find_duplicate_complaint(
        db,
        image_sha256=sha,
        image_phash=ph,
        latitude=20.9042,
        longitude=74.7749,
        category="Mixed Municipal Waste",
    )
    assert res.action == "none"
    assert res.matched_complaint is None


def test_concurrent_duplicate_checks_collapse_onto_single_canonical(db, citizen, sent_messages):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/conc0.jpg")
    canonical = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()

    def _check_once(_idx):
        local_db = SessionLocal()
        try:
            return find_duplicate_complaint(
                local_db,
                image_sha256=sha,
                image_phash=ph,
                latitude=20.9042,
                longitude=74.7749,
                category="Mixed Municipal Waste",
            )
        finally:
            local_db.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_check_once, range(4)))

    assert all(
        r.action == "link" and r.match_type == "exact_sha256" and r.matched_complaint.id == canonical.id
        for r in results
    )
    assert db.query(DriverTask).filter(DriverTask.complaint_id == canonical.id).count() == 1


def test_exact_sha256_incompatible_category_flagged_for_review(db, citizen, sent_messages):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/ecat1.jpg", waste_type="Mixed Municipal Waste")
    existing = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()
    res = find_duplicate_complaint(
        db,
        image_sha256=sha,
        image_phash=ph,
        latitude=20.9042,
        longitude=74.7749,
        category="E-Waste",
    )
    assert res.match_type == "exact_sha256"
    assert res.action == "review"
    assert res.matched_complaint.id == existing.id


def test_exact_sha256_distant_location_flagged_for_review(db, citizen, sent_messages):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/edist1.jpg")
    existing = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()
    res = find_duplicate_complaint(
        db,
        image_sha256=sha,
        image_phash=ph,
        latitude=21.1000,
        longitude=74.7749,
        category="Mixed Municipal Waste",
    )
    assert res.match_type == "exact_sha256"
    assert res.action == "review"
    assert res.matched_complaint.id == existing.id


def test_exact_sha256_missing_location_flagged_for_review(db, citizen):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    existing = Complaint(
        tracking_number=f"DHL-2026-W12-NL{uuid.uuid4().hex[:5].upper()}",
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Unknown",
        latitude=None,
        longitude=None,
        waste_type="Mixed Municipal Waste",
        description="No coords",
        image_url="r2:complaints/noloc.jpg",
        image_sha256=sha,
        image_phash=ph,
        status="Pending",
    )
    db.add(existing)
    db.commit()
    res = find_duplicate_complaint(
        db,
        image_sha256=sha,
        image_phash=ph,
        latitude=None,
        longitude=None,
        location_address="",
        category="Mixed Municipal Waste",
    )
    assert res.match_type == "exact_sha256"
    assert res.action == "review"
    assert res.matched_complaint.id == existing.id


@pytest.mark.parametrize("terminal_status", ["Completed", "Resolved", "Closed", "Rejected"])
def test_terminal_complaints_excluded_and_allow_new_driver_task(db, citizen, sent_messages, terminal_status):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    terminal = Complaint(
        tracking_number=f"DHL-2026-W12-TRM{uuid.uuid4().hex[:5].upper()}",
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Terminal St, Dhule",
        latitude=20.9042,
        longitude=74.7749,
        waste_type="Mixed Municipal Waste",
        description="Terminal",
        image_url="r2:complaints/terminal.jpg",
        image_sha256=sha,
        image_phash=ph,
        status=terminal_status,
    )
    db.add(terminal)
    db.commit()

    r = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/after_terminal.jpg")
    assert r["status"] == "complaint_created"
    c_new = db.query(Complaint).filter(Complaint.tracking_number == r["ticket"]).one()
    assert c_new.duplicate_of_complaint_id is None
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c_new.id).count() == 1


def test_advisory_locks_postgresql_dialect_sorted_and_sqlite_noop(db):
    result = acquire_duplicate_advisory_locks(db, image_sha256="abc123", image_phash="def456")
    if engine.dialect.name == "postgresql":
        assert result is True
    else:
        assert result is False
    k1 = _advisory_lock_key("ecopulse:dup_img:sha256:abc")
    k2 = _advisory_lock_key("ecopulse:dup_img:sha256:abc")
    assert k1 == k2
    assert isinstance(k1, int)


def test_tracking_number_collision_retries_and_reruns_duplicate_lookup(db, citizen, sent_messages, monkeypatch):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/retry_base.jpg")
    assert r1["status"] == "complaint_created"
    canonical = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()

    tickets = iter([f"DHL-OK-{uuid.uuid4().hex[:6].upper()}"])
    call_count = {"n": 0}

    def _flaky(ward):
        call_count["n"] += 1
        if call_count["n"] <= 2:
            return "COLLIDE-TICKET"
        return next(tickets)

    blocker = Complaint(
        tracking_number="COLLIDE-TICKET",
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Blocker",
        latitude=20.0,
        longitude=74.0,
        waste_type="Mixed Municipal Waste",
        description="blocker",
        status="Pending",
    )
    db.add(blocker)
    db.commit()

    monkeypatch.setattr(whatsapp_service_mod, "_generate_whatsapp_tracking_id", _flaky)
    r2 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/retry_dup.jpg")
    assert r2["status"] == "complaint_created"
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()
    assert c2.duplicate_of_complaint_id == canonical.id
    assert c2.duplicate_match_type == "exact_sha256"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 0


def test_oversized_image_dimensions_rejected_safely_for_phash(monkeypatch):
    small_bytes = _make_test_image_bytes(pattern="A", size=(32, 32))
    side = int(MAX_PHASH_IMAGE_PIXELS ** 0.5) + 100

    class _FakeOversizedImage:
        size = (side, side)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def convert(self, mode):
            raise AssertionError("convert() must not be called for oversized images")

    monkeypatch.setattr(Image, "open", lambda *args, **kwargs: _FakeOversizedImage())
    assert compute_phash(small_bytes) is None


def test_decompression_bomb_warning_rejected_safely_for_phash(monkeypatch):
    small_bytes = _make_test_image_bytes(pattern="A", size=(32, 32))

    def _warn_bomb(*args, **kwargs):
        import warnings as _warnings
        _warnings.warn("Image size exceeds limit", Image.DecompressionBombWarning)
        raise AssertionError("Should have been converted to error")

    monkeypatch.setattr(Image, "open", _warn_bomb)
    assert compute_phash(small_bytes) is None


def test_concurrent_phash_checks_collapse_onto_single_canonical(db, citizen, sent_messages):
    orig = _make_test_image_bytes(pattern="A", size=(256, 256), quality=95)
    resized = _make_test_image_bytes(pattern="A", size=(128, 128), quality=55)
    sha1, ph1 = compute_image_hashes(orig)
    sha2, ph2 = compute_image_hashes(resized)

    r1 = _submit_waste_with_hashes(
        db, citizen, sha256=sha1, phash=ph1, lat=20.9042, lng=74.7749,
        image_url="r2:complaints/conc_phash_0.jpg",
    )
    canonical = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()

    def _check_once(_idx):
        local_db = SessionLocal()
        try:
            return find_duplicate_complaint(
                local_db,
                image_sha256=sha2,
                image_phash=ph2,
                latitude=20.9043,
                longitude=74.7750,
                category="Mixed Municipal Waste",
            )
        finally:
            local_db.close()

    with ThreadPoolExecutor(max_workers=4) as pool:
        results = list(pool.map(_check_once, range(4)))

    assert all(
        r.action == "link" and r.match_type == "probable_phash" and r.matched_complaint.id == canonical.id
        for r in results
    )
    assert db.query(DriverTask).filter(DriverTask.complaint_id == canonical.id).count() == 1


@pytest.mark.skip(reason="Interactive general-complaint ImageGuard path intentionally not ported to current main")
def test_general_complaint_links_duplicate_without_driver_task():
    pass


def test_cross_channel_citizen_portal_to_whatsapp_duplicate_detection(db, citizen, sent_messages):
    """Citizen Portal base64 image populates hashes and detects identical/resized/compressed WhatsApp duplicates."""
    import base64
    from server.schemas.complaint import ComplaintCreate
    from server.services.complaint_service import ComplaintService
    from server.services.duplicate_image_service import compute_image_hashes

    original_bytes = _make_test_image_bytes(pattern="A", size=(256, 256), fmt="JPEG", quality=92)
    resized_bytes = _make_test_image_bytes(pattern="A", size=(128, 128), fmt="JPEG", quality=90)
    compressed_bytes = _make_test_image_bytes(pattern="A", size=(256, 256), fmt="JPEG", quality=40)

    b64_original = "data:image/jpeg;base64," + base64.b64encode(original_bytes).decode("ascii")
    portal_resp = ComplaintService.create_complaint(
        db,
        ComplaintCreate(
            location="Station Road, Dhule",
            ward="Ward 12",
            type="Mixed Municipal Waste",
            description="Portal report with inline image",
            image_url=b64_original,
            latitude=20.9042,
            longitude=74.7749,
        ),
    )
    canonical = db.query(Complaint).filter(Complaint.tracking_number == portal_resp.id).one()
    expected_sha, expected_phash = compute_image_hashes(original_bytes)
    assert canonical.image_sha256 == expected_sha
    assert canonical.image_phash == expected_phash
    assert canonical.duplicate_of_complaint_id is None

    # 1. Identical image via WhatsApp -> exact_sha256 linked duplicate, no +20 EcoCoins claim
    res_exact = _submit_waste_with_hashes(
        db, citizen,
        sha256=expected_sha, phash=expected_phash,
        lat=20.9042, lng=74.7749,
        image_url="r2:complaints/cross_exact.jpg",
    )
    c_exact = db.query(Complaint).filter(Complaint.tracking_number == res_exact["ticket"]).one()
    assert c_exact.duplicate_of_complaint_id == canonical.id
    assert c_exact.duplicate_match_type == "exact_sha256"
    assert c_exact.duplicate_review_status == "linked_duplicate"
    assert "+20 EcoCoins" not in res_exact["reply"]

    # 2. Resized image via WhatsApp -> probable_phash linked duplicate, no +20 EcoCoins claim
    sha_r, phash_r = compute_image_hashes(resized_bytes)
    res_resized = _submit_waste_with_hashes(
        db, citizen,
        sha256=sha_r, phash=phash_r,
        lat=20.9042, lng=74.7749,
        image_url="r2:complaints/cross_resized.jpg",
    )
    c_resized = db.query(Complaint).filter(Complaint.tracking_number == res_resized["ticket"]).one()
    assert c_resized.duplicate_of_complaint_id == canonical.id
    assert c_resized.duplicate_match_type == "probable_phash"
    assert c_resized.duplicate_review_status == "linked_duplicate"
    assert "+20 EcoCoins" not in res_resized["reply"]

    # 3. Compressed image via WhatsApp -> probable_phash linked duplicate, no +20 EcoCoins claim
    sha_c, phash_c = compute_image_hashes(compressed_bytes)
    res_comp = _submit_waste_with_hashes(
        db, citizen,
        sha256=sha_c, phash=phash_c,
        lat=20.9042, lng=74.7749,
        image_url="r2:complaints/cross_compressed.jpg",
    )
    c_comp = db.query(Complaint).filter(Complaint.tracking_number == res_comp["ticket"]).one()
    assert c_comp.duplicate_of_complaint_id == canonical.id
    assert c_comp.duplicate_match_type == "probable_phash"
    assert c_comp.duplicate_review_status == "linked_duplicate"
    assert "+20 EcoCoins" not in res_comp["reply"]


def test_cross_channel_r2_upload_portal_and_whatsapp_bidirectional(db, citizen, sent_messages):
    """M1: Server-side R2 hashing enables bidirectional Portal <-> WhatsApp duplicate detection."""
    import io
    from fastapi import HTTPException
    from server.schemas.complaint import ComplaintCreate
    from server.services.complaint_service import ComplaintService
    from server.services.media_storage import (
        R2MediaStorage,
        get_media_storage,
        set_media_storage,
    )

    class _FakeS3:
        def __init__(self):
            self.objects: dict[str, bytes] = {}
            self.fail_get = False

        def put_object(self, Bucket, Key, Body, ContentType):
            self.objects[Key] = Body

        def get_object(self, Bucket, Key):
            if self.fail_get:
                raise RuntimeError("simulated R2 timeout")
            if Key not in self.objects:
                err = Exception("NotFound")
                err.response = {"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}
                raise err
            return {"Body": io.BytesIO(self.objects[Key])}

    fake_s3 = _FakeS3()
    fake_storage = R2MediaStorage(
        account_id="testacct",
        bucket_name="testbucket",
        access_key_id="testkey",
        secret_access_key="testsecret",
        s3_client=fake_s3,
    )
    previous = None
    try:
        try:
            previous = get_media_storage()
        except RuntimeError:
            previous = None
        set_media_storage(fake_storage)

        def _unique_pattern_bytes(*, seed: int, size=(256, 256), quality=92) -> bytes:
            import io as _io
            from PIL import Image as _Image, ImageDraw as _Draw
            img = _Image.new("RGB", (256, 256), (seed % 200, (seed * 3) % 200, (seed * 7) % 200))
            d = _Draw.Draw(img)
            d.rectangle([seed % 80, 20, 120 + (seed % 60), 220], fill=(240, 240 - (seed % 100), 30))
            d.ellipse([100, seed % 90, 230, 160 + (seed % 70)], fill=(20, 180, 220))
            if size != (256, 256):
                img = img.resize(size)
            buf = _io.BytesIO()
            img.save(buf, format="JPEG", quality=quality)
            return buf.getvalue()

        original_bytes = _unique_pattern_bytes(seed=101, size=(256, 256), quality=92)
        resized_bytes = _unique_pattern_bytes(seed=101, size=(128, 128), quality=90)
        compressed_bytes = _unique_pattern_bytes(seed=101, size=(256, 256), quality=40)
        different_bytes = _unique_pattern_bytes(seed=212, size=(256, 256), quality=92)

        ref_orig = fake_storage.save_image(original_bytes, ".jpg", "image/jpeg")
        ref_resized = fake_storage.save_image(resized_bytes, ".jpg", "image/jpeg")
        ref_comp = fake_storage.save_image(compressed_bytes, ".jpg", "image/jpeg")
        ref_diff = fake_storage.save_image(different_bytes, ".jpg", "image/jpeg")

        sha_o, phash_o = compute_image_hashes(original_bytes)
        sha_r, phash_r = compute_image_hashes(resized_bytes)

        # 1. Portal R2 upload creates canonical complaint WITH trusted server-side hashes
        portal_canonical = ComplaintService.create_complaint(
            db,
            ComplaintCreate(
                location="Agra Road, Dhule",
                ward="Ward 12",
                type="Mixed Municipal Waste",
                description="Portal R2 canonical",
                image_url=ref_orig,
                latitude=20.9042,
                longitude=74.7749,
            ),
        )
        canonical = db.query(Complaint).filter(Complaint.tracking_number == portal_canonical.id).one()
        assert canonical.image_sha256 == sha_o
        assert canonical.image_phash == phash_o
        assert canonical.duplicate_of_complaint_id is None

        # 2. Exact duplicate: Portal R2 -> WhatsApp
        wa_exact = _submit_waste_with_hashes(
            db, citizen, sha256=sha_o, phash=phash_o,
            lat=20.9042, lng=74.7749, image_url="r2:complaints/wa_exact.jpg",
        )
        c_wa_exact = db.query(Complaint).filter(Complaint.tracking_number == wa_exact["ticket"]).one()
        assert c_wa_exact.duplicate_of_complaint_id == canonical.id
        assert c_wa_exact.duplicate_match_type == "exact_sha256"
        assert c_wa_exact.duplicate_review_status == "linked_duplicate"

        # 3. Resized duplicate across channels: Portal R2 -> WhatsApp
        wa_resized = _submit_waste_with_hashes(
            db, citizen, sha256=sha_r, phash=phash_r,
            lat=20.9042, lng=74.7749, image_url="r2:complaints/wa_resized.jpg",
        )
        c_wa_resized = db.query(Complaint).filter(Complaint.tracking_number == wa_resized["ticket"]).one()
        assert c_wa_resized.duplicate_of_complaint_id == canonical.id
        assert c_wa_resized.duplicate_match_type == "probable_phash"

        # 4. Exact duplicate: WhatsApp -> Portal R2
        portal_dup_exact = ComplaintService.create_complaint(
            db,
            ComplaintCreate(
                location="Agra Road, Dhule",
                ward="Ward 12",
                type="Mixed Municipal Waste",
                description="Portal R2 duplicate of canonical",
                image_url=ref_orig,
                latitude=20.9042,
                longitude=74.7749,
            ),
        )
        c_p_exact = db.query(Complaint).filter(Complaint.tracking_number == portal_dup_exact.id).one()
        assert c_p_exact.duplicate_of_complaint_id == canonical.id
        assert c_p_exact.duplicate_match_type == "exact_sha256"
        assert c_p_exact.duplicate_review_status == "linked_duplicate"

        # 5. Compressed duplicate across channels: Portal R2
        portal_dup_comp = ComplaintService.create_complaint(
            db,
            ComplaintCreate(
                location="Agra Road, Dhule",
                ward="Ward 12",
                type="Mixed Municipal Waste",
                description="Portal R2 compressed duplicate",
                image_url=ref_comp,
                latitude=20.9042,
                longitude=74.7749,
            ),
        )
        c_p_comp = db.query(Complaint).filter(Complaint.tracking_number == portal_dup_comp.id).one()
        assert c_p_comp.duplicate_of_complaint_id == canonical.id
        assert c_p_comp.duplicate_match_type == "probable_phash"

        # 6. Different image at same location does NOT match
        portal_diff = ComplaintService.create_complaint(
            db,
            ComplaintCreate(
                location="Agra Road, Dhule",
                ward="Ward 12",
                type="Mixed Municipal Waste",
                description="Different waste pile",
                image_url=ref_diff,
                latitude=20.9042,
                longitude=74.7749,
            ),
        )
        c_p_diff = db.query(Complaint).filter(Complaint.tracking_number == portal_diff.id).one()
        assert c_p_diff.duplicate_of_complaint_id is None
        assert c_p_diff.duplicate_match_type is None

        # 7. Same image at different location -> flagged for review (never auto-linked)
        portal_far = ComplaintService.create_complaint(
            db,
            ComplaintCreate(
                location="Sakri Road, Dhule",
                ward="Ward 8",
                type="Mixed Municipal Waste",
                description="Same photo distant location",
                image_url=ref_orig,
                latitude=20.9500,
                longitude=74.8200,
            ),
        )
        c_p_far = db.query(Complaint).filter(Complaint.tracking_number == portal_far.id).one()
        assert c_p_far.duplicate_of_complaint_id is None
        assert c_p_far.duplicate_match_type == "exact_sha256"
        assert c_p_far.duplicate_review_status == "needs_review"

        # 8. Invalid / traversal r2: reference is rejected with HTTP 400 (no arbitrary object access)
        with pytest.raises(HTTPException) as bad_ref_exc:
            ComplaintService.create_complaint(
                db,
                ComplaintCreate(
                    location="Dhule",
                    ward="Ward 12",
                    type="Mixed Municipal Waste",
                    description="Traversal attempt",
                    image_url="r2:complaints/../secrets/key.jpg",
                ),
            )
        assert bad_ref_exc.value.status_code == 400

        # 9. R2 retrieval failure degrades gracefully without crashing complaint creation
        fake_s3.fail_get = True
        degraded = ComplaintService.create_complaint(
            db,
            ComplaintCreate(
                location="Dhule",
                ward="Ward 12",
                type="Mixed Municipal Waste",
                description="R2 temporarily unreadable",
                image_url=ref_orig,
                latitude=20.9042,
                longitude=74.7749,
            ),
        )
        c_deg = db.query(Complaint).filter(Complaint.tracking_number == degraded.id).one()
        assert c_deg.image_sha256 is None
        assert c_deg.image_phash is None
    finally:
        set_media_storage(previous)


def test_whatsapp_early_duplicate_hint_recorded_without_rejecting_before_location(
    db, citizen, sent_messages, monkeypatch
):
    """M1: STEP 2 records early_duplicate_hint for review candidates instead of silently discarding."""
    import io as _io
    from PIL import Image as _Image, ImageDraw as _Draw
    img = _Image.new("RGB", (256, 256), (17, 133, 61))
    d = _Draw.Draw(img)
    d.rectangle([10, 10, 90, 240], fill=(250, 200, 10))
    d.polygon([(120, 20), (245, 130), (130, 240)], fill=(220, 40, 160))
    buf = _io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    orig_bytes = buf.getvalue()
    sha, phash = compute_image_hashes(orig_bytes)

    canonical = Complaint(
        tracking_number="EP-M1-EARLY-001",
        citizen_id=citizen.user_id,
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Station Road, Dhule",
        latitude=20.9042,
        longitude=74.7749,
        waste_type="Mixed Municipal Waste",
        description="Canonical",
        image_url="r2:complaints/early_canonical.jpg",
        image_sha256=sha,
        image_phash=phash,
        status="Pending",
    )
    db.add(canonical)
    db.commit()

    monkeypatch.setattr(
        WhatsAppService,
        "fetch_and_store_meta_media",
        staticmethod(lambda media_id, **_kw: {
            "success": True,
            "storage_ref": "r2:complaints/early_dup.jpg",
            "mime_type": "image/jpeg",
            "sha256": sha,
            "phash": phash,
            "file_size": len(orig_bytes),
            "media_id": media_id,
        }),
    )

    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_id="m1-early-dup-mid"
    )
    assert res["status"] == "awaiting_location"
    assert res["early_duplicate_hint"]["tracking_number"] == "EP-M1-EARLY-001"
    assert res["early_duplicate_hint"]["match_type"] == "exact_sha256"

    db.refresh(citizen)
    pending = json.loads(citizen.pending_complaint_data)
    assert pending["early_duplicate_hint"]["matched_complaint_id"] == canonical.id


def _make_textured_scene_bytes(seed: int = 42, size=(640, 480)) -> bytes:
    """Create a deterministic high-texture JPEG scene for ORB/pHash M2 tests."""
    import io as _io
    import numpy as _np
    from PIL import Image as _Image, ImageDraw as _Draw

    rng = _np.random.default_rng(seed)
    img = _Image.new("RGB", size, (180, 175, 165))
    draw = _Draw.Draw(img)
    for _ in range(40):
        x0 = int(rng.integers(0, size[0] - 60))
        y0 = int(rng.integers(0, size[1] - 60))
        x1 = x0 + int(rng.integers(20, 110))
        y1 = y0 + int(rng.integers(20, 90))
        col = tuple(int(c) for c in rng.integers(30, 230, size=3))
        if rng.random() > 0.5:
            draw.rectangle([x0, y0, x1, y1], fill=col, outline=(20, 20, 20))
        else:
            draw.ellipse([x0, y0, x1, y1], fill=col, outline=(40, 40, 40))
    buf = _io.BytesIO()
    img.save(buf, format="JPEG", quality=92)
    return buf.getvalue()


def test_m2_exif_transpose_normalizes_phash():
    """EXIF-rotated photo matches the upright photo's pHash after normalization."""
    import io as _io
    from PIL import Image as _Image
    from server.services.duplicate_image_service import compute_phash, phash_hamming_distance

    upright = _Image.open(_io.BytesIO(_make_textured_scene_bytes(seed=55)))
    buf_up = _io.BytesIO()
    upright.save(buf_up, format="JPEG", quality=92)
    up_bytes = buf_up.getvalue()

    # Rotate pixels 90 deg CCW and set EXIF Orientation=6 (rotate 90 deg CW on display)
    rotated_raw = upright.rotate(90, expand=True)
    exif = rotated_raw.getexif()
    exif[274] = 6  # Orientation tag
    buf_rot = _io.BytesIO()
    rotated_raw.save(buf_rot, format="JPEG", quality=92, exif=exif.tobytes())
    exif_bytes = buf_rot.getvalue()

    h_up = compute_phash(up_bytes)
    h_ex = compute_phash(exif_bytes)
    assert h_up is not None and h_ex is not None
    assert phash_hamming_distance(h_up, h_ex) <= 2


def test_m2_brightness_transforms_match_phash():
    """Brightness +40% and -35% match within existing pHash threshold."""
    import io as _io
    from PIL import Image as _Image, ImageEnhance as _Enhance
    from server.services.duplicate_image_service import compute_phash, phash_hamming_distance

    base_bytes = _make_textured_scene_bytes(seed=61)
    base_img = _Image.open(_io.BytesIO(base_bytes))
    base_ph = compute_phash(base_bytes)

    for factor in (1.4, 0.65):
        buf = _io.BytesIO()
        _Enhance.Brightness(base_img).enhance(factor).save(buf, format="JPEG", quality=90)
        ph = compute_phash(buf.getvalue())
        assert ph is not None
        assert phash_hamming_distance(base_ph, ph) <= 10


def test_m2_orb_detects_crops_and_rotations_as_review_only(db, citizen):
    """M2 ORB detects 25%/35% crop and 15/90 deg rotation as review-only (never auto-link)."""
    import io as _io
    from PIL import Image as _Image

    base_bytes = _make_textured_scene_bytes(seed=42, size=(640, 480))
    base_img = _Image.open(_io.BytesIO(base_bytes))
    base_sha, base_ph = compute_image_hashes(base_bytes)

    canonical = Complaint(
        tracking_number="EP-M2-ORB-001",
        citizen_id=citizen.user_id,
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Station Road, Dhule",
        latitude=20.9042,
        longitude=74.7749,
        waste_type="Mixed Municipal Waste",
        description="M2 ORB canonical",
        image_url="r2:complaints/m2_canonical.jpg",
        image_sha256=base_sha,
        image_phash=base_ph,
        status="Pending",
    )
    db.add(canonical)
    db.commit()

    def _to_jpg(img):
        b = _io.BytesIO()
        img.save(b, format="JPEG", quality=90)
        return b.getvalue()

    transforms = {
        "crop_25": _to_jpg(base_img.crop((80, 60, 560, 420))),
        "crop_35": _to_jpg(base_img.crop((112, 84, 528, 396))),
        "rotate_15": _to_jpg(base_img.rotate(15, expand=False)),
        "rotate_90": _to_jpg(base_img.rotate(90, expand=True)),
    }
    store = {"r2:complaints/m2_canonical.jpg": base_bytes}

    for name, q_bytes in transforms.items():
        q_sha, q_ph = compute_image_hashes(q_bytes)
        # 1. Feature flag disabled -> ORB must NOT trigger
        res_off = find_duplicate_complaint(
            db,
            image_sha256=q_sha,
            image_phash=q_ph,
            image_bytes=q_bytes,
            latitude=20.9042,
            longitude=74.7749,
            category="Mixed Municipal Waste",
            orb_enabled=False,
            candidate_bytes_loader=store.get,
        )
        assert res_off.action == "none", f"{name} should not match when ORB is disabled"

        # 2. Feature flag enabled -> conservative review-only match
        res_on = find_duplicate_complaint(
            db,
            image_sha256=q_sha,
            image_phash=q_ph,
            image_bytes=q_bytes,
            latitude=20.9042,
            longitude=74.7749,
            category="Mixed Municipal Waste",
            orb_enabled=True,
            candidate_bytes_loader=store.get,
        )
        assert res_on.match_type == "orb_feature", f"{name} expected orb_feature, got {res_on}"
        assert res_on.action == "review", f"{name} must stay review-only"
        assert res_on.matched_complaint.id == canonical.id
        assert res_on.orb_inliers is not None and res_on.orb_inliers >= 15


def test_m2_orb_rejects_unrelated_distinct_and_distant_and_preserves_tier12(db, citizen):
    """Unrelated/distinct scenes and >250m locations do not match; Tier 1/2 stay authoritative."""
    import io as _io
    from PIL import Image as _Image

    base_bytes = _make_textured_scene_bytes(seed=73, size=(640, 480))
    distinct_bytes = _make_textured_scene_bytes(seed=199, size=(640, 480))
    cropped_bytes = _io.BytesIO()
    _Image.open(_io.BytesIO(base_bytes)).crop((80, 60, 560, 420)).save(cropped_bytes, format="JPEG", quality=90)
    cropped_bytes = cropped_bytes.getvalue()

    base_sha, base_ph = compute_image_hashes(base_bytes)
    canonical = Complaint(
        tracking_number="EP-M2-SAFE-001",
        citizen_id=citizen.user_id,
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Agra Road, Dhule",
        latitude=20.9200,
        longitude=74.7900,
        waste_type="Mixed Municipal Waste",
        description="M2 safety canonical",
        image_url="r2:complaints/m2_safe.jpg",
        image_sha256=base_sha,
        image_phash=base_ph,
        status="Pending",
    )
    db.add(canonical)
    db.commit()
    store = {"r2:complaints/m2_safe.jpg": base_bytes}

    # Unrelated / distinct scene at same location -> none
    d_sha, d_ph = compute_image_hashes(distinct_bytes)
    res_dist = find_duplicate_complaint(
        db,
        image_sha256=d_sha,
        image_phash=d_ph,
        image_bytes=distinct_bytes,
        latitude=20.9200,
        longitude=74.7900,
        category="Mixed Municipal Waste",
        orb_enabled=True,
        candidate_bytes_loader=store.get,
    )
    assert res_dist.action == "none"

    # Transformed duplicate beyond 250m -> not matched by ORB
    c_sha, c_ph = compute_image_hashes(cropped_bytes)
    res_far = find_duplicate_complaint(
        db,
        image_sha256=c_sha,
        image_phash=c_ph,
        image_bytes=cropped_bytes,
        latitude=20.9600,
        longitude=74.8400,
        category="Mixed Municipal Waste",
        orb_enabled=True,
        candidate_bytes_loader=store.get,
    )
    assert res_far.action == "none"

    # Exact SHA-256 must NOT be overridden by ORB
    res_exact = find_duplicate_complaint(
        db,
        image_sha256=base_sha,
        image_phash=base_ph,
        image_bytes=base_bytes,
        latitude=20.9200,
        longitude=74.7900,
        category="Mixed Municipal Waste",
        orb_enabled=True,
        candidate_bytes_loader=lambda _ref: (_ for _ in ()).throw(AssertionError("ORB must not run on SHA hit")),
    )
    assert res_exact.match_type == "exact_sha256"
    assert res_exact.action == "link"

    # Candidate fetch failure (returns None) degrades gracefully
    res_r2_fail = find_duplicate_complaint(
        db,
        image_sha256=c_sha,
        image_phash=c_ph,
        image_bytes=cropped_bytes,
        latitude=20.9200,
        longitude=74.7900,
        category="Mixed Municipal Waste",
        orb_enabled=True,
        candidate_bytes_loader=lambda _ref: None,
    )
    assert res_r2_fail.action == "none"

    # Empty / invalid image bytes degrade gracefully
    res_empty = find_duplicate_complaint(
        db,
        image_sha256=None,
        image_phash=None,
        image_bytes=b"",
        latitude=20.9200,
        longitude=74.7900,
        orb_enabled=True,
    )
    assert res_empty.action == "none"


def test_m2_orb_graceful_fallback_when_opencv_missing(db, citizen, monkeypatch):
    """When OpenCV is unavailable, find_duplicate_complaint falls back to SHA-256/pHash cleanly."""
    from server.services import duplicate_image_service as dis

    monkeypatch.setattr(dis, "_load_cv2_and_numpy", lambda: (None, None))
    base_bytes = _make_textured_scene_bytes(seed=88, size=(320, 240))
    base_sha, base_ph = compute_image_hashes(base_bytes)

    res = find_duplicate_complaint(
        db,
        image_sha256=base_sha,
        image_phash=base_ph,
        image_bytes=base_bytes,
        latitude=20.9042,
        longitude=74.7749,
        orb_enabled=True,
    )
    assert res.action == "none"


def test_m2_orb_default_config_is_disabled_and_caps_candidates():
    """Verify safe defaults: ORB disabled by default, min_inliers >= 15, max_candidates == 10."""
    from server.utils.config import config

    assert config.DUPLICATE_IMAGE_ORB_ENABLED is False
    assert config.DUPLICATE_IMAGE_ORB_MIN_INLIERS >= 15
    assert config.DUPLICATE_IMAGE_ORB_MAX_CANDIDATES == 10


def test_m2_1_query_orb_features_extracted_once_across_candidates(db, citizen, monkeypatch):
    """Query image ORB features must be extracted exactly once per find_duplicate_complaint call."""
    from server.services import duplicate_image_service as dis

    query_bytes = _make_textured_scene_bytes(seed=101, size=(480, 360))
    q_sha, q_ph = compute_image_hashes(query_bytes)

    cand_map: dict[str, bytes] = {}
    for idx in range(5):
        c_bytes = _make_textured_scene_bytes(seed=200 + idx, size=(480, 360))
        ref = f"r2:complaints/m21_cand_{idx}.jpg"
        cand_map[ref] = c_bytes
        c_sha, c_ph = compute_image_hashes(c_bytes)
        db.add(
            Complaint(
                tracking_number=f"ECP-M21-{idx}",
                whatsapp_citizen_id=citizen.id,
                location_address="Station Road, Dhule",
                ward="Ward 12",
                waste_type="Mixed Municipal Waste",
                description=f"Candidate {idx}",
                image_url=ref,
                image_sha256=c_sha,
                image_phash=c_ph,
                latitude=20.9042,
                longitude=74.7749,
                status="Submitted",
            )
        )
    db.commit()

    extract_counts = {"query": 0, "candidate": 0}
    orig_extract = dis._extract_orb_features

    def counting_extract(cv2, np, content, orb=None):
        if content == query_bytes:
            extract_counts["query"] += 1
        else:
            extract_counts["candidate"] += 1
        return orig_extract(cv2, np, content, orb=orb)

    monkeypatch.setattr(dis, "_extract_orb_features", counting_extract)

    # Query has distinct noise-based texture so it never collides with candidate rectangle scenes.
    res = find_duplicate_complaint(
        db,
        image_sha256=q_sha,
        image_phash=q_ph,
        image_bytes=query_bytes,
        latitude=20.9042,
        longitude=74.7749,
        category="Mixed Municipal Waste",
        orb_enabled=True,
        candidate_bytes_loader=lambda ref: cand_map.get(ref),
    )
    assert extract_counts["query"] == 1
    assert extract_counts["candidate"] == 5
    assert res.action in ("none", "review")


def test_m2_1_orb_prefetch_runs_before_advisory_lock_and_skips_on_tier12_hit(db, citizen, monkeypatch):
    """On PostgreSQL, candidate R2 fetches happen before advisory lock acquisition and never on SHA/pHash hits."""
    from server.services import duplicate_image_service as dis

    base_bytes = _make_textured_scene_bytes(seed=301, size=(480, 360))
    b_sha, b_ph = compute_image_hashes(base_bytes)
    query_bytes = _make_textured_scene_bytes(seed=302, size=(480, 360))
    q_sha, q_ph = compute_image_hashes(query_bytes)

    ref = "r2:complaints/m21_lock_cand.jpg"
    db.add(
        Complaint(
            tracking_number="ECP-M21-LOCK-1",
            whatsapp_citizen_id=citizen.id,
            location_address="Agra Road, Dhule",
            ward="Ward 12",
            waste_type="Mixed Municipal Waste",
            description="Lock order canonical",
            image_url=ref,
            image_sha256=b_sha,
            image_phash=b_ph,
            latitude=20.9042,
            longitude=74.7749,
            status="Submitted",
        )
    )
    db.commit()

    events: list[str] = []

    def fake_lock(session, *, image_sha256=None, image_phash=None):
        events.append("lock_acquired")
        return True

    def fake_loader(image_url: str):
        events.append(f"fetch:{image_url}")
        return base_bytes if image_url == ref else None

    monkeypatch.setattr(dis, "acquire_duplicate_advisory_locks", fake_lock)

    class _DialectProxy:
        def __init__(self, real_dialect):
            self._real = real_dialect
            self.name = "postgresql"

        def __getattr__(self, item):
            return getattr(self._real, item)

    class _BindProxy:
        def __init__(self, real_bind):
            self._real = real_bind
            self.dialect = _DialectProxy(real_bind.dialect)

        def __getattr__(self, item):
            return getattr(self._real, item)

    class _SessionProxy:
        def __init__(self, real_session):
            self._real = real_session

        def get_bind(self, *args, **kwargs):
            return _BindProxy(self._real.get_bind(*args, **kwargs))

        def query(self, *args, **kwargs):
            return _NoForUpdateQuery(self._real.query(*args, **kwargs))

        def __getattr__(self, item):
            return getattr(self._real, item)

    class _NoForUpdateQuery:
        def __init__(self, inner):
            self._inner = inner

        def with_for_update(self):
            events.append("for_update")
            return self

        def __getattr__(self, name):
            attr = getattr(self._inner, name)
            if callable(attr):
                def _wrapped(*args, **kwargs):
                    out = attr(*args, **kwargs)
                    if type(out) is type(self._inner):
                        return _NoForUpdateQuery(out)
                    return out
                return _wrapped
            return attr

    proxy_db = _SessionProxy(db)

    # 1. Miss on Tier 1/2 -> fetch happens BEFORE lock_acquired and FOR UPDATE
    find_duplicate_complaint(
        proxy_db,
        image_sha256=q_sha,
        image_phash=q_ph,
        image_bytes=query_bytes,
        latitude=20.9042,
        longitude=74.7749,
        category="Mixed Municipal Waste",
        orb_enabled=True,
        candidate_bytes_loader=fake_loader,
    )
    assert f"fetch:{ref}" in events
    assert "lock_acquired" in events
    assert events.index(f"fetch:{ref}") < events.index("lock_acquired")
    assert events.count(f"fetch:{ref}") == 1

    # 2. Tier 1 exact SHA hit -> ZERO candidate fetches
    events.clear()
    res_hit = find_duplicate_complaint(
        proxy_db,
        image_sha256=b_sha,
        image_phash=b_ph,
        image_bytes=base_bytes,
        latitude=20.9042,
        longitude=74.7749,
        category="Mixed Municipal Waste",
        orb_enabled=True,
        candidate_bytes_loader=fake_loader,
    )
    assert res_hit.match_type == "exact_sha256"
    assert res_hit.action == "link"
    assert not any(e.startswith("fetch:") for e in events)


def test_m2_1_compare_query_against_candidates_matches_pairwise():
    """Batch ORB helper returns identical (good_matches, inliers) to pairwise calls."""
    from server.services.duplicate_image_service import (
        compare_query_against_candidates_orb,
        compute_orb_similarity,
    )

    query = _make_textured_scene_bytes(seed=401, size=(480, 360))
    c1 = _make_textured_scene_bytes(seed=401, size=(480, 360))
    c2 = _make_textured_scene_bytes(seed=402, size=(480, 360))
    batch = compare_query_against_candidates_orb(query, [c1, c2, None])
    assert batch[0] == compute_orb_similarity(query, c1)
    assert batch[1] == compute_orb_similarity(query, c2)
    assert batch[2] == (0, 0)
