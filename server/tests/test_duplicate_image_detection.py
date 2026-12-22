"""Tests for lightweight SHA-256 + pHash duplicate image detection."""
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
import io
import json
import uuid
from unittest.mock import MagicMock
import pytest
from PIL import Image, ImageDraw
from sqlalchemy import inspect, text
from sqlalchemy.exc import IntegrityError

from server.database.db import Base, SessionLocal, engine
from server.models.complaint import Complaint
from server.models.task import DriverTask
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
    return messages


@pytest.fixture
def citizen(db):
    run_id = uuid.uuid4().hex[:10]
    phone = f"91{int(run_id, 16) % 10**10:010d}"
    c = WhatsAppCitizen(
        phone_number=phone,
        full_name="Duplicate Test Citizen",
        ward="Ward 12",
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
    assert c2.image_url == "r2:complaints/dup_copy.jpg"  # evidence preserved

    # Only ONE driver task created for the canonical incident
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c1.id).count() == 1
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 0

    # Hashes never exposed to citizens
    assert sha not in r2["reply"]
    assert ph not in r2["reply"]


def test_resized_compressed_image_same_location_and_category_links(db, citizen, sent_messages):
    orig = _make_test_image_bytes(pattern="A", size=(256, 256), quality=95)
    resized = _make_test_image_bytes(pattern="A", size=(128, 128), quality=55)
    sha1, ph1 = compute_image_hashes(orig)
    sha2, ph2 = compute_image_hashes(resized)
    assert sha1 != sha2
    assert phash_hamming_distance(ph1, ph2) <= 10

    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha1, phash=ph1, lat=20.9042, lng=74.7749, image_url="r2:complaints/p_orig.jpg")
    r2 = _submit_waste_with_hashes(db, citizen, sha256=sha2, phash=ph2, lat=20.9043, lng=74.7750, image_url="r2:complaints/p_resized.jpg")
    c1 = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()

    assert c2.duplicate_of_complaint_id == c1.id
    assert c2.duplicate_match_type == "probable_phash"
    assert c2.duplicate_review_status == "linked_duplicate"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 0


def test_different_images_do_not_match(db, citizen, sent_messages):
    sha_a, ph_a = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    sha_b, ph_b = compute_image_hashes(_make_test_image_bytes(pattern="B"))

    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha_a, phash=ph_a, lat=20.9042, lng=74.7749, image_url="r2:complaints/diff_a.jpg")
    r2 = _submit_waste_with_hashes(db, citizen, sha256=sha_b, phash=ph_b, lat=20.9042, lng=74.7749, image_url="r2:complaints/diff_b.jpg")
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()
    assert c2.duplicate_of_complaint_id is None
    assert c2.duplicate_review_status is None
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 1


def test_similar_image_different_location_flagged_for_review(db, citizen, sent_messages):
    orig = _make_test_image_bytes(pattern="A", size=(256, 256), quality=95)
    resized = _make_test_image_bytes(pattern="A", size=(128, 128), quality=60)
    sha1, ph1 = compute_image_hashes(orig)
    sha2, ph2 = compute_image_hashes(resized)

    _submit_waste_with_hashes(db, citizen, sha256=sha1, phash=ph1, lat=20.9042, lng=74.7749, image_url="r2:complaints/loc1.jpg")
    # ~5 km away
    r2 = _submit_waste_with_hashes(db, citizen, sha256=sha2, phash=ph2, lat=20.9542, lng=74.8249, image_url="r2:complaints/loc2.jpg")
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()
    assert c2.duplicate_of_complaint_id is None
    assert c2.duplicate_match_type == "probable_phash"
    assert c2.duplicate_review_status == "needs_review"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 1


def test_similar_image_different_category_flagged_for_review(db, citizen, sent_messages):
    orig = _make_test_image_bytes(pattern="A", size=(256, 256), quality=95)
    resized = _make_test_image_bytes(pattern="A", size=(128, 128), quality=60)
    sha1, ph1 = compute_image_hashes(orig)
    sha2, ph2 = compute_image_hashes(resized)

    _submit_waste_with_hashes(db, citizen, sha256=sha1, phash=ph1, lat=20.9042, lng=74.7749, image_url="r2:complaints/cat1.jpg", waste_type="Mixed Municipal Waste")
    r2 = _submit_waste_with_hashes(db, citizen, sha256=sha2, phash=ph2, lat=20.9042, lng=74.7749, image_url="r2:complaints/cat2.jpg", waste_type="Plastic Waste")
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()
    assert c2.duplicate_of_complaint_id is None
    assert c2.duplicate_match_type == "probable_phash"
    assert c2.duplicate_review_status == "needs_review"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 1


