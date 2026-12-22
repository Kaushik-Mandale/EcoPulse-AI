"""Regression tests for Meta WhatsApp Flow Event Registration integration."""
import hashlib
import hmac
import json
import uuid
from datetime import datetime, timedelta, timezone
import pytest
from fastapi.testclient import TestClient

from server.database.db import Base, SessionLocal, engine
from server.main import app
from server.models.complaint import Complaint
from server.models.event_report import EventReport
from server.models.task import DriverTask
from server.models.user import User
from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage
from server.services.whatsapp_service import WhatsAppService
from server.utils.config import config
from server.utils.security import create_access_token, hash_password


@pytest.fixture
def db():
    from sqlalchemy import inspect, text

    Base.metadata.create_all(bind=engine)
    if engine.dialect.name == "sqlite":
        insp = inspect(engine)
        if "event_reports" in insp.get_table_names():
            cols = {c["name"] for c in insp.get_columns("event_reports")}
            with engine.connect() as conn:
                if "event_start_time" not in cols:
                    conn.execute(text("ALTER TABLE event_reports ADD COLUMN event_start_time VARCHAR(16)"))
                if "event_end_time" not in cols:
                    conn.execute(text("ALTER TABLE event_reports ADD COLUMN event_end_time VARCHAR(16)"))
                if "cleaning_required" not in cols:
                    conn.execute(text("ALTER TABLE event_reports ADD COLUMN cleaning_required VARCHAR(40)"))
                if "maps_link" not in cols:
                    conn.execute(text("ALTER TABLE event_reports ADD COLUMN maps_link VARCHAR(512)"))
                conn.commit()
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def sent_messages(monkeypatch):
    messages = []

    def _capture(to_phone, message_text, buttons=None, interactive=None):
        messages.append({
            "to": to_phone,
            "text": message_text,
            "buttons": buttons,
            "interactive": interactive,
        })
        return {"status": "simulated", "type": "interactive" if interactive else "text"}

    monkeypatch.setattr(WhatsAppService, "send_meta_whatsapp", staticmethod(_capture))
    return messages


@pytest.fixture
def citizen(db):
    run_id = uuid.uuid4().hex[:10]
    phone = f"91{int(run_id, 16) % 10**10:010d}"
    c = WhatsAppCitizen(
        phone_number=phone,
        full_name="Flow Event Test Citizen",
        ward="Ward 12",
        is_authorized=True,
        preferred_language="en",
        conversation_state="IDLE",
        pending_complaint_data=None,
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    yield c
    db.query(EventReport).filter(EventReport.whatsapp_citizen_id == c.id).delete(synchronize_session=False)
    db.query(DriverTask).filter(
        DriverTask.complaint_id.in_(
            db.query(Complaint.id).filter(Complaint.whatsapp_citizen_id == c.id)
        )
    ).delete(synchronize_session=False)
    db.query(Complaint).filter(Complaint.whatsapp_citizen_id == c.id).delete(synchronize_session=False)
    db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.phone_number == c.phone_number).delete(synchronize_session=False)
    db.query(WhatsAppCitizen).filter(WhatsAppCitizen.id == c.id).delete(synchronize_session=False)
    db.commit()


def _future_date_iso() -> str:
    return (datetime.now(timezone.utc).date() + timedelta(days=14)).strftime("%Y-%m-%d")


def _signed_webhook(client: TestClient, secret: str, sender: str, msg_id: str, interactive: dict):
    payload = {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "100000001",
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "15550000001", "phone_number_id": "100000001"},
                    "messages": [{
                        "from": sender,
                        "id": msg_id,
                        "timestamp": "1710000500",
                        "type": "interactive",
                        "interactive": interactive,
                    }],
                },
                "field": "messages",
            }],
        }],
    }
    raw = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(secret.encode("utf-8"), raw, hashlib.sha256).hexdigest()
    return client.post(
        "/api/whatsapp/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig},
    )


def test_full_menu_has_nine_unique_entries_with_event_registration(db, citizen, sent_messages):
    res = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="OPEN_FULL_MENU")
    assert res["status"] == "full_menu_presented"
    rows = sent_messages[-1]["interactive"]["action"]["sections"][0]["rows"]
    assert len(rows) == 9
    ids = [r["id"] for r in rows]
    assert len(set(ids)) == 9
    assert ids[3] == "MENU_EVENT_REGISTRATION"


