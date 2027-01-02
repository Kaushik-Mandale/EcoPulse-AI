"""Lightweight adapter for the isolated EcoPulse Waste Image Classifier service.

Stage A (ImageGuard duplicate detection) lives in ``duplicate_image_service.py``.
Stage B (this module) classifies non-duplicate WhatsApp waste photos via an
external FastAPI service (https://github.com/chaudharihitesh677-gif/ecopulse-waste-classifier)
without merging heavy ML dependencies (opencv, numpy, google-genai) into the
main backend runtime.

Failure policy: timeouts, network errors, misconfiguration, or malformed JSON
NEVER silently approve an image.
"""
from __future__ import annotations

from abc import ABC, abstractmethod
from enum import Enum
import io
import logging
from typing import Any, Optional
from urllib.parse import urlparse
import warnings

import httpx
from pydantic import BaseModel, Field, ValidationError, field_validator, model_validator

from server.utils.config import config

logger = logging.getLogger(__name__)

ALLOWED_CLASSIFIER_MIME_TYPES = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
}


class ClassifierError(Exception):
    """Base exception for waste classifier failures."""


class ClassifierUnavailableError(ClassifierError):
    """Raised when the classifier service times out, is unreachable, or is unconfigured."""


class ClassifierResponseError(ClassifierError):
    """Raised when the classifier returns malformed JSON or invalid schema."""


class ClassificationOutcome(str, Enum):
    GENUINE_WASTE = "GENUINE_WASTE"
    NOT_WASTE = "NOT_WASTE"
    UNCERTAIN = "UNCERTAIN"


class QualityStatus(str, Enum):
    CLEAR = "CLEAR"
    BLURRY = "BLURRY"
    TOO_DARK = "TOO_DARK"
    TOO_BRIGHT = "TOO_BRIGHT"
    LOW_RESOLUTION = "LOW_RESOLUTION"
    AMBIGUOUS = "AMBIGUOUS"
    CORRUPTED = "CORRUPTED"
    UNSUPPORTED_FORMAT = "UNSUPPORTED_FORMAT"
    INVALID_FILE = "INVALID_FILE"


class Decision(str, Enum):
    APPROVED_FOR_BACKEND_VERIFICATION = "APPROVED_FOR_BACKEND_VERIFICATION"
    REJECTED = "REJECTED"
    RESUBMISSION_REQUIRED = "RESUBMISSION_REQUIRED"


