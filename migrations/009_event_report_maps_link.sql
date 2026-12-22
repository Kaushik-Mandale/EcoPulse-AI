-- Backward-compatible migration adding optional Google Maps link for WhatsApp Flow event registrations.
-- Preserves all existing event_reports columns and records.

BEGIN;

ALTER TABLE event_reports
ADD COLUMN IF NOT EXISTS maps_link VARCHAR(512);

COMMIT;