def test_detection_window_ignores_submissions_older_than_30_days(db, citizen):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    old_comp = Complaint(
        tracking_number=f"DHL-2026-W12-OLD{uuid.uuid4().hex[:5].upper()}",
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Old Spot",
        latitude=20.9042,
        longitude=74.7749,
        waste_type="Mixed Municipal Waste",
        image_url="r2:complaints/old.jpg",
        image_sha256=sha,
        image_phash=ph,
        status="Pending",
        created_at=datetime.now(timezone.utc) - timedelta(days=35),
    )
    db.add(old_comp)
    db.commit()

    res = find_duplicate_complaint(
        db,
        image_sha256=sha,
        image_phash=ph,
        latitude=20.9042,
        longitude=74.7749,
        category="Mixed Municipal Waste",
        window_days=30,
    )
    assert res.action == "none"
    assert res.matched_complaint is None


def test_general_complaint_links_duplicate_without_driver_task(db, citizen, sent_messages):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    # Seed a Report Waste complaint ("Mixed Municipal Waste") with the same image:
    # cross-category General Complaint must be flagged for review, NOT auto-linked.
    r_waste = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/gc_waste_base.jpg")
    c_waste = db.query(Complaint).filter(Complaint.tracking_number == r_waste["ticket"]).one()

    def _confirm_gc(image_url: str):
        citizen.conversation_state = "GENERAL_COMPLAINT_CONFIRMATION"
        citizen.pending_complaint_data = json.dumps({
            "flow": "general_complaint",
            "category_id": "GARBAGE_NOT_COLLECTED",
            "category_label": "Garbage not collected",
            "description": "Garbage still not picked up.",
            "location_address": "Sakri Road, Dhule",
            "latitude": 20.9042,
            "longitude": 74.7749,
            "image_url": image_url,
            "sha256": sha,
            "phash": ph,
        })
        db.commit()
        return WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="GC_CONFIRM")

    # First General Complaint vs Report Waste (different category) -> needs_review, not linked
    r_gc1 = _confirm_gc("r2:complaints/gc_first.jpg")
    assert r_gc1["status"] == "general_complaint_created"
    c_gc1 = db.query(Complaint).filter(Complaint.tracking_number == r_gc1["ticket"]).one()
    assert c_gc1.duplicate_of_complaint_id is None
    assert c_gc1.duplicate_match_type == "exact_sha256"
    assert c_gc1.duplicate_review_status == "needs_review"
    assert c_gc1.id != c_waste.id
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c_gc1.id).count() == 0

    # Mark waste complaint completed so second GC matches canonical GC1 (same category & location)
    c_waste.status = "Completed"
    db.commit()

    r_gc2 = _confirm_gc("r2:complaints/gc_dup.jpg")
    assert r_gc2["status"] == "general_complaint_created"
    c_gc2 = db.query(Complaint).filter(Complaint.tracking_number == r_gc2["ticket"]).one()
    assert c_gc2.duplicate_of_complaint_id == c_gc1.id
    assert c_gc2.duplicate_match_type == "exact_sha256"
    assert c_gc2.duplicate_review_status == "linked_duplicate"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c_gc2.id).count() == 0


def test_concurrent_duplicate_checks_collapse_onto_single_canonical(db, citizen, sent_messages):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    # Seed canonical complaint
    r1 = _submit_waste_with_hashes(db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749, image_url="r2:complaints/conc_0.jpg")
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

    assert all(r.action == "link" and r.matched_complaint.id == canonical.id for r in results)
    assert db.query(DriverTask).filter(DriverTask.complaint_id == canonical.id).count() == 1


def test_exact_sha256_incompatible_category_flagged_for_review(db, citizen, sent_messages):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    r1 = _submit_waste_with_hashes(
        db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749,
        image_url="r2:complaints/exact_cat1.jpg", waste_type="Mixed Municipal Waste",
    )
    r2 = _submit_waste_with_hashes(
        db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749,
        image_url="r2:complaints/exact_cat2.jpg", waste_type="Plastic Waste",
    )
    c1 = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()

    assert c2.duplicate_of_complaint_id is None
    assert c2.duplicate_match_type == "exact_sha256"
    assert c2.duplicate_review_status == "needs_review"
    assert c2.image_url == "r2:complaints/exact_cat2.jpg"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c1.id).count() == 1
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 1


def test_exact_sha256_distant_location_flagged_for_review(db, citizen, sent_messages):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    r1 = _submit_waste_with_hashes(
        db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749,
        image_url="r2:complaints/exact_loc1.jpg",
    )
    # ~5 km away
    r2 = _submit_waste_with_hashes(
        db, citizen, sha256=sha, phash=ph, lat=20.9542, lng=74.8249,
        image_url="r2:complaints/exact_loc2.jpg",
    )
    c1 = db.query(Complaint).filter(Complaint.tracking_number == r1["ticket"]).one()
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()

    assert c2.duplicate_of_complaint_id is None
    assert c2.duplicate_match_type == "exact_sha256"
    assert c2.duplicate_review_status == "needs_review"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c1.id).count() == 1
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 1