def test_event_registration_launches_flow_with_unique_bound_token(db, citizen, sent_messages):
    res1 = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="MENU_EVENT_REGISTRATION")
    assert res1["status"] == "event_flow_launched"
    flow1 = sent_messages[-1]["interactive"]
    assert flow1["type"] == "flow"
    params1 = flow1["action"]["parameters"]
    assert params1["flow_id"] == "1766727588136722"
    assert params1["flow_cta"] == "Register Event"
    assert params1["flow_action"] == "navigate"
    assert params1["flow_message_version"] == "3"
    token1 = params1["flow_token"]
    assert token1

    db.refresh(citizen)
    pending1 = json.loads(citizen.pending_complaint_data)
    assert pending1["flow"] == "event_flow"
    assert pending1["flow_token_hash"] != token1

    res2 = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="MENU_EVENT_REGISTRATION")
    assert res2["status"] == "event_flow_launched"
    token2 = sent_messages[-1]["interactive"]["action"]["parameters"]["flow_token"]
    assert token2 != token1


def test_valid_nfm_reply_creates_single_event_report_and_ignores_spoofed_phone(db, citizen, sent_messages, monkeypatch):
    client = TestClient(app)
    secret = "test_event_flow_webhook_secret"
    monkeypatch.setattr(config, "META_APP_SECRET", secret)

    # Launch flow to bind token
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="MENU_EVENT_REGISTRATION")
    flow_token = sent_messages[-1]["interactive"]["action"]["parameters"]["flow_token"]
    sent_messages.clear()

    event_date = _future_date_iso()
    msg_id = f"wamid.flow_{uuid.uuid4().hex}"
    response_json = json.dumps({
        "flow_token": flow_token,
        "event_category": "Wedding",
        "event_date": event_date,
        "event_start_time": "18:00",
        "event_end_time": "22:00",
        "cleaning_required": "yes",
        "location_address": "City Hall Lawn, Dhule",
        "phone_number": "910000000000",  # spoofed phone must be ignored
    })

    res = _signed_webhook(client, secret, citizen.phone_number, msg_id, {
        "type": "nfm_reply",
        "nfm_reply": {"response_json": response_json},
    })
    assert res.status_code == 200
    assert len(sent_messages) == 1
    assert "Pending Approval" in sent_messages[0]["text"]

    events = db.query(EventReport).filter(EventReport.whatsapp_citizen_id == citizen.id).all()
    assert len(events) == 1
    ev = events[0]
    assert ev.source_message_id == msg_id
    assert ev.category == "Wedding"
    assert ev.event_date.isoformat() == event_date
    assert ev.event_start_time == "06:00 PM"
    assert ev.event_end_time == "10:00 PM"
    assert ev.cleaning_required == "yes"
    assert ev.status == "pending_approval"
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0
    assert db.query(DriverTask).count() == 0 or db.query(DriverTask).filter(
        DriverTask.complaint_id.in_(db.query(Complaint.id).filter(Complaint.whatsapp_citizen_id == citizen.id))
    ).count() == 0

    # Duplicate webhook delivery must not create a second EventReport
    res_dup = _signed_webhook(client, secret, citizen.phone_number, msg_id, {
        "type": "nfm_reply",
        "nfm_reply": {"response_json": response_json},
    })
    assert res_dup.status_code == 200
    assert db.query(EventReport).filter(EventReport.whatsapp_citizen_id == citizen.id).count() == 1


def test_invalid_flow_token_and_missing_fields_rejected(db, citizen, sent_messages, monkeypatch):
    client = TestClient(app)
    secret = "test_event_flow_reject_secret"
    monkeypatch.setattr(config, "META_APP_SECRET", secret)

    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="MENU_EVENT_REGISTRATION")
    valid_token = sent_messages[-1]["interactive"]["action"]["parameters"]["flow_token"]
    sent_messages.clear()

    # Forged token
    bad_tok = _signed_webhook(client, secret, citizen.phone_number, f"wamid.badtok_{uuid.uuid4().hex}", {
        "type": "nfm_reply",
        "nfm_reply": {"response_json": json.dumps({
            "flow_token": "forged_token_123",
            "event_category": "Festival",
            "event_date": _future_date_iso(),
            "event_start_time": "10:00",
        })},
    })
    assert bad_tok.status_code == 200
    assert db.query(EventReport).filter(EventReport.whatsapp_citizen_id == citizen.id).count() == 0

    # Missing required fields with valid token
    bad_fields = _signed_webhook(client, secret, citizen.phone_number, f"wamid.badfld_{uuid.uuid4().hex}", {
        "type": "nfm_reply",
        "nfm_reply": {"response_json": json.dumps({
            "flow_token": valid_token,
            "event_category": "",
            "event_date": "2020-01-01",
            "event_start_time": "not-a-time",
        })},
    })
    assert bad_fields.status_code == 200
    assert db.query(EventReport).filter(EventReport.whatsapp_citizen_id == citizen.id).count() == 0


