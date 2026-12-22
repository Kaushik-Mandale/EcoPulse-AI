"""Focused regression tests for WhatsApp Full Menu interactive list and General Complaint workflow."""
import json
import uuid
import pytest
from server.database.db import SessionLocal, Base, engine
from server.models.complaint import Complaint
from server.models.task import DriverTask
from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage
from server.services.whatsapp_service import WhatsAppService


@pytest.fixture
def db():
    Base.metadata.create_all(bind=engine)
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
        full_name="General Complaint Test Citizen",
        ward="Ward 12",
        is_authorized=True,
        preferred_language="en",
        eco_coins=40,
        conversation_state="IDLE",
        pending_complaint_data=None,
    )
    db.add(c)
    db.commit()
    db.refresh(c)
    yield c
    db.query(DriverTask).filter(
        DriverTask.complaint_id.in_(
            db.query(Complaint.id).filter(Complaint.whatsapp_citizen_id == c.id)
        )
    ).delete(synchronize_session=False)
    db.query(Complaint).filter(Complaint.whatsapp_citizen_id == c.id).delete(synchronize_session=False)
    db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.phone_number == c.phone_number).delete(synchronize_session=False)
    db.query(WhatsAppCitizen).filter(WhatsAppCitizen.id == c.id).delete(synchronize_session=False)
    db.commit()


# ---------------------------------------------------------------------------
# Full Menu Tests
# ---------------------------------------------------------------------------

def test_open_full_menu_sends_interactive_list_with_eight_unique_services(db, citizen, sent_messages):
    res = WhatsAppService.handle_incoming_message(
        db=db,
        sender_phone=citizen.phone_number,
        message_type="interactive",
        text_body="OPEN_FULL_MENU",
    )
    assert res["status"] == "full_menu_presented"
    assert len(sent_messages) == 1
    interactive = sent_messages[0]["interactive"]
    assert interactive is not None
    assert interactive["type"] == "list"
    sections = interactive["action"]["sections"]
    assert len(sections) == 1
    rows = sections[0]["rows"]
    assert len(rows) == 9
    row_ids = [r["id"] for r in rows]
    assert len(set(row_ids)) == 9
    assert row_ids == [
        "MENU_REPORT_WASTE",
        "MENU_GENERAL_COMPLAINT",
        "MENU_VEHICLE_TRACKING",
        "MENU_EVENT_REGISTRATION",
        "MENU_COLLECTION_SCHEDULE",
        "MENU_ECO_WALLET",
        "MENU_MY_COMPLAINTS",
        "MENU_NOTICES",
        "MENU_HELP_LANG",
    ]


def test_full_menu_general_complaint_starts_category_workflow(db, citizen, sent_messages):
    res = WhatsAppService.handle_incoming_message(
        db=db,
        sender_phone=citizen.phone_number,
        message_type="interactive",
        text_body="MENU_GENERAL_COMPLAINT",
    )
    db.refresh(citizen)
    assert res["status"] == "awaiting_general_complaint_category"
    assert citizen.conversation_state == "GENERAL_COMPLAINT_CATEGORY"
    interactive = sent_messages[-1]["interactive"]
    assert interactive["type"] == "list"
    assert len(interactive["action"]["sections"][0]["rows"]) == 5


def test_full_menu_report_waste_still_starts_original_workflow(db, citizen, sent_messages):
    res = WhatsAppService.handle_incoming_message(
        db=db,
        sender_phone=citizen.phone_number,
        message_type="interactive",
        text_body="MENU_REPORT_WASTE",
    )
    db.refresh(citizen)
    assert res["status"] == "awaiting_photo"
    assert citizen.conversation_state == "AWAITING_PHOTO"


def test_numeric_reply_2_starts_general_complaint(db, citizen, sent_messages):
    res = WhatsAppService.handle_incoming_message(
        db=db,
        sender_phone=citizen.phone_number,
        message_type="text",
        text_body="2",
    )
    db.refresh(citizen)
    assert res["status"] == "awaiting_general_complaint_category"
    assert citizen.conversation_state == "GENERAL_COMPLAINT_CATEGORY"


