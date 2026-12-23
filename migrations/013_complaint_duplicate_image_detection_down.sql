-- Rollback migration 013_complaint_duplicate_image_detection.sql

BEGIN;

DROP INDEX IF EXISTS ix_complaints_duplicate_of_complaint_id;
DROP INDEX IF EXISTS ix_complaints_image_phash;
DROP INDEX IF EXISTS ix_complaints_image_sha256;

ALTER TABLE complaints
    DROP COLUMN IF EXISTS duplicate_review_status,
    DROP COLUMN IF EXISTS duplicate_match_type,
    DROP COLUMN IF EXISTS duplicate_of_complaint_id,
    DROP COLUMN IF EXISTS image_phash,
    DROP COLUMN IF EXISTS image_sha256;

COMMIT;