def test_invalid_webhook_signature_rejected_for_nfm_reply(db, citizen, sent_messages, monkeypatch):
    client = TestClient(app)
    monkeypatch.setattr(config, "META_APP_SECRET", "real_secret")
    raw = json.dumps({
        "object": "whatsapp_business_account",
        "entry": [{"id": "1", "changes": [{"value": {"messages": []}, "field": "messages"}]}],
    }).encode("utf-8")
    res = client.post(
        "/api/whatsapp/webhook",
        content=raw,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": "sha256=invalid"},
    )
    assert res.status_code == 403


def test_admin_event_reports_endpoint_exposes_flow_fields(db, citizen, sent_messages):
    client = TestClient(app)
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="MENU_EVENT_REGISTRATION")
    token = sent_messages[-1]["interactive"]["action"]["parameters"]["flow_token"]
    ev_date = _future_date_iso()
    res = WhatsAppService.handle_incoming_message(
        db=db,
        sender_phone=citizen.phone_number,
        message_type="interactive",
        interactive_subtype="nfm_reply",
        text_body=json.dumps({
            "flow_token": token,
            "event_category": "Clean-up Drive",
            "event_date": ev_date,
            "event_start_time": "08:00",
            "event_end_time": "11:00",
            "cleaning_required": "post_event",
            "location_address": "Gandhi Park, Dhule",
        }),
        message_id=f"wamid.adminev_{uuid.uuid4().hex}",
    )
    assert res["status"] == "event_created"

    admin_user = User(
        full_name="Flow Test Admin",
        email=f"admin_flow_{uuid.uuid4().hex[:6]}@ecopulse.test",
        employee_id=f"EMP-{uuid.uuid4().hex[:6].upper()}",
        role="admin",
        hashed_password=hash_password("TestPass123!"),
        is_active=True,
    )
    db.add(admin_user)
    db.commit()
    try:
        assert client.get("/api/admin/event-reports").status_code == 401
        jwt = create_access_token({"sub": admin_user.email, "role": "admin"})
        api_res = client.get("/api/admin/event-reports", headers={"Authorization": f"Bearer {jwt}"})
        assert api_res.status_code == 200
        matches = [r for r in api_res.json() if r["reference_id"] == res["reference_id"]]
        assert len(matches) == 1
        item = matches[0]
        assert item["category"] == "Clean-up Drive"
        assert item["event_date"] == ev_date
        assert item["event_start_time"] == "08:00 AM"
        assert item["event_end_time"] == "11:00 AM"
        assert item["cleaning_required"] == "post_event"
        assert item["status"] == "pending_approval"
    finally:
        db.query(User).filter(User.id == admin_user.id).delete(synchronize_session=False)
        db.commit()


@pytest.mark.parametrize(
    ("active_state", "pending_data"),
    [
        ("AWAITING_PHOTO", {"flow": "waste"}),
        ("AWAITING_LOCATION", {"flow": "waste", "image_url": "r2:complaints/keep_me.jpg"}),
        ("GENERAL_COMPLAINT_CATEGORY", {"flow": "general_complaint"}),
        ("GENERAL_COMPLAINT_DESCRIPTION", {"flow": "general_complaint", "category_id": "OTHER"}),
        ("GENERAL_COMPLAINT_LOCATION", {"flow": "general_complaint", "category_id": "POTHOLE", "description": "Big pothole"}),
        ("GENERAL_COMPLAINT_CONFIRMATION", {"flow": "general_complaint", "category_id": "POTHOLE", "location_address": "Sakri Road"}),
    ],
)
def test_event_registration_does_not_overwrite_active_complaint_workflow(
    db, citizen, sent_messages, active_state, pending_data
):
    original_pending = json.dumps(pending_data)
    citizen.conversation_state = active_state
    citizen.pending_complaint_data = original_pending
    db.commit()

    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "interactive", text_body="MENU_EVENT_REGISTRATION"
    )
    db.refresh(citizen)

    assert res["status"] == "workflow_in_progress"
    assert "cancel" in res["reply"].lower()
    assert citizen.conversation_state == active_state
    assert citizen.pending_complaint_data == original_pending
    assert len(sent_messages) == 1
    assert sent_messages[0]["interactive"] is None


