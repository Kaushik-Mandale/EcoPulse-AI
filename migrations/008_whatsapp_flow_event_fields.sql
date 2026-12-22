-- Backward-compatible migration for WhatsApp Flow Event Registration fields.
-- Adds nullable start time, end time, and cleaning requirement columns
-- while preserving the existing event_time column and all existing records.

BEGIN;

ALTER TABLE event_reports
    ADD COLUMN IF NOT EXISTS event_start_time VARCHAR(16),
    ADD COLUMN IF NOT EXISTS event_end_time VARCHAR(16),
    ADD COLUMN IF NOT EXISTS cleaning_required VARCHAR(40);

COMMIT;