def test_other_full_menu_handlers_remain_operational(db, citizen, sent_messages):
    expected = {
        "MENU_VEHICLE_TRACKING": "truck_unavailable",
        "MENU_COLLECTION_SCHEDULE": "schedule_unavailable",
        "MENU_ECO_WALLET": "wallet_info",
        "MENU_MY_COMPLAINTS": "track_complaints",
        "MENU_NOTICES": "notices_unavailable",
        "MENU_HELP_LANG": "help",
    }
    for row_id, expected_status in expected.items():
        res = WhatsAppService.handle_incoming_message(
            db=db,
            sender_phone=citizen.phone_number,
            message_type="interactive",
            text_body=row_id,
        )
        assert res["status"] == expected_status, f"{row_id} returned {res['status']}"


# ---------------------------------------------------------------------------
# General Complaint Tests
# ---------------------------------------------------------------------------

def test_category_list_rows_do_not_repeat_identical_title_and_description(db, citizen, sent_messages):
    for lang in ("en", "mr"):
        citizen.preferred_language = lang
        db.commit()
        payload = WhatsAppService.build_general_complaint_categories_interactive(lang=lang)
        rows = payload["action"]["sections"][0]["rows"]
        assert len(rows) == 5
        for row in rows:
            desc = row.get("description")
            if desc is not None:
                assert desc.strip().lower() != row["title"].strip().lower()
            if lang == "en":
                assert "description" not in row


@pytest.mark.parametrize(
    ("choice", "expected_id", "expected_label"),
    [
        ("GC_CAT_GARBAGE_NOT_COLLECTED", "GARBAGE_NOT_COLLECTED", "Garbage not collected"),
        ("GC_CAT_STREET_LIGHT", "STREET_LIGHT", "Street light issue"),
        ("GC_CAT_POTHOLE", "POTHOLE", "Pothole / damaged road"),
        ("GC_CAT_DRAINAGE_SANITATION", "DRAINAGE_SANITATION", "Drainage / sanitation issue"),
        ("GC_CAT_OTHER", "OTHER", "Other issue"),
        ("1", "GARBAGE_NOT_COLLECTED", "Garbage not collected"),
        ("2", "STREET_LIGHT", "Street light issue"),
        ("3", "POTHOLE", "Pothole / damaged road"),
        ("4", "DRAINAGE_SANITATION", "Drainage / sanitation issue"),
        ("5", "OTHER", "Other issue"),
    ],
)
def test_all_five_categories_work_by_id_and_number(db, citizen, sent_messages, choice, expected_id, expected_label):
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="2")
    sent_messages.clear()
    res = WhatsAppService.handle_incoming_message(
        db=db,
        sender_phone=citizen.phone_number,
        message_type="interactive" if choice.startswith("GC_CAT_") else "text",
        text_body=choice,
    )
    db.refresh(citizen)
    assert len(sent_messages) == 1
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0
    assert res["category_id"] == expected_id
    assert res["category"] == expected_label
    pending = json.loads(citizen.pending_complaint_data)
    assert pending["category_id"] == expected_id
    assert pending["category_label"] == expected_label

    if expected_id == "OTHER":
        assert res["status"] == "awaiting_general_complaint_description"
        assert citizen.conversation_state == "GENERAL_COMPLAINT_DESCRIPTION"
        assert "own words" in res["reply"].lower()
    else:
        assert res["status"] == "awaiting_general_complaint_location"
        assert citizen.conversation_state == "GENERAL_COMPLAINT_LOCATION"
        assert pending["description"]


def test_empty_and_overlong_description_rejected_and_image_does_not_start_waste(db, citizen, sent_messages):
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="2")
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="5")

    # Empty description
    res_empty = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="   ")
    db.refresh(citizen)
    assert res_empty["status"] == "invalid_general_complaint_description"
    assert citizen.conversation_state == "GENERAL_COMPLAINT_DESCRIPTION"

    # Too long description
    res_long = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="x" * 501)
    db.refresh(citizen)
    assert res_long["status"] == "invalid_general_complaint_description"
    assert citizen.conversation_state == "GENERAL_COMPLAINT_DESCRIPTION"

    # Image must NOT switch to Report Waste
    res_img = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "image", media_url="r2:complaints/should_not_hijack.jpg"
    )
    db.refresh(citizen)
    assert res_img["status"] == "awaiting_general_complaint_description"
    assert citizen.conversation_state == "GENERAL_COMPLAINT_DESCRIPTION"

    # Valid description starting with "Hi" must NOT trigger main menu
    res_valid = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "text", text_body="Hi, large pothole near Main Road bus stop."
    )
    db.refresh(citizen)
    assert res_valid["status"] == "awaiting_general_complaint_location"
    assert citizen.conversation_state == "GENERAL_COMPLAINT_LOCATION"
    pending = json.loads(citizen.pending_complaint_data)
    assert pending["description"] == "Hi, large pothole near Main Road bus stop."