class ClassificationResult(BaseModel):
    """Strict schema matching the external ecopulse-waste-classifier JSON contract."""

    classification: ClassificationOutcome
    confidence: float = Field(..., ge=0.0, le=1.0)
    waste_type: Optional[str] = None
    visual_evidence: str = Field(..., min_length=1)
    quality_status: QualityStatus
    reason: str = Field(..., min_length=1)
    decision: Decision

    @field_validator("confidence")
    @classmethod
    def _round_confidence(cls, value: float) -> float:
        return round(float(value), 2)

    @field_validator("visual_evidence", "reason")
    @classmethod
    def _strip_required_text(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field cannot be empty or whitespace.")
        return cleaned

    @model_validator(mode="after")
    def _enforce_guardrails(self) -> "ClassificationResult":
        min_conf = max(0.0, min(1.0, float(getattr(config, "WASTE_CLASSIFIER_MIN_CONFIDENCE", 0.60))))
        if self.classification == ClassificationOutcome.GENUINE_WASTE:
            if self.quality_status != QualityStatus.CLEAR or self.confidence < min_conf:
                self.classification = ClassificationOutcome.UNCERTAIN
                self.waste_type = None
                self.decision = Decision.RESUBMISSION_REQUIRED
                self.reason = (
                    "Image quality is insufficient to confirm genuine waste; resubmission required."
                    if self.quality_status != QualityStatus.CLEAR
                    else "Confidence is too low to confirm genuine waste; resubmission required."
                )
            else:
                self.decision = Decision.APPROVED_FOR_BACKEND_VERIFICATION
        elif self.classification == ClassificationOutcome.NOT_WASTE:
            self.waste_type = None
            self.decision = Decision.REJECTED
        else:
            self.waste_type = None
            self.decision = Decision.RESUBMISSION_REQUIRED
        return self

    @property
    def is_approved(self) -> bool:
        return (
            self.classification == ClassificationOutcome.GENUINE_WASTE
            and self.decision == Decision.APPROVED_FOR_BACKEND_VERIFICATION
            and self.quality_status == QualityStatus.CLEAR
        )


_MAX_QUALITY_CHECK_PIXELS = 25_000_000


def assess_image_quality(image_bytes: Optional[bytes]) -> QualityStatus:
    """Run a zero-cost local image quality pre-check before external classification.

    Uses already-installed Pillow (plus lazy-imported OpenCV/NumPy when present
    for Laplacian blur variance) so blurry, dark, overexposed, low-resolution,
    or corrupted photos trigger a resubmission prompt without incurring external
    classifier API latency or cost.
    """
    if not image_bytes or not isinstance(image_bytes, (bytes, bytearray)):
        return QualityStatus.INVALID_FILE
    raw = bytes(image_bytes)

    min_res = max(32, int(getattr(config, "WASTE_CLASSIFIER_MIN_RESOLUTION", 160)))
    min_bright = float(getattr(config, "WASTE_CLASSIFIER_MIN_BRIGHTNESS", 35.0))
    max_bright = float(getattr(config, "WASTE_CLASSIFIER_MAX_BRIGHTNESS", 240.0))
    blur_threshold = float(getattr(config, "WASTE_CLASSIFIER_BLUR_THRESHOLD", 60.0))

    try:
        from PIL import Image, ImageOps, ImageStat

        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as img:
                width, height = img.size
                if width <= 0 or height <= 0 or (width * height) > _MAX_QUALITY_CHECK_PIXELS:
                    return QualityStatus.CORRUPTED
                if min(width, height) < min_res:
                    return QualityStatus.LOW_RESOLUTION
                try:
                    img = ImageOps.exif_transpose(img)
                except Exception:
                    pass
                gray_img = img.convert("L")
                mean_brightness = float(ImageStat.Stat(gray_img).mean[0])
                if mean_brightness < min_bright:
                    return QualityStatus.TOO_DARK
                if mean_brightness > max_bright:
                    return QualityStatus.TOO_BRIGHT
    except Exception:
        return QualityStatus.CORRUPTED

    if blur_threshold > 0.0:
        try:
            import cv2  # type: ignore
            import numpy as np  # type: ignore

            buf = np.frombuffer(raw, dtype=np.uint8)
            gray = cv2.imdecode(buf, cv2.IMREAD_GRAYSCALE)
            if gray is None or gray.size == 0:
                return QualityStatus.CORRUPTED
            h, w = gray.shape[:2]
            if max(h, w) > 640:
                scale = 640.0 / float(max(h, w))
                gray = cv2.resize(
                    gray,
                    (max(1, int(round(w * scale))), max(1, int(round(h * scale)))),
                    interpolation=cv2.INTER_AREA,
                )
            variance = float(cv2.Laplacian(gray, cv2.CV_64F).var())
            if variance < blur_threshold:
                return QualityStatus.BLURRY
        except ImportError:
            pass
        except Exception:
            return QualityStatus.CORRUPTED

    return QualityStatus.CLEAR


def build_quality_resubmission_result(quality_status: QualityStatus) -> ClassificationResult:
    """Build a standardized UNCERTAIN / RESUBMISSION_REQUIRED result for failed local checks."""
    reason_map = {
        QualityStatus.BLURRY: "Image is too blurry to verify waste; please send a sharper photo.",
        QualityStatus.TOO_DARK: "Image is too dark to verify waste; please retake in better lighting.",
        QualityStatus.TOO_BRIGHT: "Image is overexposed to verify waste; please retake in normal lighting.",
        QualityStatus.LOW_RESOLUTION: "Image resolution is too low to verify waste; please send a clearer photo.",
        QualityStatus.CORRUPTED: "Image could not be decoded safely; please resend the photo.",
        QualityStatus.INVALID_FILE: "Image file is invalid or empty; please resend a valid waste photo.",
    }
    reason = reason_map.get(
        quality_status,
        "Image quality is insufficient to verify waste; please send a clearer photo.",
    )
    return ClassificationResult(
        classification=ClassificationOutcome.UNCERTAIN,
        confidence=0.0,
        waste_type=None,
        visual_evidence=f"Local quality check flagged {quality_status.value}.",
        quality_status=quality_status,
        reason=reason,
        decision=Decision.RESUBMISSION_REQUIRED,
    )


def parse_classification_payload(payload: Any) -> ClassificationResult:
    """Validate a decoded JSON dictionary from the external classifier service."""
    if not isinstance(payload, dict):
        raise ClassifierResponseError("Classifier response must be a JSON object.")

    normalized = dict(payload)
    for key in ("classification", "quality_status", "decision", "waste_type"):
        val = normalized.get(key)
        if isinstance(val, str):
            upper = val.strip().upper()
            normalized[key] = None if upper in ("", "NULL", "NONE") else upper

    try:
        return ClassificationResult(**normalized)
    except ValidationError as exc:
        raise ClassifierResponseError(f"Classifier schema validation failed: {exc}") from exc


class WasteClassifier(ABC):
    """Interface for Stage B waste image classification."""

    @abstractmethod
    def classify(self, image_bytes: bytes, mime_type: str) -> ClassificationResult:
        """Classify raw image bytes and return a strictly validated result."""


class HttpWasteClassifier(WasteClassifier):
    """HTTP adapter calling the isolated FastAPI waste classifier service."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        timeout_seconds: Optional[float] = None,
        max_image_bytes: Optional[int] = None,
        api_token: Optional[str] = None,
        client: Optional[httpx.Client] = None,
    ):
        self.base_url = (
            base_url if base_url is not None else getattr(config, "WASTE_CLASSIFIER_URL", "")
        ).strip().rstrip("/")
        self.timeout_seconds = (
            float(timeout_seconds)
            if timeout_seconds is not None
            else float(getattr(config, "WASTE_CLASSIFIER_TIMEOUT_SECONDS", 15.0))
        )
        self.max_image_bytes = (
            int(max_image_bytes)
            if max_image_bytes is not None
            else int(getattr(config, "WASTE_CLASSIFIER_MAX_IMAGE_BYTES", 10 * 1024 * 1024))
        )
        self.api_token = (
            api_token if api_token is not None else getattr(config, "WASTE_CLASSIFIER_API_TOKEN", "")
        ).strip()
        self._client = client

    def _validated_endpoint(self) -> str:
        if not self.base_url:
            raise ClassifierUnavailableError("WASTE_CLASSIFIER_URL is not configured.")
        parsed = urlparse(self.base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ClassifierUnavailableError(
                "WASTE_CLASSIFIER_URL must be a valid http:// or https:// URL."
            )
        return f"{self.base_url}/api/v1/classify-waste"

    def classify(self, image_bytes: bytes, mime_type: str) -> ClassificationResult:
        endpoint = self._validated_endpoint()
        if not self.api_token:
            raise ClassifierUnavailableError("WASTE_CLASSIFIER_API_TOKEN is not configured.")
        if not image_bytes:
            raise ClassifierResponseError("Image bytes are empty.")
        if len(image_bytes) > self.max_image_bytes:
            raise ClassifierResponseError(
                f"Image exceeds classifier size limit ({self.max_image_bytes} bytes)."
            )

        norm_mime = (mime_type or "").split(";", 1)[0].strip().lower()
        ext = ALLOWED_CLASSIFIER_MIME_TYPES.get(norm_mime)
        if not ext:
            raise ClassifierResponseError(f"Unsupported MIME type for classifier: {mime_type!r}")
        upload_mime = "image/jpeg" if norm_mime == "image/jpg" else norm_mime

        files = {"file": (f"whatsapp_image{ext}", image_bytes, upload_mime)}
        headers = {"Authorization": f"Bearer {self.api_token}"}

        try:
            if self._client is not None:
                response = self._client.post(endpoint, files=files, headers=headers, follow_redirects=False)
            else:
                with httpx.Client(timeout=self.timeout_seconds, follow_redirects=False) as client:
                    response = client.post(endpoint, files=files, headers=headers, follow_redirects=False)
        except httpx.TimeoutException as exc:
            logger.warning("[WASTE CLASSIFIER] Request timed out after %.1fs.", self.timeout_seconds)
            raise ClassifierUnavailableError("Waste classifier request timed out.") from exc
        except httpx.RequestError as exc:
            logger.warning("[WASTE CLASSIFIER] Service unreachable (%s).", type(exc).__name__)
            raise ClassifierUnavailableError(f"Waste classifier unavailable ({type(exc).__name__}).") from exc

        if response.status_code in (401, 403):
            logger.warning("[WASTE CLASSIFIER] Upstream auth rejected (HTTP %d).", response.status_code)
            raise ClassifierUnavailableError(
                f"Waste classifier authentication failed (HTTP {response.status_code})."
            )
        if response.status_code == 429 or response.status_code >= 500:
            logger.warning("[WASTE CLASSIFIER] Upstream HTTP %d.", response.status_code)
            raise ClassifierUnavailableError(
                f"Waste classifier returned retryable HTTP {response.status_code}."
            )
        if response.status_code != 200:
            logger.warning("[WASTE CLASSIFIER] Unexpected HTTP %d.", response.status_code)
            raise ClassifierResponseError(
                f"Waste classifier rejected request with HTTP {response.status_code}."
            )

        try:
            payload = response.json()
        except Exception as exc:
            logger.warning("[WASTE CLASSIFIER] Malformed JSON response.")
            raise ClassifierResponseError("Waste classifier returned malformed JSON.") from exc

        return parse_classification_payload(payload)


class MockWasteClassifier(WasteClassifier):
    """Deterministic mock classifier for offline unit/integration tests."""

    def __init__(
        self,
        result: Optional[ClassificationResult] = None,
        error: Optional[Exception] = None,
    ):
        self.result = result
        self.error = error
        self.calls: list[tuple[int, str]] = []

    def classify(self, image_bytes: bytes, mime_type: str) -> ClassificationResult:
        self.calls.append((len(image_bytes), mime_type))
        if self.error is not None:
            raise self.error
        if self.result is None:
            raise ClassifierResponseError("MockWasteClassifier has no configured result.")
        return self.result


_classifier_override: Optional[WasteClassifier] = None


def set_waste_classifier(classifier: Optional[WasteClassifier]) -> None:
    """Override the active classifier instance (primarily for tests)."""
    global _classifier_override
    _classifier_override = classifier


def get_waste_classifier() -> WasteClassifier:
    """Return the active WasteClassifier adapter instance."""
    if _classifier_override is not None:
        return _classifier_override
    return HttpWasteClassifier()
