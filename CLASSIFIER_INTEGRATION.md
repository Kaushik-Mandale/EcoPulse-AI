# EcoPulse-AI — Waste Classifier Integration (`Stage A` + `Stage B`)

**Date:** 2026-12-27  
**External Classifier Repository:** https://github.com/chaudharihitesh677-gif/ecopulse-waste-classifier  
**Main Repository Branch:** `recovery/imageguard-from-reviewed-commit`

---

## 1. Architecture Overview

The integration preserves **two distinct verification stages** and applies them strictly to the **WhatsApp waste-photo → location → complaint creation** flow (`GC_CONFIRM`, general complaints, event registration, complaint updates, and all other WhatsApp menus are untouched):

- **Stage A — Existing ImageGuard** ([duplicate_image_service.py](file:///D:/EcoPulse-AI-whatsapp-hotfix/server/services/duplicate_image_service.py))
  - SHA-256 exact match + pHash perceptual hash match.
  - 30-day window, category/location matching, PostgreSQL transaction-scoped advisory locks.
  - **Not replaced** by the classifier.
- **Stage B — External Waste Classifier Adapter** ([waste_classifier_service.py](file:///D:/EcoPulse-AI-whatsapp-hotfix/server/services/waste_classifier_service.py))
  - Calls the isolated FastAPI service (`POST /api/v1/classify-waste`) over HTTP via `httpx`.
  - Validates `WASTE_CLASSIFIER_URL` (`http://` or `https://` only) and disables redirects (`follow_redirects=False`).
  - Local image-quality gates (`BLURRY`, `TOO_DARK`, `TOO_BRIGHT`, `LOW_RESOLUTION`, `CORRUPTED`) + Gemini Vision run inside the external service.
  - Strict Pydantic response validation (`ClassificationResult`) enforcing `confidence >= WASTE_CLASSIFIER_MIN_CONFIDENCE` and `quality_status == CLEAR` before approving `GENUINE_WASTE`.

---

## 2. Photo-Stage vs Location-Stage Duplicate Detection

- **Photo ingestion (`STEP 2`, `if media_id:`):** Location (`latitude`, `longitude`, `location_address`) is not yet provided at photo ingestion, so `find_duplicate_complaint()` cannot conclusively confirm location-dependent duplicates at this stage (it returns `action="review"` rather than `action="link"`). As a result, a duplicate photo may still invoke Stage B before location is received.
- **Location confirmation (`STEP 3`, authoritative check):** Once GPS coordinates or a manual address are supplied, `find_duplicate_complaint()` runs inside the complaint-creation transaction with PostgreSQL advisory locking, enforcing exact SHA-256 / pHash + category + location matching, linking confirmed duplicates (`duplicate_review_status="linked_duplicate"`), preserving `needs_review` for uncertain matches, and suppressing duplicate `DriverTask` creation.

---

## 3. Canonical Waste Category vs Classifier Detail

- The canonical complaint `waste_type` (`"Mixed Municipal Waste"`) is **not** overwritten by the classifier's `waste_type` label (e.g., `"GARBAGE_PILE"`). This guarantees continuity with legacy complaints and ImageGuard's exact `categories_match()` check.
- Detailed classifier output (`classification`, `confidence`, `waste_type`, `visual_evidence`, `quality_status`, `reason`, `decision`) is stored separately under `pending_complaint_data["waste_classification"]`.

---

## 4. `media_id` vs `media_url` Scope

- **`media_id` (Meta WhatsApp Cloud API webhooks):** Runs the full Stage A + Stage B pipeline and uses the in-memory `_raw_bytes_out` side buffer so `fetch_and_store_meta_media()` remains JSON-serializable.
- **`media_url` (local simulator / pre-hosted reference path):** Proceeds directly to `AWAITING_LOCATION` without calling Stage B (no raw image bytes downloaded).

---

## 5. Failure Policy & Webhook Retry Semantics

- Timeout, HTTP `429`/`5xx`, invalid/missing `WASTE_CLASSIFIER_URL`, HTTP `400`, malformed JSON, or schema validation failure **never silently approves** an image.
- Preserves `citizen.conversation_state = "AWAITING_PHOTO"`, creates **no** `Complaint` and **no** `DriverTask`, sends the bilingual `waste_classifier_unavailable` message, and returns `{"status": "classifier_unavailable", "retryable": True}` so the user can resend the photo cleanly once the classifier recovers. (It intentionally does **not** raise `RetryableWhatsAppError` so Meta webhook delivery is acknowledged without blocking retries or causing repeated user prompts.)
- Duplicate webhook redelivery of the same `media_id` while already in `AWAITING_LOCATION` skips re-classification.

---

## 6. Dependency Assessment

The external classifier's `requirements.txt` pins heavy ML/SDK dependencies (`opencv-python-headless==5.1.0.95`, `numpy==2.5.5`, `google-genai==3.12.0`, `pillow==13.0.0`, `fastapi==0.168.4`).

**Decision:** Do **NOT** merge the external `requirements.txt` into the main backend. Deploy the external classifier as an isolated FastAPI service and call it through `HttpWasteClassifier` (`httpx` and `pydantic` are already installed in the main backend).

---

## 7. Configuration (Opt-In, Separate from WhatsApp Workflow)

| Environment Variable | Default | Purpose |
| :--- | :--- | :--- |
| `WASTE_CLASSIFIER_ENABLED` | `false` | Enables Stage B verification on WhatsApp waste photos |
| `WASTE_CLASSIFIER_URL` | `""` | Base URL of the isolated classifier service (`http://` or `https://` only) |
| `WASTE_CLASSIFIER_TIMEOUT_SECONDS` | `15.0` | HTTP request timeout |
| `WASTE_CLASSIFIER_MAX_IMAGE_BYTES` | `10485760` | Maximum image payload (10 MB) |
| `WASTE_CLASSIFIER_MIN_CONFIDENCE` | `0.60` | Minimum confidence to accept `GENUINE_WASTE` |

---

## 8. Bilingual WhatsApp Templates

Added to [whatsapp_templates.py](file:///D:/EcoPulse-AI-whatsapp-hotfix/server/services/whatsapp_templates.py) (both `mr` and `en`):
- `waste_genuine_accepted`
- `waste_duplicate_confirmed`
- `waste_not_waste_rejected`
- `waste_poor_quality_resubmit`
- `waste_classifier_unavailable`
