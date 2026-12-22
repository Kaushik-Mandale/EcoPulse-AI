-- Rollback migration 010_super_admin_and_user_audit.sql.
-- Safety guard: refuses to drop the constraint while any super_admin account exists.
-- Reassign or remove super_admin accounts explicitly before rolling back.

BEGIN;

DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM users WHERE lower(role) = 'super_admin') THEN
        RAISE EXCEPTION 'Cannot rollback migration 010 while super_admin accounts exist in users.';
    END IF;
END $$;

DROP TABLE IF EXISTS user_management_audit_logs CASCADE;
ALTER TABLE users DROP CONSTRAINT IF EXISTS ck_users_valid_role;

COMMIT;
