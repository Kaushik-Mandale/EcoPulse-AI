-- Migration 014: Native WhatsApp location sharing support for event_reports.
-- All columns are nullable so existing historical records and venue addresses remain untouched.

BEGIN;

ALTER TABLE event_reports
    ADD COLUMN IF NOT EXISTS end_time VARCHAR(8),
    ADD COLUMN IF NOT EXISTS cleaning_required VARCHAR(40),
    ADD COLUMN IF NOT EXISTS location_name VARCHAR(255),
    ADD COLUMN IF NOT EXISTS maps_url VARCHAR(512),
    ADD COLUMN IF NOT EXISTS location_request_message_id VARCHAR(128),
    ADD COLUMN IF NOT EXISTS location_message_id VARCHAR(128),
    ADD COLUMN IF NOT EXISTS location_received_at TIMESTAMPTZ,
    ADD COLUMN IF NOT EXISTS location_expires_at TIMESTAMPTZ;

CREATE UNIQUE INDEX IF NOT EXISTS uq_event_reports_location_request_message_id
    ON event_reports(location_request_message_id)
    WHERE location_request_message_id IS NOT NULL AND location_request_message_id <> '';

CREATE UNIQUE INDEX IF NOT EXISTS uq_event_reports_location_message_id
    ON event_reports(location_message_id)
    WHERE location_message_id IS NOT NULL AND location_message_id <> '';

CREATE INDEX IF NOT EXISTS ix_event_reports_status ON event_reports(status);

COMMIT;