def test_general_complaint_full_flow_with_whatsapp_location_no_photo_no_driver_task(db, citizen, sent_messages):
    # 1. Start
    r1 = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="GENERAL_COMPLAINT")
    assert r1["status"] == "awaiting_general_complaint_category"

    # 2. Category 2 skips description and requests location immediately
    sent_messages.clear()
    r2 = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="GC_CAT_STREET_LIGHT")
    assert r2["status"] == "awaiting_general_complaint_location"
    assert len(sent_messages) == 1
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0

    # 3. WhatsApp Location
    r4 = WhatsAppService.handle_incoming_message(
        db,
        citizen.phone_number,
        "location",
        latitude=20.9042,
        longitude=74.7749,
        location_name="Agra Road",
        location_address="Dhule",
    )
    assert r4["status"] == "awaiting_general_complaint_confirmation"
    assert "Street light issue" in r4["reply"]
    assert "Street light issue reported at the location." in r4["reply"]
    assert "Agra Road" in r4["reply"]
    # No complaint created before explicit confirmation
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0

    # 4. Confirm with idempotent message_id
    msg_id = f"wamid.gc_confirm_{uuid.uuid4().hex}"
    db.add(WhatsAppProcessedMessage(message_id=msg_id, phone_number=citizen.phone_number, message_type="interactive", status="PROCESSING"))
    db.commit()

    r5 = WhatsAppService.handle_incoming_message(
        db,
        citizen.phone_number,
        "interactive",
        text_body="GC_CONFIRM",
        message_id=msg_id,
    )
    db.refresh(citizen)
    assert r5["status"] == "general_complaint_created"
    assert r5["ticket"] in r5["reply"]
    assert "General Complaint Registered Successfully" in r5["reply"]
    assert citizen.conversation_state == "IDLE"
    assert citizen.pending_complaint_data is None
    assert citizen.eco_coins == 40  # No waste EcoCoins awarded

    complaints = db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).all()
    assert len(complaints) == 1
    comp = complaints[0]
    assert comp.tracking_number == r5["ticket"]
    assert comp.waste_type == "General: Street light issue"
    assert "[STREET_LIGHT]" in comp.description
    assert "Street light issue reported at the location." in comp.description
    assert comp.image_url is None
    assert comp.assigned_driver_id is None
    assert comp.assigned_driver_name is None
    assert abs(comp.latitude - 20.9042) < 1e-4
    assert abs(comp.longitude - 74.7749) < 1e-4
    assert db.query(DriverTask).filter(DriverTask.complaint_id == comp.id).count() == 0

    # 6. Repeated confirmation with same message_id must not duplicate
    citizen.conversation_state = "GENERAL_COMPLAINT_CONFIRMATION"
    db.commit()
    r6 = WhatsAppService.handle_incoming_message(
        db,
        citizen.phone_number,
        "interactive",
        text_body="GC_CONFIRM",
        message_id=msg_id,
    )
    assert r6["status"] == "general_complaint_created"
    assert r6["ticket"] == comp.tracking_number
    assert r6.get("recovered") is True
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 1


def test_general_complaint_manual_address_and_cancellation(db, citizen, sent_messages):
    # Start -> category 4 (skips description) -> manual address -> cancel
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="2")
    cat_res = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="4")
    assert cat_res["status"] == "awaiting_general_complaint_location"
    loc_res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "text", text_body="Address: Deopur Main Road, Dhule"
    )
    assert loc_res["status"] == "awaiting_general_complaint_confirmation"
    assert "Deopur Main Road, Dhule" in loc_res["reply"]

    cancel_res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "interactive", text_body="GC_CANCEL"
    )
    db.refresh(citizen)
    assert cancel_res["status"] == "general_complaint_cancelled"
    assert citizen.conversation_state == "IDLE"
    assert citizen.pending_complaint_data is None
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0