def test_exact_sha256_missing_location_flagged_for_review(db, citizen):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    existing = Complaint(
        tracking_number=f"DHL-2026-W12-LOC{uuid.uuid4().hex[:5].upper()}",
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="",
        latitude=None,
        longitude=None,
        waste_type="Mixed Municipal Waste",
        image_url="r2:complaints/exact_noloc.jpg",
        image_sha256=sha,
        image_phash=ph,
        status="Pending",
        created_at=datetime.now(timezone.utc),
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
        location_address="Sakri Road, Dhule",
        latitude=20.9042,
        longitude=74.7749,
        waste_type="Mixed Municipal Waste",
        image_url="r2:complaints/terminal.jpg",
        image_sha256=sha,
        image_phash=ph,
        status=terminal_status,
        created_at=datetime.now(timezone.utc),
    )
    db.add(terminal)
    db.commit()

    r2 = _submit_waste_with_hashes(
        db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749,
        image_url="r2:complaints/recurring.jpg", waste_type="Mixed Municipal Waste",
    )
    c2 = db.query(Complaint).filter(Complaint.tracking_number == r2["ticket"]).one()
    assert c2.duplicate_of_complaint_id is None
    assert c2.duplicate_review_status is None
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 1


def test_advisory_locks_postgresql_dialect_sorted_and_sqlite_noop(db):
    # On real SQLite test DB, advisory lock helper returns False safely.
    assert acquire_duplicate_advisory_locks(db, image_sha256="a" * 64, image_phash="0" * 16) is False

    # Verify PostgreSQL dialect issues sorted pg_advisory_xact_lock calls for both namespaces.
    mock_db = MagicMock()
    mock_bind = MagicMock()
    mock_bind.dialect.name = "postgresql"
    mock_db.get_bind.return_value = mock_bind

    sha_val = "f" * 64
    phash_val = "1" * 16
    acquired = acquire_duplicate_advisory_locks(mock_db, image_sha256=sha_val, image_phash=phash_val)
    assert acquired is True

    expected_keys = sorted({
        _advisory_lock_key(f"ecopulse:dup_img:sha256:{sha_val}"),
        _advisory_lock_key("ecopulse:dup_img:phash"),
    })
    executed = [call for call in mock_db.execute.call_args_list]
    assert len(executed) == 2
    assert [str(call.args[0]) for call in executed] == [
        "SELECT pg_advisory_xact_lock(:key)",
        "SELECT pg_advisory_xact_lock(:key)",
    ]
    assert [call.args[1]["key"] for call in executed] == expected_keys


def test_tracking_number_collision_retries_and_reruns_duplicate_lookup(db, citizen, sent_messages, monkeypatch):
    sha, ph = compute_image_hashes(_make_test_image_bytes(pattern="A"))
    r1 = _submit_waste_with_hashes(
        db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749,
        image_url="r2:complaints/retry_orig.jpg",
    )
    existing_ticket = r1["ticket"]
    c1 = db.query(Complaint).filter(Complaint.tracking_number == existing_ticket).one()

    fresh_ticket = f"DHL-2026-W12-RTY{uuid.uuid4().hex[:5].upper()}"
    tickets = iter([existing_ticket, fresh_ticket])
    monkeypatch.setattr(whatsapp_service_mod, "_generate_whatsapp_tracking_id", lambda ward: next(tickets))

    lookup_calls = []
    real_find = whatsapp_service_mod.find_duplicate_complaint

    def _spy_find(*args, **kwargs):
        res = real_find(*args, **kwargs)
        lookup_calls.append(res)
        return res

    monkeypatch.setattr(whatsapp_service_mod, "find_duplicate_complaint", _spy_find)

    r2 = _submit_waste_with_hashes(
        db, citizen, sha256=sha, phash=ph, lat=20.9042, lng=74.7749,
        image_url="r2:complaints/retry_dup.jpg",
    )
    assert r2["status"] == "complaint_created"
    assert r2["ticket"] == fresh_ticket
    assert len(lookup_calls) == 2

    c2 = db.query(Complaint).filter(Complaint.tracking_number == fresh_ticket).one()
    assert c2.duplicate_of_complaint_id == c1.id
    assert c2.duplicate_review_status == "linked_duplicate"
    assert db.query(DriverTask).filter(DriverTask.complaint_id == c2.id).count() == 0


def test_oversized_image_dimensions_rejected_safely_for_phash(monkeypatch):
    # Create a tiny valid image, then mock its reported dimensions above MAX_PHASH_IMAGE_PIXELS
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
    # Note: SQLite uses database-level serialization here; on PostgreSQL,
    # find_duplicate_complaint() acquires the coarse ecopulse:dup_img:phash advisory lock.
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
