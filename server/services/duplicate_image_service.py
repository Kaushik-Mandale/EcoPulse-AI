"""Lightweight duplicate image detection using SHA-256 and perceptual hashing (pHash)."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import io
import logging
import math
import struct
from typing import Callable, Optional
import warnings

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from server.models.complaint import Complaint
from server.utils.config import config

logger = logging.getLogger(__name__)

# Terminal statuses that must never be auto-linked as active duplicate incidents.
# Project canonical terminal status is "Completed"; other variants are included defensively.
TERMINAL_COMPLAINT_STATUSES = frozenset({"completed", "resolved", "closed", "rejected"})

# Conservative pixel cap (25 MP) to guard against decompression bombs in pHash decoding.
MAX_PHASH_IMAGE_PIXELS = 25_000_000

# Secondary ORB feature-matching limits (Render free-tier friendly).
MAX_ORB_DIMENSION = 640
ORB_NFEATURES = 500
ORB_LOWE_RATIO = 0.75
ORB_RANSAC_REPROJ_THRESHOLD = 5.0


@dataclass(frozen=True)
class DuplicateMatchResult:
    """Result of checking a candidate submission against recent canonical complaints."""

    match_type: Optional[str] = None          # "exact_sha256" | "probable_phash" | "orb_feature" | None
    action: str = "none"                      # "link" | "review" | "none"
    matched_complaint: Optional[Complaint] = None
    phash_distance: Optional[int] = None
    orb_good_matches: Optional[int] = None
    orb_inliers: Optional[int] = None


def compute_sha256(content: Optional[bytes]) -> Optional[str]:
    """Return lowercase SHA-256 hex digest for non-empty bytes, else None."""
    if not content:
        return None
    return hashlib.sha256(content).hexdigest()


def compute_phash(content: Optional[bytes]) -> Optional[str]:
    """Compute a perceptual hash (pHash) hex string using Pillow and ImageHash.

    Enforces a maximum pixel count before decoding pixel buffers and handles
    decompression bombs, empty bytes, and malformed images safely without
    creating temporary files.
    """
    if not content:
        return None
    try:
        from PIL import Image, ImageOps
        import imagehash

        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(content)) as img:
                width, height = img.size
                if width <= 0 or height <= 0 or (width * height) > MAX_PHASH_IMAGE_PIXELS:
                    logger.warning(
                        "[DUPLICATE CHECK] Rejected oversized image dimensions for pHash (%dx%d).",
                        width,
                        height,
                    )
                    return None
                try:
                    img = ImageOps.exif_transpose(img)
                except Exception as exif_exc:
                    logger.warning(
                        "[DUPLICATE CHECK] Ignoring malformed EXIF metadata (%s).",
                        type(exif_exc).__name__,
                    )
                rgb_img = img.convert("RGB")
                return str(imagehash.phash(rgb_img))
    except Exception as exc:
        logger.warning("[DUPLICATE CHECK] Could not compute pHash (%s).", type(exc).__name__)
        return None


def _advisory_lock_key(namespace: str) -> int:
    """Derive a deterministic signed 64-bit integer key for pg_advisory_xact_lock."""
    digest = hashlib.sha256(namespace.encode("utf-8")).digest()
    return struct.unpack(">q", digest[:8])[0]


def acquire_duplicate_advisory_locks(
    db: Session,
    *,
    image_sha256: Optional[str] = None,
    image_phash: Optional[str] = None,
) -> bool:
    """Acquire PostgreSQL transaction-scoped advisory locks before duplicate lookup.

    Keys are sorted and locked deterministically inside the caller's transaction
    to prevent deadlocks and serialize concurrent first-time submissions:
    - Exact SHA-256 lock: ``ecopulse:dup_img:sha256:<hex>``
    - Perceptual hash namespace lock: ``ecopulse:dup_img:phash`` (required because
      nearby Hamming-distance hashes cannot share a single exact key).

    On non-PostgreSQL backends (such as SQLite tests), returns False and relies on
    the backend's own database-level write serialization.
    """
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
    """Return (sha256_hex, phash_hex) for incoming image bytes."""
    return compute_sha256(content), compute_phash(content)


def phash_hamming_distance(hash_a: Optional[str], hash_b: Optional[str]) -> Optional[int]:
    """Return Hamming distance between two hex pHash strings, or None if invalid."""
    if not hash_a or not hash_b:
        return None
    try:
        val_a = int(str(hash_a).strip(), 16)
        val_b = int(str(hash_b).strip(), 16)
        return (val_a ^ val_b).bit_count()
    except (ValueError, TypeError):
        return None


def haversine_distance_meters(
    lat1: Optional[float],
    lng1: Optional[float],
    lat2: Optional[float],
    lng2: Optional[float],
) -> Optional[float]:
    """Calculate great-circle distance in meters between two finite lat/lng pairs."""
    if lat1 is None or lng1 is None or lat2 is None or lng2 is None:
        return None
    try:
        la1, ln1, la2, ln2 = float(lat1), float(lng1), float(lat2), float(lng2)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(v) for v in (la1, ln1, la2, ln2)):
        return None

    earth_radius_m = 6371000.0
    phi1 = math.radians(la1)
    phi2 = math.radians(la2)
    d_phi = math.radians(la2 - la1)
    d_lambda = math.radians(ln2 - ln1)
    a = math.sin(d_phi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(d_lambda / 2.0) ** 2
    return 2.0 * earth_radius_m * math.asin(min(1.0, math.sqrt(a)))


def categories_match(cat_a: Optional[str], cat_b: Optional[str]) -> bool:
    """Case-insensitive trimmed comparison of complaint categories."""
    norm_a = (cat_a or "").strip().casefold()
    norm_b = (cat_b or "").strip().casefold()
    return bool(norm_a and norm_b and norm_a == norm_b)


def locations_match(
    lat1: Optional[float],
    lng1: Optional[float],
    addr1: Optional[str],
    lat2: Optional[float],
    lng2: Optional[float],
    addr2: Optional[str],
    max_distance_meters: float,
) -> Optional[bool]:
    """Return True if same location, False if clearly different, None if uncertain."""
    dist = haversine_distance_meters(lat1, lng1, lat2, lng2)
    if dist is not None:
        return dist <= max_distance_meters

    norm1 = " ".join((addr1 or "").strip().casefold().split())
    norm2 = " ".join((addr2 or "").strip().casefold().split())
    if norm1 and norm2 and norm1 == norm2:
        return True
    return None


def _load_cv2_and_numpy():
    """Lazy-import OpenCV and NumPy; returns (None, None) if unavailable."""
    try:
        import cv2  # type: ignore
        import numpy as np  # type: ignore
        return cv2, np
    except ImportError:
        logger.info("[DUPLICATE CHECK] OpenCV/NumPy unavailable; ORB similarity skipped.")
        return None, None


def _decode_gray_resized(cv2, np, content: bytes, max_dim: int = MAX_ORB_DIMENSION):
    """Decode bytes to grayscale uint8 array downscaled so max(h, w) <= max_dim."""
    if not content or not isinstance(content, (bytes, bytearray)):
        return None
    buf = np.frombuffer(bytes(content), dtype=np.uint8)
    gray = cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
    if gray is None or gray.size == 0:
        return None
    height, width = gray.shape[:2]
    if height <= 0 or width <= 0 or (height * width) > MAX_PHASH_IMAGE_PIXELS:
        return None
    longest = max(height, width)
    if longest > max_dim:
        scale = float(max_dim) / float(longest)
        new_w = max(1, int(round(width * scale)))
        new_h = max(1, int(round(height * scale)))
        gray = cv2.resize(gray, (new_w, new_h), interpolation=cv2.INTER_AREA)
    return gray


def _extract_orb_features(cv2, np, content: bytes, orb=None):
    """Return (keypoints, descriptors) for image bytes, or (None, None) on failure."""
    gray = _decode_gray_resized(cv2, np, content)
    if gray is None:
        return None, None
    detector = orb if orb is not None else cv2.ORB_create(nfeatures=ORB_NFEATURES)
    keypoints, descriptors = detector.detectAndCompute(gray, None)
    if not keypoints or descriptors is None or len(keypoints) < 4:
        return None, None
    return keypoints, descriptors


def _match_orb_descriptors(
    cv2,
    np,
    kp1,
    des1,
    kp2,
    des2,
    *,
    matcher=None,
    lowe_ratio: float = ORB_LOWE_RATIO,
    ransac_threshold: float = ORB_RANSAC_REPROJ_THRESHOLD,
) -> tuple[int, int]:
    """Match pre-extracted ORB descriptors with Lowe ratio + RANSAC homography."""
    if des1 is None or des2 is None or not kp1 or not kp2 or len(kp1) < 4 or len(kp2) < 4:
        return 0, 0
    bf = matcher if matcher is not None else cv2.BFMatcher(cv2.NORM_HAMMING)
    raw_matches = bf.knnMatch(des1, des2, k=2)
    good_matches = [
        m
        for pair in raw_matches
        if len(pair) == 2
        for m, n in (pair,)
        if m.distance < lowe_ratio * n.distance
    ]
    good_count = len(good_matches)
    if good_count < 4:
        return good_count, 0

    src_pts = np.float32([kp1[m.queryIdx].pt for m in good_matches]).reshape(-1, 1, 2)
    dst_pts = np.float32([kp2[m.trainIdx].pt for m in good_matches]).reshape(-1, 1, 2)
    homography, mask = cv2.findHomography(src_pts, dst_pts, cv2.RANSAC, ransac_threshold)
    if homography is None or mask is None:
        return good_count, 0
    inliers = int(mask.ravel().sum())
    return good_count, inliers


def compute_orb_similarity(
    image_bytes_a: Optional[bytes],
    image_bytes_b: Optional[bytes],
    *,
    lowe_ratio: float = ORB_LOWE_RATIO,
    ransac_threshold: float = ORB_RANSAC_REPROJ_THRESHOLD,
) -> tuple[int, int]:
    """Compare two images with ORB + Lowe ratio + RANSAC homography.

    Returns ``(good_matches, inliers)``. Returns ``(0, 0)`` if OpenCV is
    unavailable, either image is invalid, or homography estimation fails.
    """
    if not image_bytes_a or not image_bytes_b:
        return 0, 0
    cv2, np = _load_cv2_and_numpy()
    if cv2 is None or np is None:
        return 0, 0
    try:
        orb = cv2.ORB_create(nfeatures=ORB_NFEATURES)
        kp1, des1 = _extract_orb_features(cv2, np, image_bytes_a, orb=orb)
        if des1 is None:
            return 0, 0
        kp2, des2 = _extract_orb_features(cv2, np, image_bytes_b, orb=orb)
        if des2 is None:
            return 0, 0
        return _match_orb_descriptors(
            cv2,
            np,
            kp1,
            des1,
            kp2,
            des2,
            lowe_ratio=lowe_ratio,
            ransac_threshold=ransac_threshold,
        )
    except Exception as exc:
        logger.warning("[DUPLICATE CHECK] ORB comparison failed (%s).", type(exc).__name__)
        return 0, 0


def compare_query_against_candidates_orb(
    query_bytes: Optional[bytes],
    candidates_bytes: list[Optional[bytes]],
    *,
    lowe_ratio: float = ORB_LOWE_RATIO,
    ransac_threshold: float = ORB_RANSAC_REPROJ_THRESHOLD,
) -> list[tuple[int, int]]:
    """Compare one query image against many candidates, extracting query ORB features once."""
    if not query_bytes or not candidates_bytes:
        return [(0, 0) for _ in candidates_bytes]
    cv2, np = _load_cv2_and_numpy()
    if cv2 is None or np is None:
        return [(0, 0) for _ in candidates_bytes]
    try:
        orb = cv2.ORB_create(nfeatures=ORB_NFEATURES)
        kp_q, des_q = _extract_orb_features(cv2, np, query_bytes, orb=orb)
        if des_q is None:
            return [(0, 0) for _ in candidates_bytes]
        matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
        results: list[tuple[int, int]] = []
        for cand_bytes in candidates_bytes:
            if not cand_bytes:
                results.append((0, 0))
                continue
            kp_c, des_c = _extract_orb_features(cv2, np, cand_bytes, orb=orb)
            if des_c is None:
                results.append((0, 0))
                continue
            results.append(
                _match_orb_descriptors(
                    cv2,
                    np,
                    kp_q,
                    des_q,
                    kp_c,
                    des_c,
                    matcher=matcher,
                    lowe_ratio=lowe_ratio,
                    ransac_threshold=ransac_threshold,
                )
            )
        return results
    except Exception as exc:
        logger.warning("[DUPLICATE CHECK] Batch ORB comparison failed (%s).", type(exc).__name__)
        return [(0, 0) for _ in candidates_bytes]


def _default_candidate_bytes_loader(image_url: Optional[str]) -> Optional[bytes]:
    """Load bounded trusted bytes for an existing complaint's private R2 or inline image."""
    if not image_url or not isinstance(image_url, str):
        return None
    trimmed = image_url.strip()
    if trimmed.startswith("data:image/") and ";base64," in trimmed:
        import base64
        try:
            _, b64_data = trimmed.split(";base64,", 1)
            raw = base64.b64decode(b64_data, validate=True)
            if not raw or len(raw) > config.MAX_UPLOAD_SIZE:
                return None
            return raw
        except Exception:
            return None

    from server.services.media_storage import (
        MediaObjectNotFoundError,
        R2MediaStorage,
        UnsupportedMediaReferenceError,
        get_media_storage,
        normalize_complaint_image_reference,
    )

    if not trimmed.startswith(R2MediaStorage.REF_PREFIX):
        return None
    try:
        storage = get_media_storage()
        if not isinstance(storage, R2MediaStorage):
            return None
        stable_ref = normalize_complaint_image_reference(trimmed, max_length=512)
        content = storage.get_object(stable_ref)
    except (MediaObjectNotFoundError, UnsupportedMediaReferenceError):
        return None
    except Exception as exc:
        logger.warning(
            "[DUPLICATE CHECK] Could not fetch candidate image for ORB (%s).",
            type(exc).__name__,
        )
        return None
    if not isinstance(content, (bytes, bytearray)) or not content or len(content) > config.MAX_UPLOAD_SIZE:
        return None
    return bytes(content)


