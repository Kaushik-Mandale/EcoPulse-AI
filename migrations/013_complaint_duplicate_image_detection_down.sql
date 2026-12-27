-- Rollback migration 013_complaint_duplicate_image_detection.sql
-- Refuse to drop ImageGuard columns if duplicate detection metadata is populated.

BEGIN;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM information_schema.columns
        WHERE table_schema = current_schema()
          AND table_name = 'complaints'
          AND column_name = 'image_sha256'
    ) AND EXISTS (
        SELECT 1 FROM complaints
        WHERE image_sha256 IS NOT NULL
           OR image_phash IS NOT NULL
           OR duplicate_of_complaint_id IS NOT NULL
           OR duplicate_match_type IS NOT NULL
           OR duplicate_review_status IS NOT NULL
    ) THEN
        RAISE EXCEPTION 'Cannot downgrade 013 while ImageGuard hashes or duplicate links exist in complaints';
    END IF;
END $$;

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
