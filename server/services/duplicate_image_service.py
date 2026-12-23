"""Lightweight duplicate image detection using SHA-256 and perceptual hashing (pHash)."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import io
import logging
import math
import struct
from typing import Optional
import warnings

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from server.models.complaint import Complaint
from server.utils.config import config

logger = logging.getLogger(__name__)

TERMINAL_COMPLAINT_STATUSES = frozenset({"completed", "resolved", "closed", "rejected"})
MAX_PHASH_IMAGE_PIXELS = 25_000_000


@dataclass(frozen=True)
class DuplicateMatchResult:
    match_type: Optional[str] = None
    action: str = "none"
    matched_complaint: Optional[Complaint] = None
    phash_distance: Optional[int] = None


def compute_sha256(content: Optional[bytes]) -> Optional[str]:
    if not content:
        return None
    return hashlib.sha256(content).hexdigest()


def compute_phash(content: Optional[bytes]) -> Optional[str]:
    if not content:
        return None
    try:
        from PIL import Image
        import imagehash
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as img:
                width, height = img.size
                if width <= 0 or height <= 0 or (width * height) > MAX_PHASH_IMAGE_PIXELS:
                    logger.warning(
                        "[DUPLICATE CHECK] Rejected oversized image dimensions for pHash (%dx%d).",
                        width, height,
                    )
                    return None
                img = img.convert("RGB")
                return str(imagehash.phash(img))
    except Exception as exc:
        logger.warning("[DUPLICATE CHECK] pHash computation failed: %s", type(exc).__name__)
        return None


def _advisory_lock_key(namespace: str) -> int:
    digest = hashlib.sha256(namespace.encode("utf-8")).digest()
    return struct.unpack(">q", digest[:8])[0]


def acquire_duplicate_advisory_locks(
    db: Session, *,
    image_sha256: Optional[str] = None,
    image_phash: Optional[str] = None,
) -> bool:
    bind = db.get_bind()
    if not (bind and bind.dialect.name == "postgresql"):
        return False
    lock_keys = []
    if image_sha256:
        lock_keys.append(_advisory_lock_key(f"ecopulse:dup_img:sha256:{image_sha256}"))
    if image_phash:
        lock_keys.append(_advisory_lock_key("ecopulse:dup_img:phash"))
    for key in sorted(set(lock_keys)):
        db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": key})
    return bool(lock_keys)


def compute_image_hashes(content: Optional[bytes]) -> tuple[Optional[str], Optional[str]]:
    return compute_sha256(content), compute_phash(content)


def phash_hamming_distance(hash_a: Optional[str], hash_b: Optional[str]) -> Optional[int]:
    if not hash_a or not hash_b:
        return None
    try:
        val_a = int(str(hash_a).strip(), 16)
        val_b = int(str(hash_b).strip(), 16)
        return (val_a ^ val_b).bit_count()
    except (ValueError, TypeError):
        return None


def haversine_distance_meters(
    lat1: Optional[float], lng1: Optional[float],
    lat2: Optional[float], lng2: Optional[float],
) -> Optional[float]:
    if lat1 is None or lng1 is None or lat2 is None or lng2 is None:
        return None
    try:
        la1, ln1, la2, ln2 = float(lat1), float(lng1), float(lat2), float(lng2)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (la1, ln1, la2, ln2)):
        return None
    earth_radius_m = 6371000.0
    phi1, phi2 = math.radians(la1), math.radians(la2)
    dphi = math.radians(la2 - la1)
    dlmb = math.radians(ln2 - ln1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlmb / 2) ** 2
    return 2 * earth_radius_m * math.asin(min(1.0, math.sqrt(a)))


def categories_match(cat_a: Optional[str], cat_b: Optional[str]) -> bool:
    norm_a = (cat_a or "").strip().casefold()
    norm_b = (cat_b or "").strip().casefold()
    return bool(norm_a and norm_b and norm_a == norm_b)


def locations_match(
    lat1: Optional[float], lng1: Optional[float], addr1: Optional[str],
    lat2: Optional[float], lng2: Optional[float], addr2: Optional[str],
    max_distance_meters: float,
) -> Optional[bool]:
    dist = haversine_distance_meters(lat1, lng1, lat2, lng2)
    if dist is not None:
        return dist <= max_distance_meters
    norm1 = " ".join((addr1 or "").strip().casefold().split())
    norm2 = " ".join((addr2 or "").strip().casefold().split())
    if norm1 and norm2 and norm1 == norm2:
        return True
    return None


def find_duplicate_complaint(
    db: Session, *,
    image_sha256: Optional[str] = None,
    image_phash: Optional[str] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    location_address: Optional[str] = None,
    category: Optional[str] = None,
    window_days: Optional[int] = None,
    phash_threshold: Optional[int] = None,
    max_distance_meters: Optional[float] = None,
    exclude_complaint_id: Optional[int] = None,
) -> DuplicateMatchResult:
    norm_sha = (image_sha256 or "").strip().lower() or None
    norm_phash = (image_phash or "").strip().lower() or None
    if not norm_sha and not norm_phash:
        return DuplicateMatchResult()

    effective_window = window_days if window_days is not None else int(getattr(config, "DUPLICATE_IMAGE_WINDOW_DAYS", 30))
    effective_threshold = phash_threshold if phash_threshold is not None else int(getattr(config, "DUPLICATE_IMAGE_PHASH_THRESHOLD", 10))
    effective_distance = max_distance_meters if max_distance_meters is not None else float(getattr(config, "DUPLICATE_IMAGE_DISTANCE_METERS", 250))

    cutoff = datetime.now(timezone.utc) - timedelta(days=max(1, effective_window))
    acquire_duplicate_advisory_locks(db, image_sha256=norm_sha, image_phash=norm_phash)

    bind = db.get_bind()
    is_postgres = bool(bind and bind.dialect.name == "postgresql")

    base_filters = [
        Complaint.duplicate_of_complaint_id.is_(None),
        Complaint.created_at >= cutoff,
        func.lower(Complaint.status).notin_(TERMINAL_COMPLAINT_STATUSES),
    ]
    if exclude_complaint_id is not None:
        base_filters.append(Complaint.id != exclude_complaint_id)

    if norm_sha:
        exact_q = (
            db.query(Complaint)
            .filter(*base_filters, Complaint.image_sha256 == norm_sha)
            .order_by(Complaint.created_at.asc(), Complaint.id.asc())
        )
        if is_postgres:
            exact_q = exact_q.with_for_update()
        exact_match = exact_q.first()
        if exact_match is not None:
            same_category = categories_match(category, exact_match.waste_type)
            same_location = locations_match(
                latitude, longitude, location_address,
                exact_match.latitude, exact_match.longitude, exact_match.location_address,
                effective_distance,
            )
            action = "link" if (same_category and same_location is True) else "review"
            return DuplicateMatchResult(
                match_type="exact_sha256",
                action=action,
                matched_complaint=exact_match,
                phash_distance=0 if norm_phash and exact_match.image_phash else None,
            )

    if norm_phash:
        cand_q = (
            db.query(Complaint)
            .filter(*base_filters, Complaint.image_phash.is_not(None))
            .order_by(Complaint.created_at.asc(), Complaint.id.asc())
        )
        if is_postgres:
            cand_q = cand_q.with_for_update()
        candidates = cand_q.all()
        best_match: Optional[Complaint] = None
        best_dist: Optional[int] = None
        for cand in candidates:
            dist = phash_hamming_distance(norm_phash, cand.image_phash)
            if dist is None or dist > effective_threshold:
                continue
            if best_dist is None or dist < best_dist:
                best_match = cand
                best_dist = dist
        if best_match is not None:
            same_category = categories_match(category, best_match.waste_type)
            same_location = locations_match(
                latitude, longitude, location_address,
                best_match.latitude, best_match.longitude, best_match.location_address,
                effective_distance,
            )
            if same_category and same_location is True:
                return DuplicateMatchResult(
                    match_type="probable_phash",
                    action="link",
                    matched_complaint=best_match,
                    phash_distance=best_dist,
                )
            return DuplicateMatchResult(
                match_type="probable_phash",
                action="review",
                matched_complaint=best_match,
                phash_distance=best_dist,
            )

    return DuplicateMatchResult()
