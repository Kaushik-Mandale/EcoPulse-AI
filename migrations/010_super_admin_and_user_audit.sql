-- Migration 010: Super Admin role constraint & append-only user-management audit log.
-- Preserves all existing user IDs, password hashes, roles, and relationships.
-- Does NOT modify, delete, or auto-promote any existing account.

BEGIN;

ALTER TABLE users
    DROP CONSTRAINT IF EXISTS ck_users_valid_role;

ALTER TABLE users
    ADD CONSTRAINT ck_users_valid_role
    CHECK (lower(role) IN ('super_admin', 'admin', 'collector', 'driver', 'citizen'));

CREATE TABLE IF NOT EXISTS user_management_audit_logs (
    id SERIAL PRIMARY KEY,
    actor_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    actor_email VARCHAR(120),
    actor_role VARCHAR(20),
    target_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
    target_email VARCHAR(120),
    action VARCHAR(50) NOT NULL,
    old_values JSONB,
    new_values JSONB,
    created_at TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS ix_user_audit_actor_id ON user_management_audit_logs(actor_user_id);
CREATE INDEX IF NOT EXISTS ix_user_audit_target_id ON user_management_audit_logs(target_user_id);
CREATE INDEX IF NOT EXISTS ix_user_audit_created_at ON user_management_audit_logs(created_at DESC);

COMMIT;