def test_idle_location_guard_and_report_waste_flow_remain_intact(db, citizen, sent_messages):
    # Unsolicited IDLE location must not prompt for photo
    idle_loc = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "location", latitude=20.9042, longitude=74.7749
    )
    db.refresh(citizen)
    assert idle_loc["status"] == "unexpected_location"
    assert "photo" not in idle_loc["reply"].lower()
    assert "फोटो" not in idle_loc["reply"]
    assert citizen.conversation_state == "IDLE"
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 0

    # Explicit Report Waste -> photo -> location still creates a waste complaint
    r_menu = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="MENU_REPORT_WASTE")
    assert r_menu["status"] == "awaiting_photo"
    r_photo = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "image", media_url="r2:complaints/regression_gc.jpg")
    assert r_photo["status"] == "awaiting_location"
    r_loc = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "location", latitude=20.9042, longitude=74.7749)
    assert r_loc["status"] == "complaint_created"
    assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 1


# ---------------------------------------------------------------------------
# Admin Complaints API Description Visibility Tests
# ---------------------------------------------------------------------------

def test_admin_complaints_api_exposes_general_complaint_description_and_preserves_auth(db, citizen, sent_messages):
    from fastapi.testclient import TestClient
    from server.main import app
    from server.models.user import User
    from server.utils.security import create_access_token, hash_password

    client = TestClient(app)

    # 1. Create a General Complaint via WhatsApp workflow (Other issue captures custom description)
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="2")
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="5")
    desc_text = "Deep pothole outside City Hospital gate causing traffic issues."
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body=desc_text)
    WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="Address: Sakri Road, Dhule")
    conf = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "interactive", text_body="GC_CONFIRM")
    assert conf["status"] == "general_complaint_created"
    gc_ticket = conf["ticket"]

    # 2. Create a waste complaint with an R2 image reference and a legacy complaint with NULL description
    waste_ticket = f"DHL-2026-W12-TSTW{uuid.uuid4().hex[:5].upper()}"
    null_ticket = f"DHL-2026-W12-TSTN{uuid.uuid4().hex[:5].upper()}"
    waste_comp = Complaint(
        tracking_number=waste_ticket,
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Station Road, Dhule",
        waste_type="Mixed Municipal Waste",
        description="Overflowing community bin near bus stop.",
        image_url="r2:complaints/admin_vis_waste.jpg",
        status="Pending",
    )
    null_comp = Complaint(
        tracking_number=null_ticket,
        whatsapp_citizen_id=citizen.id,
        ward="Ward 12",
        location_address="Old Agra Road, Dhule",
        waste_type="Garbage Overflow",
        description=None,
        image_url=None,
        status="Pending",
    )
    db.add_all([waste_comp, null_comp])
    db.commit()

    # Create explicit admin user for JWT
    admin_email = f"admin_gc_{uuid.uuid4().hex[:6]}@ecopulse.test"
    admin_user = User(
        full_name="Test Admin GC",
        email=admin_email,
        employee_id=f"EMP-{uuid.uuid4().hex[:6].upper()}",
        role="admin",
        hashed_password=hash_password("TestPass123!"),
        is_active=True,
    )
    db.add(admin_user)
    db.commit()
    db.refresh(admin_user)

    try:
        # 3. Unauthenticated request must remain rejected (401)
        unauth_res = client.get("/api/admin/complaints")
        assert unauth_res.status_code == 401

        # 4. Authenticated admin request returns all three complaints with expected fields
        token = create_access_token({"sub": admin_user.email, "role": "admin"})
        admin_res = client.get("/api/admin/complaints", headers={"Authorization": f"Bearer {token}"})
        assert admin_res.status_code == 200
        by_id = {item["id"]: item for item in admin_res.json()}

        # General Complaint
        assert gc_ticket in by_id
        gc_item = by_id[gc_ticket]
        assert gc_item["type"] == "General: Other issue"
        assert gc_item["description"] == f"[OTHER] {desc_text}"
        assert gc_item["location"] == "Sakri Road, Dhule"
        assert gc_item["image_url"] is None

        # Waste Complaint — preserves existing fields and does NOT expose raw r2: reference
        assert waste_ticket in by_id
        w_item = by_id[waste_ticket]
        assert w_item["type"] == "Mixed Municipal Waste"
        assert w_item["description"] == "Overflowing community bin near bus stop."
        assert w_item["image_url"] == f"/api/complaints/{waste_ticket}/image"
        assert "r2:" not in (w_item["image_url"] or "")

        # Legacy Complaint with NULL description serializes cleanly
        assert null_ticket in by_id
        n_item = by_id[null_ticket]
        assert n_item["description"] is None
        assert n_item["type"] == "Garbage Overflow"
    finally:
        db.query(User).filter(User.id == admin_user.id).delete(synchronize_session=False)
        db.commit()


