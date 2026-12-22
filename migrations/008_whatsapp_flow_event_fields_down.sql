-- Revert migration 008_whatsapp_flow_event_fields.sql

BEGIN;

ALTER TABLE event_reports
    DROP COLUMN IF EXISTS event_start_time,
    DROP COLUMN IF EXISTS event_end_time,
    DROP COLUMN IF EXISTS cleaning_required;

COMMIT;
