"""Security and regression tests for Super Admin & RBAC User Management."""
import uuid
import pytest
from fastapi.testclient import TestClient

from server.database.db import Base, SessionLocal, engine
from server.main import app
from server.models.user import User
from server.models.user_audit import UserManagementAuditLog
from server.utils.security import create_access_token, hash_password


@pytest.fixture
def db():
    Base.metadata.create_all(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def client():
    return TestClient(app)


def _make_user(db, role: str, *, is_active: bool = True, is_locked: bool = False) -> User:
    tag = uuid.uuid4().hex[:8]
    u = User(
        full_name=f"RBAC {role} {tag}",
        email=f"rbac_{role}_{tag}@ecopulse.test",
        employee_id=f"EMP-{role[:3].upper()}-{tag.upper()}",
        hashed_password=hash_password("StrongPass123!"),
        role=role,
        ward="Ward 12",
        is_active=is_active,
        is_locked=is_locked,
        failed_attempts=5 if is_locked else 0,
    )
    db.add(u)
    db.commit()
    db.refresh(u)
    return u


def _auth(user: User) -> dict:
    token = create_access_token({"sub": user.email, "role": user.role, "id": user.id})
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def actors(db):
    created = {
        "super_admin": _make_user(db, "super_admin"),
        "admin": _make_user(db, "admin"),
        "collector": _make_user(db, "collector"),
        "driver": _make_user(db, "driver"),
        "citizen": _make_user(db, "citizen"),
    }
    yield created
    ids = [u.id for u in created.values()]
    db.query(UserManagementAuditLog).filter(
        UserManagementAuditLog.actor_user_id.in_(ids)
        | UserManagementAuditLog.target_user_id.in_(ids)
    ).delete(synchronize_session=False)
    db.query(User).filter(User.email.like("rbac_%@ecopulse.test")).delete(synchronize_session=False)
    db.query(User).filter(User.email.like("created_%@ecopulse.test")).delete(synchronize_session=False)
    db.commit()


def test_super_admin_can_create_all_roles_and_audit_omits_secrets(db, client, actors):
    headers = _auth(actors["super_admin"])
    created_ids = []
    for role in ("super_admin", "admin", "collector", "driver", "citizen"):
        tag = uuid.uuid4().hex[:6]
        res = client.post(
            "/api/admin/users",
            headers=headers,
            json={
                "full_name": f"Created {role}",
                "email": f"created_{role}_{tag}@ecopulse.test",
                "password": "SafeNewPassword123!",
                "role": role,
                "ward": "Ward 12",
            },
        )
        assert res.status_code == 201, res.text
        data = res.json()
        assert data["role"] == role
        assert "hashed_password" not in data
        assert "password" not in data
        created_ids.append(data["id"])

    audit_res = client.get("/api/admin/users/audit-logs", headers=headers)
    assert audit_res.status_code == 200
    logs = [l for l in audit_res.json() if l["target_user_id"] in created_ids]
    assert len(logs) == 5
    for log in logs:
        assert log["action"] == "USER_CREATED"
        serialized = str(log)
        assert "SafeNewPassword123!" not in serialized
        assert "hashed_password" not in serialized


def test_admin_cannot_create_admin_or_super_admin_or_escalate(db, client, actors):
    headers = _auth(actors["admin"])
    for forbidden_role in ("admin", "super_admin"):
        res = client.post(
            "/api/admin/users",
            headers=headers,
            json={
                "full_name": "Blocked Escalation",
                "email": f"created_block_{uuid.uuid4().hex[:6]}@ecopulse.test",
                "password": "SafeNewPassword123!",
                "role": forbidden_role,
            },
        )
        assert res.status_code == 403

    # Admin CAN create driver/collector/citizen
    ok = client.post(
        "/api/admin/users",
        headers=headers,
        json={
            "full_name": "Allowed Driver",
            "email": f"created_drv_{uuid.uuid4().hex[:6]}@ecopulse.test",
            "password": "SafeNewPassword123!",
            "role": "driver",
        },
    )
    assert ok.status_code == 201

    # Admin cannot self-promote or promote others
    assert client.patch(
        f"/api/admin/users/{actors['admin'].id}/role",
        headers=headers,
        json={"role": "super_admin"},
    ).status_code == 403
    assert client.patch(
        f"/api/admin/users/{actors['driver'].id}/role",
        headers=headers,
        json={"role": "super_admin"},
    ).status_code == 403

    # Admin cannot reset passwords, view audit logs, or modify super_admin
    assert client.post(
        f"/api/admin/users/{actors['driver'].id}/reset-password",
        headers=headers,
        json={"new_password": "AnotherPassword123!"},
    ).status_code == 403
    assert client.get("/api/admin/users/audit-logs", headers=headers).status_code == 403
    assert client.patch(
        f"/api/admin/users/{actors['super_admin'].id}/status",
        headers=headers,
        json={"is_active": False},
    ).status_code == 403


def test_collector_retains_operations_but_blocked_from_admin_user_mgmt(db, client, actors):
    headers = _auth(actors["collector"])
    # Operational access preserved
    assert client.get("/api/admin/metrics", headers=headers).status_code == 200
    assert client.get("/api/admin/complaints", headers=headers).status_code == 200
    assert client.get("/api/admin/event-reports", headers=headers).status_code == 200
    assert client.get("/api/admin/drivers", headers=headers).status_code == 200
    assert client.get("/api/admin/bins", headers=headers).status_code == 200

    # Unrestricted admin & user management blocked
    assert client.get("/api/admin/users", headers=headers).status_code == 403
    assert client.get("/api/admin/users/audit-logs", headers=headers).status_code == 403
    assert client.post("/api/admin/users", headers=headers, json={
        "full_name": "Nope",
        "email": f"created_nope_{uuid.uuid4().hex[:6]}@ecopulse.test",
        "password": "SafeNewPassword123!",
        "role": "driver",
    }).status_code == 403
    assert client.post("/api/admin/drivers", headers=headers, json={
        "full_name": "Nope",
        "email": f"created_nope2_{uuid.uuid4().hex[:6]}@ecopulse.test",
        "password": "SafeNewPassword123!",
    }).status_code == 403


def test_driver_and_citizen_blocked_from_admin_and_operations_apis(db, client, actors):
    for role in ("driver", "citizen"):
        headers = _auth(actors[role])
        assert client.get("/api/admin/users", headers=headers).status_code == 403
        assert client.get("/api/admin/complaints", headers=headers).status_code == 403
        assert client.get("/api/admin/event-reports", headers=headers).status_code == 403
        assert client.get("/api/admin/metrics", headers=headers).status_code == 403


def test_last_active_super_admin_cannot_be_demoted_or_deactivated(db, client, actors):
    # Temporarily deactivate any other super_admins created by prior tests
    sa = actors["super_admin"]
    other_supers = db.query(User).filter(User.role == "super_admin", User.id != sa.id).all()
    prev_states = {u.id: u.is_active for u in other_supers}
    for u in other_supers:
        u.is_active = False
    db.commit()

    try:
        headers = _auth(sa)
        demote = client.patch(f"/api/admin/users/{sa.id}/role", headers=headers, json={"role": "admin"})
        assert demote.status_code in (400, 409)

        deactivate = client.patch(f"/api/admin/users/{sa.id}/status", headers=headers, json={"is_active": False})
        assert deactivate.status_code in (400, 409)

        db.refresh(sa)
        assert sa.role == "super_admin"
        assert sa.is_active is True
    finally:
        for u in other_supers:
            u.is_active = prev_states[u.id]
        db.commit()


def test_super_admin_password_reset_and_unlock_work_without_leaking_password(db, client, actors):
    locked_user = _make_user(db, "driver", is_locked=True)
    headers = _auth(actors["super_admin"])

    unlock_res = client.post(f"/api/admin/users/{locked_user.id}/unlock", headers=headers)
    assert unlock_res.status_code == 200
    assert unlock_res.json()["is_locked"] is False
    assert unlock_res.json()["failed_attempts"] == 0

    reset_res = client.post(
        f"/api/admin/users/{locked_user.id}/reset-password",
        headers=headers,
        json={"new_password": "BrandNewResetPassword99!"},
    )
    assert reset_res.status_code == 200
    assert "BrandNewResetPassword99!" not in reset_res.text

    login_res = client.post(
        "/api/auth/login",
        json={"email": locked_user.email, "password": "BrandNewResetPassword99!"},
    )
    assert login_res.status_code == 200