_CHAT_EVENT_STATES = [
    ("AWAITING_EVENT_CATEGORY", {"flow": "event"}),
    ("AWAITING_EVENT_DATE", {"flow": "event", "category": "उत्सव / Festival"}),
    ("AWAITING_EVENT_TIME", {"flow": "event", "category": "उत्सव / Festival", "event_date": "2026-12-30"}),
    ("AWAITING_EVENT_LOCATION", {"flow": "event", "category": "उत्सव / Festival", "event_date": "2026-12-30", "event_time": "06:00 PM"}),
    ("AWAITING_EVENT_CONFIRMATION", {"flow": "event", "category": "उत्सव / Festival", "event_date": "2026-12-30", "event_time": "06:00 PM", "location_address": "City Ground, Dhule"}),
]


@pytest.mark.parametrize(("active_state", "pending_data"), _CHAT_EVENT_STATES)
def test_menu_event_registration_blocked_during_chat_event_states(
    db, citizen, sent_messages, active_state, pending_data
):
    original_pending = json.dumps(pending_data)
    citizen.conversation_state = active_state
    citizen.pending_complaint_data = original_pending
    db.commit()

    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "interactive", text_body="MENU_EVENT_REGISTRATION"
    )
    db.refresh(citizen)

    assert res["status"] == "workflow_in_progress"
    assert citizen.conversation_state == active_state
    assert citizen.pending_complaint_data == original_pending
    assert len(sent_messages) == 1
    assert sent_messages[0]["interactive"] is None


@pytest.mark.parametrize(("active_state", "pending_data"), _CHAT_EVENT_STATES)
def test_typing_4_during_chat_event_states_never_launches_flow(
    db, citizen, sent_messages, active_state, pending_data
):
    original_pending = json.dumps(pending_data)
    citizen.conversation_state = active_state
    citizen.pending_complaint_data = original_pending
    db.commit()

    res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "text", text_body="4"
    )
    db.refresh(citizen)

    assert res["status"] != "event_flow_launched"
    assert all(
        not (m["interactive"] and m["interactive"].get("type") == "flow")
        for m in sent_messages
    )

    if active_state == "AWAITING_EVENT_CATEGORY":
        # Preserve existing chat-based Event Reporting: "4" selects Festival category
        assert res["status"] == "awaiting_event_date"
        assert citizen.conversation_state == "AWAITING_EVENT_DATE"
        assert json.loads(citizen.pending_complaint_data)["category"] == "उत्सव / Festival"
    elif active_state == "AWAITING_EVENT_TIME":
        # Preserve existing chat-based Event Reporting: "4" parses as 04:00 AM (%H format)
        assert res["status"] == "awaiting_event_location"
        assert citizen.conversation_state == "AWAITING_EVENT_LOCATION"
        assert json.loads(citizen.pending_complaint_data)["event_time"] == "04:00 AM"
    else:
        assert citizen.conversation_state == active_state
        assert citizen.pending_complaint_data == original_pending


def _launch_and_submit_flow(db, citizen, sent_messages, extra_fields: dict, msg_id: str = None):
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="MENU_EVENT_REGISTRATION")
    token = sent_messages[-1]["interactive"]["action"]["parameters"]["flow_token"]
    payload = {
        "flow_token": token,
        "event_type": "Festival",
        "event_date": _future_date_iso(),
        "start_time": "10:00",
        "end_time": "14:00",
        "cleaning_required": "yes",
        "location_address": "SSVPS Ground, Deopur, Dhule",
    }
    payload.update(extra_fields)
    return WhatsAppService.handle_incoming_message(
        db=db,
        sender_phone=citizen.phone_number,
        message_type="interactive",
        interactive_subtype="nfm_reply",
        text_body=json.dumps(payload),
        message_id=msg_id or f"wamid.ml_{uuid.uuid4().hex}",
    )