def find_duplicate_complaint(
    db: Session,
    *,
    image_sha256: Optional[str] = None,
    image_phash: Optional[str] = None,
    image_bytes: Optional[bytes] = None,
    latitude: Optional[float] = None,
    longitude: Optional[float] = None,
    location_address: Optional[str] = None,
    category: Optional[str] = None,
    window_days: Optional[int] = None,
    phash_threshold: Optional[int] = None,
    max_distance_meters: Optional[float] = None,
    exclude_complaint_id: Optional[int] = None,
    orb_enabled: Optional[bool] = None,
    orb_min_matches: Optional[int] = None,
    orb_min_inliers: Optional[int] = None,
    orb_max_candidates: Optional[int] = None,
    candidate_bytes_loader: Optional[Callable[[str], Optional[bytes]]] = None,
) -> DuplicateMatchResult:
    """Check for exact SHA-256, probable pHash, or optional ORB duplicates within the window.

    Only canonical complaints (duplicate_of_complaint_id IS NULL) are matched so
    duplicate chains collapse onto the earliest incident.
    Uses row-level locking on PostgreSQL to keep concurrent duplicate checks safe.
    ORB runs only as a conservative ``review``-only fallback when enabled, SHA-256
    and pHash both miss, candidate bytes are provided, and location is known.
    """
    norm_sha = (image_sha256 or "").strip().lower() or None
    norm_phash = (image_phash or "").strip().lower() or None
    has_query_bytes = isinstance(image_bytes, (bytes, bytearray)) and len(image_bytes) > 0
    if not norm_sha and not norm_phash and not has_query_bytes:
        return DuplicateMatchResult()

    effective_window = window_days if window_days is not None else max(1, int(config.DUPLICATE_IMAGE_WINDOW_DAYS))
    effective_threshold = (
        phash_threshold if phash_threshold is not None else max(0, int(config.DUPLICATE_IMAGE_PHASH_THRESHOLD))
    )
    effective_distance = (
        max_distance_meters if max_distance_meters is not None else max(1.0, float(config.DUPLICATE_IMAGE_DISTANCE_METERS))
    )

    cutoff = datetime.now(timezone.utc) - timedelta(days=effective_window)
    bind = db.get_bind()
    is_postgres = bool(bind and bind.dialect.name == "postgresql")

    base_filters = [
        Complaint.duplicate_of_complaint_id.is_(None),
        Complaint.created_at >= cutoff,
        func.lower(Complaint.status).notin_(TERMINAL_COMPLAINT_STATUSES),
    ]
    if exclude_complaint_id is not None:
        base_filters.append(Complaint.id != exclude_complaint_id)

    effective_orb_enabled = (
        bool(orb_enabled)
        if orb_enabled is not None
        else bool(getattr(config, "DUPLICATE_IMAGE_ORB_ENABLED", False))
    )
    has_known_location = (
        (latitude is not None and longitude is not None)
        or bool((location_address or "").strip())
    )
    effective_min_matches = max(
        4,
        int(
            orb_min_matches
            if orb_min_matches is not None
            else getattr(config, "DUPLICATE_IMAGE_ORB_MIN_MATCHES", 25)
        ),
    )
    effective_min_inliers = max(
        4,
        int(
            orb_min_inliers
            if orb_min_inliers is not None
            else getattr(config, "DUPLICATE_IMAGE_ORB_MIN_INLIERS", 15)
        ),
    )
    effective_max_candidates = min(
        50,
        max(
            1,
            int(
                orb_max_candidates
                if orb_max_candidates is not None
                else getattr(config, "DUPLICATE_IMAGE_ORB_MAX_CANDIDATES", 10)
            ),
        ),
    )
    loader = candidate_bytes_loader or _default_candidate_bytes_loader

    # Lock-free pre-flight for ORB: skip R2 downloads if Tier 1/2 already matches;
    # otherwise prefetch candidate bytes and pre-extract ORB features BEFORE taking
    # the global PostgreSQL advisory lock so network I/O never stalls concurrent writers.
    prefetched_cv2 = None
    prefetched_np = None
    prefetched_orb = None
    prefetched_query_features = None
    prefetched_candidate_features: dict[tuple[int, str], tuple[Optional[object], Optional[object]]] = {}
    if effective_orb_enabled and has_query_bytes and has_known_location:
        tier12_likely_hit = False
        if norm_sha:
            pre_exact = (
                db.query(Complaint.id)
                .filter(*base_filters, Complaint.image_sha256 == norm_sha)
                .limit(1)
                .first()
            )
            if pre_exact is not None:
                tier12_likely_hit = True
        if not tier12_likely_hit and norm_phash:
            pre_phash_rows = (
                db.query(Complaint.image_phash)
                .filter(*base_filters, Complaint.image_phash.is_not(None))
                .all()
            )
            for (cand_phash,) in pre_phash_rows:
                dist = phash_hamming_distance(norm_phash, cand_phash)
                if dist is not None and dist <= effective_threshold:
                    tier12_likely_hit = True
                    break

        if not tier12_likely_hit:
            prefetched_cv2, prefetched_np = _load_cv2_and_numpy()
            if prefetched_cv2 is not None and prefetched_np is not None:
                prefetched_orb = prefetched_cv2.ORB_create(nfeatures=ORB_NFEATURES)
                try:
                    prefetched_query_features = _extract_orb_features(
                        prefetched_cv2, prefetched_np, bytes(image_bytes), orb=prefetched_orb
                    )
                except Exception as exc:
                    logger.warning(
                        "[DUPLICATE CHECK] Query ORB feature extraction failed (%s).",
                        type(exc).__name__,
                    )
                    prefetched_query_features = (None, None)

                if prefetched_query_features[1] is not None:
                    pre_orb_rows = (
                        db.query(
                            Complaint.id,
                            Complaint.image_url,
                            Complaint.latitude,
                            Complaint.longitude,
                            Complaint.location_address,
                        )
                        .filter(*base_filters, Complaint.image_url.is_not(None))
                        .order_by(Complaint.created_at.desc(), Complaint.id.desc())
                        .all()
                    )
                    prefetch_count = 0
                    for cid, curl, clat, clng, caddr in pre_orb_rows:
                        if not curl:
                            continue
                        if locations_match(
                            latitude, longitude, location_address,
                            clat, clng, caddr,
                            effective_distance,
                        ) is True:
                            cand_bytes = loader(curl)
                            if cand_bytes:
                                try:
                                    prefetched_candidate_features[(cid, curl)] = _extract_orb_features(
                                        prefetched_cv2, prefetched_np, cand_bytes, orb=prefetched_orb
                                    )
                                except Exception as exc:
                                    logger.warning(
                                        "[DUPLICATE CHECK] Candidate ORB extraction failed (%s).",
                                        type(exc).__name__,
                                    )
                                    prefetched_candidate_features[(cid, curl)] = (None, None)
                            else:
                                prefetched_candidate_features[(cid, curl)] = (None, None)
                            prefetch_count += 1
                            if prefetch_count >= effective_max_candidates:
                                break

    # Serialize concurrent first-time submissions inside the active PostgreSQL transaction.
    if is_postgres:
        acquire_duplicate_advisory_locks(
            db,
            image_sha256=norm_sha,
            image_phash=norm_phash,
        )

    # 1. Exact SHA-256 match (still requires compatible category and location to auto-link)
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

    # 2. Probable pHash match (also checks location and category)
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

    # 3. Optional secondary ORB feature matching (conservative review-only fallback).
    if effective_orb_enabled and has_query_bytes and has_known_location:
        cv2, np = (
            (prefetched_cv2, prefetched_np)
            if prefetched_cv2 is not None and prefetched_np is not None
            else _load_cv2_and_numpy()
        )
        if cv2 is not None and np is not None:
            orb = prefetched_orb if prefetched_orb is not None else cv2.ORB_create(nfeatures=ORB_NFEATURES)
            if prefetched_query_features is not None:
                kp_q, des_q = prefetched_query_features
            else:
                try:
                    kp_q, des_q = _extract_orb_features(cv2, np, bytes(image_bytes), orb=orb)
                except Exception as exc:
                    logger.warning(
                        "[DUPLICATE CHECK] Query ORB feature extraction failed (%s).",
                        type(exc).__name__,
                    )
                    kp_q, des_q = None, None

            if des_q is not None:
                orb_q = (
                    db.query(Complaint)
                    .filter(*base_filters, Complaint.image_url.is_not(None))
                    .order_by(Complaint.created_at.desc(), Complaint.id.desc())
                )
                if is_postgres:
                    orb_q = orb_q.with_for_update()

                nearby_candidates: list[Complaint] = []
                for cand in orb_q.all():
                    if locations_match(
                        latitude, longitude, location_address,
                        cand.latitude, cand.longitude, cand.location_address,
                        effective_distance,
                    ) is True:
                        nearby_candidates.append(cand)
                        if len(nearby_candidates) >= effective_max_candidates:
                            break

                matcher = cv2.BFMatcher(cv2.NORM_HAMMING)
                best_orb_match: Optional[Complaint] = None
                best_good = 0
                best_inliers = 0
                for cand in nearby_candidates:
                    cache_key = (cand.id, cand.image_url)
                    if cache_key in prefetched_candidate_features:
                        kp_c, des_c = prefetched_candidate_features[cache_key]
                    else:
                        # Only reached if a new candidate committed between pre-flight and lock.
                        cand_bytes = loader(cand.image_url)
                        if not cand_bytes:
                            continue
                        try:
                            kp_c, des_c = _extract_orb_features(cv2, np, cand_bytes, orb=orb)
                        except Exception as exc:
                            logger.warning(
                                "[DUPLICATE CHECK] Candidate ORB extraction failed (%s).",
                                type(exc).__name__,
                            )
                            continue
                    if des_c is None:
                        continue
                    try:
                        good_count, inliers = _match_orb_descriptors(
                            cv2, np, kp_q, des_q, kp_c, des_c, matcher=matcher
                        )
                    except Exception as exc:
                        logger.warning(
                            "[DUPLICATE CHECK] ORB descriptor match failed (%s).",
                            type(exc).__name__,
                        )
                        continue
                    if good_count >= effective_min_matches and inliers >= effective_min_inliers:
                        if inliers > best_inliers or (inliers == best_inliers and good_count > best_good):
                            best_orb_match = cand
                            best_good = good_count
                            best_inliers = inliers

                if best_orb_match is not None:
                    return DuplicateMatchResult(
                        match_type="orb_feature",
                        action="review",
                        matched_complaint=best_orb_match,
                        orb_good_matches=best_good,
                        orb_inliers=best_inliers,
                    )

    return DuplicateMatchResult()