# ---------------------------------------------------------------------------
# Open Full Menu Webhook button_reply Regression Tests
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "button_reply",
    [
        {"id": "OPEN_FULL_MENU", "title": "📋 Open Full Menu"},
        {"id": "open_full_menu", "title": "📋 Open Full Menu"},
        {"title": "📋 Open Full Menu"},
        {"title": "📋 पूर्ण मेनू"},
    ],
)
def test_webhook_button_reply_open_full_menu_sends_single_list(db, citizen, sent_messages, button_reply):
    """Meta button_reply for Open Full Menu sends exactly one 8-row interactive list."""
    import hashlib
    import hmac
    from fastapi.testclient import TestClient
    from server.main import app
    from server.utils.config import config

    client = TestClient(app)
    orig_secret = config.META_APP_SECRET
    test_secret = "test_open_full_menu_webhook_secret"
    config.META_APP_SECRET = test_secret
    msg_id = f"wamid.ofm_{uuid.uuid4().hex}"

    payload = {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "100000001",
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {"display_phone_number": "15550000001", "phone_number_id": "100000001"},
                    "messages": [{
                        "from": citizen.phone_number,
                        "id": msg_id,
                        "timestamp": "1710000100",
                        "type": "interactive",
                        "interactive": {
                            "type": "button_reply",
                            "button_reply": button_reply,
                        },
                    }],
                },
                "field": "messages",
            }],
        }],
    }
    raw_body = json.dumps(payload).encode("utf-8")
    sig = "sha256=" + hmac.new(test_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    try:
        res = client.post(
            "/api/whatsapp/webhook",
            content=raw_body,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig},
        )
        assert res.status_code == 200
        assert len(sent_messages) == 1
        interactive = sent_messages[0]["interactive"]
        assert interactive is not None
        assert interactive["type"] == "list"
        assert "buttons" not in interactive["action"]
        rows = interactive["action"]["sections"][0]["rows"]
        assert [r["id"] for r in rows] == [
            "MENU_REPORT_WASTE",
            "MENU_GENERAL_COMPLAINT",
            "MENU_VEHICLE_TRACKING",
            "MENU_EVENT_REGISTRATION",
            "MENU_COLLECTION_SCHEDULE",
            "MENU_ECO_WALLET",
            "MENU_MY_COMPLAINTS",
            "MENU_NOTICES",
            "MENU_HELP_LANG",
        ]
    finally:
        config.META_APP_SECRET = orig_secret


def test_open_full_menu_distinct_from_main_menu_and_preserves_active_flow(db, citizen, sent_messages):
    """MENU_MAIN stays distinct from OPEN_FULL_MENU, and OPEN_FULL_MENU does not wipe active flows."""
    # 1. MENU_MAIN still returns the 3-button welcome message
    main_res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "interactive", text_body="MENU_MAIN"
    )
    assert main_res["status"] == "menu_presented"
    assert sent_messages[-1]["interactive"]["type"] == "button"

    # 2. Active General Complaint flow is preserved when opening the full menu
    sent_messages.clear()
    citizen.conversation_state = "GENERAL_COMPLAINT_DESCRIPTION"
    citizen.pending_complaint_data = json.dumps({"flow": "general_complaint", "category_id": "POTHOLE"})
    db.commit()

    full_res = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "interactive", text_body="OPEN_FULL_MENU"
    )
    db.refresh(citizen)
    assert full_res["status"] == "full_menu_presented"
    assert len(sent_messages) == 1
    assert sent_messages[0]["interactive"]["type"] == "list"
    assert citizen.conversation_state == "GENERAL_COMPLAINT_DESCRIPTION"
    assert json.loads(citizen.pending_complaint_data)["category_id"] == "POTHOLE"

    # 3. Active Report Waste flow is preserved when opening the full menu
    sent_messages.clear()
    citizen.conversation_state = "AWAITING_LOCATION"
    citizen.pending_complaint_data = json.dumps({"flow": "waste", "image_url": "r2:complaints/keep.jpg"})
    db.commit()

    full_res2 = WhatsAppService.handle_incoming_message(
        db, citizen.phone_number, "interactive", text_body="OPEN_FULL_MENU"
    )
    db.refresh(citizen)
    assert full_res2["status"] == "full_menu_presented"
    assert len(sent_messages) == 1
    assert sent_messages[0]["interactive"]["type"] == "list"
    assert citizen.conversation_state == "AWAITING_LOCATION"
    assert json.loads(citizen.pending_complaint_data)["image_url"] == "r2:complaints/keep.jpg"