def test_maps_link_valid_missing_and_empty_persistence(db, citizen, sent_messages):
    # 1. Valid HTTPS Maps link is persisted
    valid_url = "https://maps.google.com/?q=20.9042,74.7749"
    r_valid = _launch_and_submit_flow(db, citizen, sent_messages, {"maps_link": valid_url})
    assert r_valid["status"] == "event_created"
    ev_valid = db.query(EventReport).filter(EventReport.reference_id == r_valid["reference_id"]).one()
    assert ev_valid.location_address == "SSVPS Ground, Deopur, Dhule"
    assert ev_valid.maps_link == valid_url

    # 2. Missing maps_link is stored as NULL
    r_missing = _launch_and_submit_flow(db, citizen, sent_messages, {})
    assert r_missing["status"] == "event_created"
    ev_missing = db.query(EventReport).filter(EventReport.reference_id == r_missing["reference_id"]).one()
    assert ev_missing.maps_link is None

    # 3. Empty string maps_link is stored as NULL
    r_empty = _launch_and_submit_flow(db, citizen, sent_messages, {"maps_link": "   "})
    assert r_empty["status"] == "event_created"
    ev_empty = db.query(EventReport).filter(EventReport.reference_id == r_empty["reference_id"]).one()
    assert ev_empty.maps_link is None


@pytest.mark.parametrize(
    "bad_maps_link",
    [
        "javascript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "file:///etc/passwd",
        "not-a-valid-url",
        "https://",
        "https://example.com/" + ("a" * 513),
    ],
)
def test_invalid_or_overlong_maps_link_rejected(db, citizen, sent_messages, bad_maps_link):
    res = _launch_and_submit_flow(db, citizen, sent_messages, {"maps_link": bad_maps_link})
    assert res["status"] == "invalid_event_flow"
    assert db.query(EventReport).filter(EventReport.whatsapp_citizen_id == citizen.id).count() == 0


@pytest.mark.parametrize("bad_location", [None, "", "   "])
def test_missing_or_whitespace_location_address_rejected(db, citizen, sent_messages, bad_location):
    extra = {"location_address": bad_location}
    res = _launch_and_submit_flow(db, citizen, sent_messages, extra)
    assert res["status"] == "invalid_event_flow"
    assert db.query(EventReport).filter(EventReport.whatsapp_citizen_id == citizen.id).count() == 0


def test_admin_api_exposes_venue_and_maps_link_and_supports_legacy_null(db, citizen, sent_messages):
    client = TestClient(app)
    valid_url = "https://maps.google.com/?q=20.9042,74.7749"
    r_flow = _launch_and_submit_flow(db, citizen, sent_messages, {"maps_link": valid_url})
    assert r_flow["status"] == "event_created"

    # Legacy event record with NULL maps_link
    legacy_ref = f"EVT-2026-LEG{uuid.uuid4().hex[:5].upper()}"
    legacy_ev = EventReport(
        reference_id=legacy_ref,
        source_message_id=f"wamid.leg_{uuid.uuid4().hex}",
        citizen_id=citizen.user_id,
        whatsapp_citizen_id=citizen.id,
        category="Public Event",
        event_date=datetime.now(timezone.utc).date() + timedelta(days=20),
        event_time="09:00 AM",
        location_address="Municipal Ground, Dhule",
        maps_link=None,
        status="submitted",
    )
    admin_user = User(
        full_name="Maps Audit Admin",
        email=f"admin_maps_{uuid.uuid4().hex[:6]}@ecopulse.test",
        employee_id=f"EMP-{uuid.uuid4().hex[:6].upper()}",
        role="admin",
        hashed_password=hash_password("TestPass123!"),
        is_active=True,
    )
    db.add_all([legacy_ev, admin_user])
    db.commit()

    try:
        jwt = create_access_token({"sub": admin_user.email, "role": "admin"})
        api_res = client.get("/api/admin/event-reports", headers={"Authorization": f"Bearer {jwt}"})
        assert api_res.status_code == 200
        by_ref = {row["reference_id"]: row for row in api_res.json()}

        assert r_flow["reference_id"] in by_ref
        assert by_ref[r_flow["reference_id"]]["location_address"] == "SSVPS Ground, Deopur, Dhule"
        assert by_ref[r_flow["reference_id"]]["maps_link"] == valid_url

        assert legacy_ref in by_ref
        assert by_ref[legacy_ref]["location_address"] == "Municipal Ground, Dhule"
        assert by_ref[legacy_ref]["maps_link"] is None
    finally:
        db.query(User).filter(User.id == admin_user.id).delete(synchronize_session=False)
        db.commit()
