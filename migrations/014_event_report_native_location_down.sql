-- Rollback for Migration 014: Removes native WhatsApp location columns from event_reports.
-- WARNING: Dropping columns discards captured location_request_message_id / location_message_id / maps_url metadata.

BEGIN;

DROP INDEX IF EXISTS ix_event_reports_status;
DROP INDEX IF EXISTS uq_event_reports_location_message_id;
DROP INDEX IF EXISTS uq_event_reports_location_request_message_id;

ALTER TABLE event_reports
    DROP COLUMN IF EXISTS location_expires_at,
    DROP COLUMN IF EXISTS location_received_at,
    DROP COLUMN IF EXISTS location_message_id,
    DROP COLUMN IF EXISTS location_request_message_id,
    DROP COLUMN IF EXISTS maps_url,
    DROP COLUMN IF EXISTS location_name,
    DROP COLUMN IF EXISTS cleaning_required,
    DROP COLUMN IF EXISTS end_time;

COMMIT;