def test_serialized_meta_outbound_payload_greeting_then_open_full_menu(db, citizen, monkeypatch):
    """Verify the actual serialized JSON payloads POSTed to Meta Cloud API for greeting and OPEN_FULL_MENU."""
    import hashlib
    import hmac
    import httpx
    from fastapi.testclient import TestClient
    from server.main import app
    from server.utils.config import config

    client = TestClient(app)
    orig_secret = config.META_APP_SECRET
    test_secret = "test_serialized_payload_secret"
    config.META_APP_SECRET = test_secret
    monkeypatch.setattr(config, "WHATSAPP_TOKEN", "mock-test-token")
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "100000001")

    outbound_payloads = []
    real_post = httpx.Client.post

    def _capture_post(self, url, *args, **kwargs):
        if "graph.facebook.com" in str(url):
            outbound_payloads.append(kwargs.get("json"))
            return httpx.Response(
                200,
                request=httpx.Request("POST", url),
                json={"messages": [{"id": f"wamid.out_{len(outbound_payloads)}"}]},
            )
        return real_post(self, url, *args, **kwargs)

    monkeypatch.setattr(httpx.Client, "post", _capture_post)

    def _post_webhook(msg_obj):
        payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "100000001",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550000001", "phone_number_id": "100000001"},
                        "messages": [msg_obj],
                    },
                    "field": "messages",
                }],
            }],
        }
        raw_body = json.dumps(payload).encode("utf-8")
        sig = "sha256=" + hmac.new(test_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
        return client.post(
            "/api/whatsapp/webhook",
            content=raw_body,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig},
        )

    try:
        # Step 1: Greeting -> exactly 3 quick-reply buttons, 3rd ID == OPEN_FULL_MENU
        r_greet = _post_webhook({
            "from": citizen.phone_number,
            "id": f"wamid.greet_{uuid.uuid4().hex}",
            "timestamp": "1710000200",
            "type": "text",
            "text": {"body": "Hi"},
        })
        assert r_greet.status_code == 200
        assert len(outbound_payloads) == 1
        greet_out = outbound_payloads[0]
        assert greet_out["type"] == "interactive"
        assert greet_out["interactive"]["type"] == "button"
        buttons = greet_out["interactive"]["action"]["buttons"]
        assert len(buttons) == 3
        assert [b["reply"]["id"] for b in buttons] == [
            "REPORT_WASTE",
            "GENERAL_COMPLAINT",
            "OPEN_FULL_MENU",
        ]
        third_btn_id = buttons[2]["reply"]["id"]
        assert third_btn_id == "OPEN_FULL_MENU"

        # Step 2: Meta button_reply with exact 3rd button ID -> exactly 1 native interactive list
        outbound_payloads.clear()
        r_full = _post_webhook({
            "from": citizen.phone_number,
            "id": f"wamid.ofm_ser_{uuid.uuid4().hex}",
            "timestamp": "1710000205",
            "type": "interactive",
            "interactive": {
                "type": "button_reply",
                "button_reply": {"id": third_btn_id, "title": buttons[2]["reply"]["title"]},
            },
        })
        assert r_full.status_code == 200
        assert len(outbound_payloads) == 1
        list_out = outbound_payloads[0]
        assert list_out["type"] == "interactive"
        assert list_out["interactive"]["type"] == "list"
        assert list_out["interactive"]["action"]["button"] == "Select Service"
        assert "buttons" not in list_out["interactive"]["action"]
        assert "Quick actions" not in list_out["interactive"]["body"]["text"]
        assert "1. 🗑️ Report Waste" not in list_out["interactive"]["body"]["text"]
        rows = list_out["interactive"]["action"]["sections"][0]["rows"]
        assert [r["id"] for r in rows] == [
            "MENU_REPORT_WASTE",
            "MENU_GENERAL_COMPLAINT",
            "MENU_VEHICLE_TRACKING",
            "MENU_EVENT_REGISTRATION",
            "MENU_COLLECTION_SCHEDULE",
            "MENU_ECO_WALLET",
            "MENU_MY_COMPLAINTS",
            "MENU_NOTICES",
            "MENU_HELP_LANG",
        ]
    finally:
        config.META_APP_SECRET = orig_secret
