-- Migration 013: Lightweight duplicate image detection columns on complaints.
-- Adds nullable SHA-256 hash, perceptual hash (pHash), canonical duplicate link,
-- match type, and review status without modifying existing rows.

BEGIN;

ALTER TABLE complaints
    ADD COLUMN IF NOT EXISTS image_sha256 VARCHAR(64),
    ADD COLUMN IF NOT EXISTS image_phash VARCHAR(32),
    ADD COLUMN IF NOT EXISTS duplicate_of_complaint_id INTEGER REFERENCES complaints(id) ON DELETE SET NULL,
    ADD COLUMN IF NOT EXISTS duplicate_match_type VARCHAR(20),
    ADD COLUMN IF NOT EXISTS duplicate_review_status VARCHAR(20);

CREATE INDEX IF NOT EXISTS ix_complaints_image_sha256 ON complaints(image_sha256);
CREATE INDEX IF NOT EXISTS ix_complaints_image_phash ON complaints(image_phash);
CREATE INDEX IF NOT EXISTS ix_complaints_duplicate_of_complaint_id ON complaints(duplicate_of_complaint_id);

COMMIT;
