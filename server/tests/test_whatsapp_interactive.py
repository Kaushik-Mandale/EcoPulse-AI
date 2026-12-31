import json
import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
import pytest
from server.database.db import SessionLocal
from server.models.whatsapp_session import WhatsAppCitizen
from server.models.user import User
from server.services.whatsapp_service import WhatsAppService


@pytest.fixture
def db():
    from server.database.db import Base, engine
    Base.metadata.create_all(bind=engine)
    session = SessionLocal()
    try:
        yield session
    finally:
        session.close()


@pytest.fixture
def future_event_date():
    return (datetime.now(timezone.utc).date() + timedelta(days=30)).strftime("%d/%m/%Y")


@pytest.fixture
def auth_citizen(db):
    """Create a linked/authorized citizen for WhatsApp testing with cleanup."""
    suffix = uuid.uuid4().hex[:8]
    test_phone = f"9198{uuid.uuid4().int % 100000000:08d}"
    user = User(
        full_name="Priya Patil",
        email=f"priya_{suffix}@cityswap.io",
        phone=test_phone,
        role="citizen",
        ward="Ward 12",
        is_active=True
    )
    driver = User(
        full_name="Priya Driver",
        email=f"driver_{suffix}@cityswap.io",
        phone=f"9197{uuid.uuid4().int % 100000000:08d}",
        role="driver",
        ward="Ward 12",
        is_active=True,
        is_verified=True,
        is_locked=False,
        account_status="active"
    )
    db.add_all([user, driver])
    db.commit()
    db.refresh(user)
    db.refresh(driver)

    citizen = WhatsAppCitizen(
        phone_number=test_phone,
        full_name="Priya Patil",
        ward="Ward 12",
        is_authorized=True,
        user_id=user.id,
        preferred_language="en",
        eco_coins=150,
        conversation_state="IDLE"
    )
    db.add(citizen)
    db.commit()
    db.refresh(citizen)

    yield citizen

    # Cleanup
    try:
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.id == citizen.id).delete()
        db.query(User).filter(User.id.in_([user.id, driver.id])).delete()
        db.commit()
    except Exception:
        db.rollback()


@pytest.fixture
def sent_messages(monkeypatch):
    messages = []

    def capture(to_phone, message_text, buttons=None, interactive=None):
        messages.append({
            "to_phone": to_phone,
            "message_text": message_text,
            "buttons": buttons,
            "interactive": interactive,
        })
        return {"status": "simulated"}

    monkeypatch.setattr(WhatsAppService, "send_meta_whatsapp", staticmethod(capture))
    return messages


def test_build_main_menu_interactive_spec_compliance():
    """Verify that interactive list message complies strictly with Meta Cloud API specifications."""
    for lang in ["en", "mr"]:
        payload = WhatsAppService.build_main_menu_interactive(lang=lang, greeting_text="Hello Citizen")
        assert payload["type"] == "list"
        assert len(payload["header"]["text"]) <= 60
        assert len(payload["body"]["text"]) <= 1024
        assert len(payload["footer"]["text"]) <= 60

        action = payload["action"]
        assert len(action["button"]) <= 20

        sections = action["sections"]
        assert len(sections) == 1
        assert len(sections[0]["title"]) <= 24

        rows = sections[0]["rows"]
        assert len(rows) == 8  # exactly 8 options (Leaderboard removed)

        expected_ids = {
            "MENU_REPORT_WASTE",
            "MENU_GENERAL_COMPLAINT",
            "MENU_VEHICLE_TRACKING",
            "MENU_COLLECTION_SCHEDULE",
            "MENU_ECO_WALLET",
            "MENU_MY_COMPLAINTS",
            "MENU_NOTICES",
            "MENU_HELP_LANG"
        }
        row_ids = {r["id"] for r in rows}
        assert row_ids == expected_ids

        for r in rows:
            assert len(r["id"]) <= 200
            assert len(r["title"]) <= 24
            assert len(r["description"]) <= 72


def test_build_quick_buttons_interactive():
    """Verify button payload follows Meta constraints (max 3 buttons, title <= 20 chars)."""
    buttons = [
        ("BTN_1", "Option One"),
        ("BTN_2", "Option Two"),
        ("BTN_3", "Option Three"),
        ("BTN_4", "Should be ignored")
    ]
    interactive = WhatsAppService.build_quick_buttons_interactive(
        body_text="Choose one",
        buttons=buttons,
        header_text="Header",
        footer_text="Footer"
    )
    assert interactive["type"] == "button"
    assert interactive["body"]["text"] == "Choose one"
    assert len(interactive["action"]["buttons"]) == 3
    for btn in interactive["action"]["buttons"]:
        assert btn["type"] == "reply"
        assert len(btn["reply"]["title"]) <= 20
        assert len(btn["reply"]["id"]) <= 256


def test_interactive_list_selections(db, auth_citizen):
    """Test dispatching each of the 8 interactive list options and verifying Leaderboard removal."""
    # 1. Report waste
    res1 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_REPORT_WASTE"
    )
    assert res1["status"] == "awaiting_photo"
    auth_citizen.conversation_state = "IDLE"
    db.commit()

    # 2. General complaint
    res2 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_GENERAL_COMPLAINT"
    )
    assert res2["status"] == "awaiting_general_complaint"
    auth_citizen.conversation_state = "IDLE"
    db.commit()

    # 3. Vehicle tracking
    res3 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_VEHICLE_TRACKING"
    )
    assert res3["status"] == "truck_unavailable"

    # 4. Collection schedule -> launches published Event Registration Flow
    res4 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_COLLECTION_SCHEDULE"
    )
    assert res4["status"] == "event_flow_sent"
    assert res4["flow_id"] == "1766727588136722"

    # 5. Eco Wallet
    res5 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_ECO_WALLET"
    )
    assert res5["status"] == "wallet_info"

    # 6. My Complaints
    res6 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_MY_COMPLAINTS"
    )
    assert res6["status"] == "track_complaints"

    # 7. Notices (renumbered option 7)
    res7 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_NOTICES"
    )
    assert res7["status"] == "notices_unavailable"

    # 8. Help & Language (renumbered option 8)
    res8 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_HELP_LANG"
    )
    assert res8["status"] == "help"

    # Removed Leaderboard Option completely: MENU_LEADERBOARD is now unrecognized and presents menu
    res_lb = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_LEADERBOARD"
    )
    assert res_lb["status"] == "menu_presented"


def test_interactive_language_buttons(db, auth_citizen):
    """Test switching languages via interactive buttons."""
    # Switch to Marathi
    res_mr = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="LANG_MR"
    )
    assert res_mr["status"] == "help"
    db.refresh(auth_citizen)
    assert auth_citizen.preferred_language == "mr"

    # Switch to English
    res_en = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="LANG_EN"
    )
    assert res_en["status"] == "help"
    db.refresh(auth_citizen)
    assert auth_citizen.preferred_language == "en"


def test_interactive_back_to_menu(db, auth_citizen):
    """Test Main Menu button returns to main menu."""
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_MAIN"
    )
    assert res["status"] == "menu_presented"


@pytest.mark.parametrize("greeting", ["HI", "HELLO", "MENU", "yoo", "yo", "hey"])
def test_greeting_sends_chat_menu_and_quick_actions(db, auth_citizen, sent_messages, greeting):
    """Greetings send the approved bilingual municipal template with all eight services and 3 primary quick-action buttons."""
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body=greeting
    )

    assert res["status"] == "menu_presented"
    # Exactly 1 message (approved municipal template + 3 primary buttons combined)
    assert len(sent_messages) == 1
    msg = sent_messages[0]
    assert "EcoPulse AI" in msg["message_text"]
    assert "Unrecognized option" not in msg["message_text"]
    assert "1. 🗑️ Report Waste" in msg["message_text"]
    assert "8. ❓ Help & Language" in msg["message_text"]

    interactive = msg["interactive"]
    assert interactive["type"] == "button"
    assert len(interactive["action"]["buttons"]) == 3
    # Primary button IDs from build_primary_buttons_interactive
    button_ids = [button["reply"]["id"] for button in interactive["action"]["buttons"]]
    assert "REPORT_WASTE" in button_ids
    assert "GENERAL_COMPLAINT" in button_ids
    assert "OPEN_FULL_MENU" in button_ids


def test_full_menu_button_sends_immediate_full_menu_with_quick_actions(db, auth_citizen, sent_messages):
    """
    Clicking MENU_FULL_MENU opens the interactive 8-service list menu
    (distinct from the 3-button welcome/main-menu reply buttons).
    """
    result = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_FULL_MENU"
    )

    assert result["status"] == "full_menu_presented"
    assert len(sent_messages) == 1
    msg = sent_messages[0]
    interactive = msg["interactive"]
    assert interactive["type"] == "list"
    rows = interactive["action"]["sections"][0]["rows"]
    assert len(rows) == 8

    row_ids = [r["id"] for r in rows]
    assert row_ids == [
        "MENU_REPORT_WASTE",
        "MENU_GENERAL_COMPLAINT",
        "MENU_VEHICLE_TRACKING",
        "MENU_COLLECTION_SCHEDULE",
        "MENU_ECO_WALLET",
        "MENU_MY_COMPLAINTS",
        "MENU_NOTICES",
        "MENU_HELP_LANG",
    ]
    assert "OPEN_FULL_MENU" not in row_ids
    for r in rows:
        assert len(r["title"]) <= 24
        assert len(r["description"]) <= 72

    body_text = interactive["body"]["text"]
    assert "EcoPulse AI — Municipal Services" in body_text
    assert "1. 🗑️ Report Waste" in body_text
    assert "2. ⚠️ General Complaint" in body_text
    assert "3. 🚛 Garbage Vehicle Tracking" in body_text
    assert "4. 🗓️ Event Planning" in body_text
    assert "5. 🪙 EcoWallet & Rewards" in body_text
    assert "6. 📋 My Complaints" in body_text
    assert "7. 🏆 Municipal Notices" in body_text
    assert "8. ❓ Help & Language" in body_text


def test_invalid_selection_handled(db, auth_citizen):
    """Test that invalid selections provide helpful feedback and present the menu."""
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="UNKNOWN_OPTION_XYZ"
    )
    assert res["status"] == "menu_presented"
    assert "Unrecognized option" in res["reply"] or "पर्याय उपलब्ध नाही" in res["reply"]


def test_numeric_compatibility_preserved(db, auth_citizen, sent_messages):
    """All numeric choices (1-8) continue dispatching to their handlers, option 7 is notices, 8 is help."""
    expected_statuses = [
        "awaiting_photo",
        "awaiting_general_complaint",
        "truck_unavailable",
        "event_flow_sent",
        "wallet_info",
        "track_complaints",
        "notices_unavailable",
        "help",
    ]

    for number, expected_status in enumerate(expected_statuses, start=1):
        result = WhatsAppService.handle_incoming_message(
            db, auth_citizen.phone_number, "text", text_body=str(number)
        )
        assert result["status"] == expected_status
        auth_citizen.conversation_state = "IDLE"
        db.commit()

    # Legacy option 9 maps to help
    res9 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="9"
    )
    assert res9["status"] == "help"


@pytest.mark.parametrize(
    ("keyword", "expected_status"),
    [
        ("report", "awaiting_photo"),
        ("तक्रार नोंद", "awaiting_photo"),
        ("general", "awaiting_general_complaint"),
        ("सामान्य", "awaiting_general_complaint"),
        ("vehicle", "truck_unavailable"),
        ("घंटागाडी", "truck_unavailable"),
        ("schedule", "event_flow_sent"),
        ("वेळापत्रक", "event_flow_sent"),
        ("wallet", "wallet_info"),
        ("वॉलेट", "wallet_info"),
        ("my complaints", "track_complaints"),
        ("माझ्या तक्रारी", "track_complaints"),
        ("notices", "notices_unavailable"),
        ("सूचना", "notices_unavailable"),
        ("help", "help"),
        ("मदत", "help"),
    ],
)
def test_english_and_marathi_keywords_route_existing_handlers(
    db, auth_citizen, sent_messages, keyword, expected_status
):
    result = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body=keyword
    )

    assert result["status"] == expected_status


def test_webhook_interactive_list_and_button_parsing(auth_citizen, monkeypatch):
    """Test full webhook route parsing for interactive list and button replies with valid HMAC signature."""
    import hmac
    import hashlib
    from fastapi.testclient import TestClient
    from server.main import app
    from server.utils.config import config

    test_secret = "test_meta_app_secret_321"
    monkeypatch.setattr(config, "META_APP_SECRET", test_secret)

    client = TestClient(app)

    # 1. Interactive list reply payload
    msg_id = f"wamid.interactive_list_{uuid.uuid4().hex[:6]}"
    list_payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "id": msg_id,
                                    "from": auth_citizen.phone_number,
                                    "type": "interactive",
                                    "interactive": {
                                        "type": "list_reply",
                                        "list_reply": {
                                            "id": "MENU_REPORT_WASTE",
                                            "title": "Report Waste"
                                        }
                                    }
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }
    raw_body = json.dumps(list_payload).encode("utf-8")
    sig = hmac.new(test_secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()

    res = client.post(
        "/api/whatsapp/webhook",
        content=raw_body,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": f"sha256={sig}"}
    )
    assert res.status_code == 200

    # 2. Interactive button reply payload
    btn_msg_id = f"wamid.interactive_btn_{uuid.uuid4().hex[:6]}"
    btn_payload = {
        "entry": [
            {
                "changes": [
                    {
                        "value": {
                            "messages": [
                                {
                                    "id": btn_msg_id,
                                    "from": auth_citizen.phone_number,
                                    "type": "interactive",
                                    "interactive": {
                                        "type": "button_reply",
                                        "button_reply": {
                                            "id": "MENU_MAIN",
                                            "title": "Main Menu"
                                        }
                                    }
                                }
                            ]
                        }
                    }
                ]
            }
        ]
    }
    raw_btn = json.dumps(btn_payload).encode("utf-8")
    btn_sig = hmac.new(test_secret.encode("utf-8"), raw_btn, hashlib.sha256).hexdigest()

    res_btn = client.post(
        "/api/whatsapp/webhook",
        content=raw_btn,
        headers={"Content-Type": "application/json", "X-Hub-Signature-256": f"sha256={btn_sig}"}
    )
    assert res_btn.status_code == 200


def test_verify_and_link_commands_not_intercepted(db, auth_citizen):
    """Ensure VERIFY <code> and LINK <code> are never intercepted or broken by interactive routing."""
    # VERIFY with unverified or non-existent code returns verification failure, not menu
    verify_res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="VERIFY 999999"
    )
    assert verify_res["status"] in ("no_challenge", "invalid_or_expired", "invalid_format", "not_found")
    assert verify_res.get("verified") is False

    # LINK with invalid code returns link_failed, not menu
    link_res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="LINK NONEXISTENT999"
    )
    assert link_res["status"] == "link_failed"


def test_complaint_creation_regression(db, auth_citizen):
    """Ensure photo + location reporting flow remains intact and assigns task."""
    # Step 1: Send Photo
    photo_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "image",
        media_url="r2:complaints/test_image.jpg"
    )
    assert photo_res["status"] == "awaiting_location"

    # Step 2: Send Geotagged Location Pin
    loc_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=20.9042,
        longitude=74.7749
    )
    assert loc_res["status"] == "complaint_created"
    assert loc_res["ticket"].startswith(f"DHL-{datetime.now(timezone.utc).year}-")
    assert "Ticket ID" in loc_res["reply"] or "तक्रार क्र" in loc_res["reply"]


def test_location_request_payload_format():
    """Verify native location request message structure adheres to Meta specifications."""
    prompt = "📍 कृपया कचरा असलेल्या ठिकाणाचे लोकेशन शेअर करा / Please share the waste location."
    payload = WhatsAppService.build_location_request_interactive(prompt)
    assert payload["type"] == "location_request_message"
    assert payload["body"]["text"] == prompt
    assert len(payload["body"]["text"]) <= 1024
    assert payload["action"] == {"name": "send_location"}


def test_photo_submission_triggers_photo_ack_and_location_request(db, auth_citizen, sent_messages):
    """Submitting a photo sends photo acknowledgment and native location request interactive message."""
    res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "image",
        media_url="r2:complaints/sample_waste_photo.jpg"
    )

    assert res["status"] == "awaiting_location"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_LOCATION"

    # Verifies both outbound messages: ack text message and native location request
    assert len(sent_messages) == 2
    ack_msg = sent_messages[0]
    assert "Photo received" in ack_msg["message_text"] or "फोटो प्राप्त झाला" in ack_msg["message_text"]

    loc_msg = sent_messages[1]
    assert loc_msg["interactive"] is not None
    assert loc_msg["interactive"]["type"] == "location_request_message"
    assert loc_msg["interactive"]["action"]["name"] == "send_location"


def test_manual_address_fallback_for_waste_complaint(db, auth_citizen):
    """Test manual text address fallback for citizens whose devices do not share location pins."""
    # Step 1: Send Photo
    WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "image",
        media_url="r2:complaints/manual_waste.jpg"
    )

    # Step 2: Send Address in English format
    addr_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "text",
        text_body="ADDRESS: 14 Agra Road, Near Municipal Corporation, Dhule"
    )

    assert addr_res["status"] == "complaint_created"
    assert addr_res["ticket"].startswith(f"DHL-{datetime.now(timezone.utc).year}-")
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "IDLE"

    # Verify complaint record in database has the provided address and NULL coordinates
    from server.models.complaint import Complaint
    c = db.query(Complaint).filter(Complaint.tracking_number == addr_res["ticket"]).first()
    assert c is not None
    assert c.location_address == "14 Agra Road, Near Municipal Corporation, Dhule"
    assert c.latitude is None
    assert c.longitude is None

    # Step 3: Test Marathi prefix fallback
    WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "image",
        media_url="r2:complaints/manual_waste2.jpg"
    )
    addr_mr_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "text",
        text_body="पत्ता: देवपूर, धुळे 424002"
    )
    assert addr_mr_res["status"] == "complaint_created"
    assert addr_mr_res["ticket"].startswith(f"DHL-{datetime.now(timezone.utc).year}-")
    c2 = db.query(Complaint).filter(Complaint.tracking_number == addr_mr_res["ticket"]).first()
    assert c2 is not None
    assert c2.location_address == "देवपूर, धुळे 424002"
    assert c2.latitude is None
    assert c2.longitude is None


def test_event_reporting_full_flow_success(db, auth_citizen, sent_messages, future_event_date):
    """Complete 5-step public event reporting workflow through confirmation and persistence."""
    from server.models.event_report import EventReport

    # Step 1: Initiate event reporting
    init_res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="event"
    )
    assert init_res["status"] == "awaiting_event_category"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_EVENT_CATEGORY"

    # Step 2: Choose category (e.g. RELIGIOUS / Religious Event)
    cat_res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="RELIGIOUS"
    )
    assert cat_res["status"] == "awaiting_event_date"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_EVENT_DATE"

    # Step 3: Provide event date
    date_res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body=future_event_date
    )
    assert date_res["status"] == "awaiting_event_time"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_EVENT_TIME"

    # Step 4: Provide event time
    time_res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="06:30 PM"
    )
    assert time_res["status"] == "awaiting_event_location"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_EVENT_LOCATION"

    # Step 5: Send location pin
    loc_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=20.9042,
        longitude=74.7749
    )
    assert loc_res["status"] == "awaiting_event_confirmation"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_EVENT_CONFIRMATION"
    assert future_event_date in loc_res["reply"]
    assert "06:30 PM" in loc_res["reply"]

    # Step 6: Confirm event submission
    confirm_res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="EVENT_CONFIRM"
    )
    assert confirm_res["status"] == "event_created"
    assert confirm_res["reference_id"].startswith(f"EVT-{datetime.now(timezone.utc).year}-")
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "IDLE"
    assert auth_citizen.pending_complaint_data is None

    # Verify event report persistence in database with genuine location pin coordinates
    saved_event = db.query(EventReport).filter(
        EventReport.reference_id == confirm_res["reference_id"]
    ).first()
    assert saved_event is not None
    assert "Religious" in saved_event.category or "धार्मिक" in saved_event.category
    assert saved_event.event_date == datetime.strptime(future_event_date, "%d/%m/%Y").date()
    assert saved_event.event_time == "06:30 PM"
    assert abs(saved_event.latitude - 20.9042) < 0.001
    assert abs(saved_event.longitude - 74.7749) < 0.001
    assert saved_event.whatsapp_citizen_id == auth_citizen.id


def test_event_reporting_manual_address_fallback(db, auth_citizen, future_event_date):
    """Event reporting supports manual address input as fallback with NULL coordinates."""
    from server.models.event_report import EventReport

    # Fast forward citizen to AWAITING_EVENT_LOCATION
    auth_citizen.conversation_state = "AWAITING_EVENT_LOCATION"
    auth_citizen.pending_complaint_data = json.dumps({
        "event_category": "PUBLIC",
        "event_date": future_event_date,
        "event_time": "10:00 AM"
    })
    db.commit()

    # Provide venue address
    loc_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "text",
        text_body="ADDRESS: SSVPS Ground, Vidyanagari, Deopur, Dhule"
    )
    assert loc_res["status"] == "awaiting_event_confirmation"
    assert "SSVPS Ground" in loc_res["reply"]

    # Confirm
    conf_res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="CONFIRM"
    )
    assert conf_res["status"] == "event_created"
    assert conf_res["reference_id"].startswith(f"EVT-{datetime.now(timezone.utc).year}-")

    saved = db.query(EventReport).filter(EventReport.reference_id == conf_res["reference_id"]).first()
    assert saved is not None
    assert saved.location_address == "SSVPS Ground, Vidyanagari, Deopur, Dhule"
    assert saved.latitude is None
    assert saved.longitude is None


def test_event_reporting_date_validation(db, auth_citizen, future_event_date):
    """Test date validation rejects past dates, invalid formats, and nonsensical dates."""
    auth_citizen.conversation_state = "AWAITING_EVENT_DATE"
    auth_citizen.pending_complaint_data = json.dumps({"event_category": "WEDDING"})
    db.commit()

    # Past date
    res_past = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="01/01/2020"
    )
    assert res_past["status"] == "invalid_event_date"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_EVENT_DATE"

    # Wrong format (YYYY-MM-DD instead of DD/MM/YYYY)
    res_fmt = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="2026-12-25"
    )
    assert res_fmt["status"] == "invalid_event_date"

    # Non-existent date
    res_bad = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="31/02/2026"
    )
    assert res_bad["status"] == "invalid_event_date"

    # Valid future date transitions to next state
    res_ok = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body=future_event_date
    )
    assert res_ok["status"] == "awaiting_event_time"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_EVENT_TIME"


def test_event_reporting_time_validation(db, auth_citizen, future_event_date):
    """Test time validation supports both 12-hour (AM/PM) and 24-hour formats and formats canonically."""
    auth_citizen.conversation_state = "AWAITING_EVENT_TIME"
    auth_citizen.pending_complaint_data = json.dumps({
        "event_category": "CLEANUP",
        "event_date": future_event_date
    })
    db.commit()

    # Invalid time string
    res_bad = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="evening at sunset"
    )
    assert res_bad["status"] == "invalid_event_time"

    # Valid 24-hour time 18:30 -> canonical 06:30 PM
    res_24 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="18:30"
    )
    assert res_24["status"] == "awaiting_event_location"
    db.refresh(auth_citizen)
    data = json.loads(auth_citizen.pending_complaint_data)
    assert data["event_time"] == "06:30 PM"


def test_event_reporting_cancellation(db, auth_citizen, future_event_date):
    """Citizens can cancel event reporting at any point and return to clean IDLE state."""
    auth_citizen.conversation_state = "AWAITING_EVENT_TIME"
    auth_citizen.pending_complaint_data = json.dumps({
        "event_category": "FESTIVAL",
        "event_date": future_event_date
    })
    db.commit()

    # Cancel via CANCEL
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="CANCEL"
    )
    assert res["status"] in ("cancelled", "event_cancelled")
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "IDLE"
    assert auth_citizen.pending_complaint_data is None


def test_cross_state_isolation_event_vs_waste(db, auth_citizen):
    """Ensure strict isolation between waste complaints and event reporting."""
    # When in AWAITING_EVENT_DATE, sending a location pin is NOT processed as waste complaint
    auth_citizen.conversation_state = "AWAITING_EVENT_DATE"
    auth_citizen.pending_complaint_data = json.dumps({"event_category": "OTHER"})
    db.commit()

    loc_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=20.9042,
        longitude=74.7749
    )
    # The event date validator rejects the unexpected location pin and preserves event date state
    assert loc_res["status"] == "invalid_event_date"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_EVENT_DATE"

    # When in IDLE, sending a location pin without an image asks for photo
    auth_citizen.conversation_state = "IDLE"
    auth_citizen.pending_complaint_data = None
    db.commit()

    idle_loc = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=20.9042,
        longitude=74.7749
    )
    assert idle_loc["status"] == "awaiting_photo"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_PHOTO"


def test_conversation_recovery_after_restart(db, auth_citizen, future_event_date):
    """Conversation state and pending data survive application restarts and multi-turn persistence."""
    auth_citizen.conversation_state = "AWAITING_EVENT_TIME"
    auth_citizen.pending_complaint_data = json.dumps({
        "event_category": "SCHOOL",
        "event_date": future_event_date
    })
    db.commit()

    # Simulate restart by refreshing from clean session
    db.expire_all()

    step_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "text",
        text_body="11:00 AM"
    )
    assert step_res["status"] == "awaiting_event_location"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_EVENT_LOCATION"
    data = json.loads(auth_citizen.pending_complaint_data)
    assert data["event_category"] == "SCHOOL"
    assert data["event_date"] == future_event_date
    assert data["event_time"] == "11:00 AM"


def test_dynamic_utc_year_generation_mocked():
    """Verify that both event reference IDs and WhatsApp tracking IDs dynamically use current UTC year."""
    from server.services.whatsapp_service import _generate_event_reference_id, _generate_whatsapp_tracking_id

    for test_year in (2026, 2027, 2030):
        fake_now = datetime(test_year, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
        with patch("server.services.whatsapp_service.datetime") as mock_dt:
            mock_dt.now.return_value = fake_now
            mock_dt.side_effect = lambda *args, **kw: datetime(*args, **kw)

            # Event Reference ID: EVT-<YEAR>-<8 chars>
            evt_ref = _generate_event_reference_id()
            assert evt_ref.startswith(f"EVT-{test_year}-")
            parts = evt_ref.split("-")
            assert len(parts) == 3
            assert parts[0] == "EVT"
            assert parts[1] == str(test_year)
            assert len(parts[2]) == 8
            assert len(evt_ref) <= 32

            # Complaint Tracking ID: DHL-<YEAR>-W<ward>-<9 chars>
            track_id = _generate_whatsapp_tracking_id("Ward 5")
            assert track_id.startswith(f"DHL-{test_year}-W5-")
            t_parts = track_id.split("-")
            assert len(t_parts) == 4
            assert t_parts[0] == "DHL"
            assert t_parts[1] == str(test_year)
            assert t_parts[2] == "W5"
            assert len(t_parts[3]) == 9
            assert len(track_id) <= 30


def test_manual_waste_and_event_address_sets_null_coordinates(db, auth_citizen, future_event_date):
    """Confirm manual text address submissions never receive synthetic GPS coordinates."""
    from server.models.complaint import Complaint
    from server.models.event_report import EventReport

    # 1. Waste complaint with manual address
    WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "image",
        media_url="r2:complaints/test_manual_null.jpg"
    )
    exact_waste_addr = "Near Old Bus Stand, Sakri Road, Dhule 424001"
    res_waste = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "text",
        text_body=f"ADDRESS: {exact_waste_addr}"
    )
    assert res_waste["status"] == "complaint_created"
    comp = db.query(Complaint).filter(Complaint.tracking_number == res_waste["ticket"]).first()
    assert comp is not None
    assert comp.location_address == exact_waste_addr
    assert comp.latitude is None
    assert comp.longitude is None

    # 2. Event report with manual address
    auth_citizen.conversation_state = "AWAITING_EVENT_LOCATION"
    auth_citizen.pending_complaint_data = json.dumps({
        "event_category": "FESTIVAL",
        "event_date": future_event_date,
        "event_time": "05:00 PM"
    })
    db.commit()

    exact_event_addr = "Shivaji Natyamandir, Station Road, Dhule"
    WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "text",
        text_body=f"ADDRESS: {exact_event_addr}"
    )
    res_evt = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "text",
        text_body="CONFIRM"
    )
    assert res_evt["status"] == "event_created"
    evt = db.query(EventReport).filter(EventReport.reference_id == res_evt["reference_id"]).first()
    assert evt is not None
    assert evt.location_address == exact_event_addr
    assert evt.latitude is None
    assert evt.longitude is None


def test_genuine_location_pin_preserves_actual_coordinates(db, auth_citizen, future_event_date):
    """Confirm genuine WhatsApp location pins preserve exact submitted coordinates."""
    from server.models.complaint import Complaint
    from server.models.event_report import EventReport

    test_lat = 20.9150
    test_lng = 74.7820

    # 1. Waste complaint with genuine location
    WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "image",
        media_url="r2:complaints/test_genuine_pin.jpg"
    )
    res_waste = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=test_lat,
        longitude=test_lng
    )
    assert res_waste["status"] == "complaint_created"
    comp = db.query(Complaint).filter(Complaint.tracking_number == res_waste["ticket"]).first()
    assert comp is not None
    assert abs(comp.latitude - test_lat) < 0.0001
    assert abs(comp.longitude - test_lng) < 0.0001
    assert "Geotagged via WhatsApp" in comp.location_address

    # 2. Event report with genuine location
    auth_citizen.conversation_state = "AWAITING_EVENT_LOCATION"
    auth_citizen.pending_complaint_data = json.dumps({
        "event_category": "CLEANUP",
        "event_date": future_event_date,
        "event_time": "07:00 AM"
    })
    db.commit()

    WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=test_lat,
        longitude=test_lng
    )
    res_evt = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="EVENT_CONFIRM"
    )
    assert res_evt["status"] == "event_created"
    evt = db.query(EventReport).filter(EventReport.reference_id == res_evt["reference_id"]).first()
    assert evt is not None
    assert abs(evt.latitude - test_lat) < 0.0001
    assert abs(evt.longitude - test_lng) < 0.0001
    assert "Geotagged via WhatsApp" in evt.location_address


def test_bilingual_location_request_instructions_and_button_action():
    """Verify bilingual instructions and native action.name = 'send_location'."""
    from server.services.whatsapp_service import _build_texts

    texts = _build_texts()
    for lang in ("mr", "en"):
        prompt = texts[lang]["ask_location"]
        assert "📍 Location Required / स्थान आवश्यक" in prompt
        assert "कृपया खालील बटण दाबून कचऱ्याचे ठिकाण शेअर करा." in prompt
        assert "Please tap below to share the waste location." in prompt

        payload = WhatsAppService.build_location_request_interactive(prompt)
        assert payload["type"] == "location_request_message"
        assert payload["action"] == {"name": "send_location"}
        assert payload["body"]["text"] == prompt[:1024]


def test_waste_photo_triggers_bilingual_location_request_button(db, auth_citizen, sent_messages):
    """Submitting a waste photo triggers photo ack and native location_request_message button."""
    res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "image",
        media_url="r2:complaints/sample_waste_bilingual.jpg"
    )

    assert res["status"] == "awaiting_location"
    assert len(sent_messages) == 2

    # Message 0: Photo ack
    ack_msg = sent_messages[0]
    assert "Photo received" in ack_msg["message_text"] or "फोटो प्राप्त झाला" in ack_msg["message_text"]

    # Message 1: Native location request interactive message
    loc_msg = sent_messages[1]
    assert loc_msg["interactive"] is not None
    assert loc_msg["interactive"]["type"] == "location_request_message"
    assert loc_msg["interactive"]["action"]["name"] == "send_location"
    body_text = loc_msg["interactive"]["body"]["text"]
    assert "📍 Location Required / स्थान आवश्यक" in body_text
    assert "कृपया खालील बटण दाबून कचऱ्याचे ठिकाण शेअर करा." in body_text
    assert "Please tap below to share the waste location." in body_text


def test_incoming_location_persists_coordinates_and_optional_name_address(db, auth_citizen):
    """Webhook location payload extracts lat/lng and optional name/address into DB."""
    from server.models.complaint import Complaint
    from server.models.task import DriverTask

    # Step 1: Submit photo
    WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "image",
        media_url="r2:complaints/waste_with_meta_loc.jpg"
    )

    # Step 2: Inbound location with coordinates and optional name/address
    test_lat = 20.9042
    test_lng = 74.7749
    loc_name = "Dhule Municipal Plaza"
    loc_address = "Station Road, Dhule"

    res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=test_lat,
        longitude=test_lng,
        location_name=loc_name,
        location_address=loc_address
    )

    assert res["status"] == "complaint_created"
    comp = db.query(Complaint).filter(Complaint.tracking_number == res["ticket"]).first()
    assert comp is not None
    assert abs(comp.latitude - test_lat) < 0.0001
    assert abs(comp.longitude - test_lng) < 0.0001
    assert loc_name in comp.location_address
    assert loc_address in comp.location_address

    # Verify DriverTask association
    task = db.query(DriverTask).filter(DriverTask.complaint_id == comp.id).first()
    assert task is not None
    assert task.location_name == comp.location_address

    # Verify session is reset to IDLE
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "IDLE"
    assert auth_citizen.pending_complaint_data is None


def test_location_cancellation_gracefully_resets_session(db, auth_citizen):
    """Citizen sending CANCEL while awaiting location cancels gracefully."""
    # Step 1: Submit photo
    WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "image",
        media_url="r2:complaints/waste_cancel.jpg"
    )
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_LOCATION"

    # Step 2: Citizen types CANCEL
    res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "text",
        text_body="CANCEL"
    )
    assert res["status"] == "cancelled"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "IDLE"
    assert auth_citizen.pending_complaint_data is None
    assert "रद्द" in res["reply"] or "cancelled" in res["reply"].lower()



# ============================================================
# Language Selection & Primary Button Regression Tests
# ============================================================

@pytest.fixture
def lang_citizen(db):
    """
    A linked/authorized citizen in AWAITING_LANGUAGE state with no preferred_language.
    Simulates a brand-new citizen who has just been linked but has not yet selected a language.
    """
    suffix = uuid.uuid4().hex[:8]
    test_phone = f"9199{uuid.uuid4().int % 100000000:08d}"
    user = User(
        full_name="Nandini Kulkarni",
        email=f"nandini_{suffix}@cityswap.io",
        phone=test_phone,
        role="citizen",
        ward="Ward 12",
        is_active=True
    )
    db.add(user)
    db.commit()
    db.refresh(user)

    citizen = WhatsAppCitizen(
        phone_number=test_phone,
        full_name="Nandini Kulkarni",
        ward="Ward 5",
        is_authorized=True,
        user_id=user.id,
        preferred_language=None,
        eco_coins=100,
        conversation_state="AWAITING_LANGUAGE"
    )
    db.add(citizen)
    db.commit()
    db.refresh(citizen)

    yield citizen

    try:
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.id == citizen.id).delete()
        db.query(User).filter(User.id == user.id).delete()
        db.commit()
    except Exception:
        db.rollback()


def test_first_time_language_selection_prompt(db, lang_citizen, sent_messages):
    """
    A citizen in AWAITING_LANGUAGE state sending random text receives the
    language selection interactive button message (English / मराठी).
    """
    res = WhatsAppService.handle_incoming_message(
        db, lang_citizen.phone_number, "text", text_body="hello"
    )
    assert res["status"] == "awaiting_language"
    assert len(sent_messages) == 1
    interactive = sent_messages[0]["interactive"]
    assert interactive["type"] == "button"
    button_ids = [b["reply"]["id"] for b in interactive["action"]["buttons"]]
    assert "LANG_EN" in button_ids
    assert "LANG_MR" in button_ids
    # Citizen state should still be AWAITING_LANGUAGE
    db.refresh(lang_citizen)
    assert lang_citizen.conversation_state == "AWAITING_LANGUAGE"


def test_language_selection_persists_english_and_sends_primary_buttons(db, lang_citizen, sent_messages):
    """
    Selecting English (LANG_EN) persists preferred_language='en', resets state to IDLE,
    and returns a localized welcome with 3 primary buttons.
    """
    res = WhatsAppService.handle_incoming_message(
        db, lang_citizen.phone_number, "interactive", text_body="LANG_EN"
    )
    assert res["status"] == "language_selected"
    assert res["language"] == "en"

    db.refresh(lang_citizen)
    assert lang_citizen.preferred_language == "en"
    assert lang_citizen.conversation_state == "IDLE"

    # Should have sent exactly 1 message: welcome + 3 primary buttons
    assert len(sent_messages) == 1
    interactive = sent_messages[0]["interactive"]
    assert interactive["type"] == "button"
    button_ids = [b["reply"]["id"] for b in interactive["action"]["buttons"]]
    assert "REPORT_WASTE" in button_ids
    assert "GENERAL_COMPLAINT" in button_ids
    assert "OPEN_FULL_MENU" in button_ids
    # Verify English button titles
    button_titles = [b["reply"]["title"] for b in interactive["action"]["buttons"]]
    assert any("Report Waste" in t for t in button_titles)
    assert any("General Complaint" in t for t in button_titles)
    assert any("Full Menu" in t or "Open" in t for t in button_titles)
    # All button titles must be ≤ 20 chars (Meta API limit)
    for t in button_titles:
        assert len(t) <= 20, f"Button title too long ({len(t)}): {t!r}"


def test_language_selection_persists_marathi_and_sends_primary_buttons(db, lang_citizen, sent_messages):
    """
    Selecting मराठी (LANG_MR) persists preferred_language='mr', resets state to IDLE,
    and returns a localized Marathi welcome with 3 primary buttons in Marathi.
    """
    res = WhatsAppService.handle_incoming_message(
        db, lang_citizen.phone_number, "interactive", text_body="LANG_MR"
    )
    assert res["status"] == "language_selected"
    assert res["language"] == "mr"

    db.refresh(lang_citizen)
    assert lang_citizen.preferred_language == "mr"
    assert lang_citizen.conversation_state == "IDLE"

    assert len(sent_messages) == 1
    interactive = sent_messages[0]["interactive"]
    assert interactive["type"] == "button"
    button_ids = [b["reply"]["id"] for b in interactive["action"]["buttons"]]
    assert "REPORT_WASTE" in button_ids
    assert "GENERAL_COMPLAINT" in button_ids
    assert "OPEN_FULL_MENU" in button_ids
    # All button titles must be ≤ 20 chars
    for b in interactive["action"]["buttons"]:
        title = b["reply"]["title"]
        assert len(title) <= 20, f"Button title too long ({len(title)}): {title!r}"


def test_returning_user_retains_language_and_skips_selection(db, auth_citizen, sent_messages):
    """
    A returning citizen with preferred_language='en' (IDLE state) sending 'hey' receives
    the localized welcome and 3 primary buttons — WITHOUT language selection prompt.
    """
    # auth_citizen has preferred_language="en", conversation_state="IDLE"
    assert auth_citizen.preferred_language == "en"
    assert auth_citizen.conversation_state == "IDLE"

    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="hey"
    )
    assert res["status"] == "menu_presented"
    # Must send 1 message: welcome + 3 primary buttons combined
    assert len(sent_messages) == 1
    interactive = sent_messages[0]["interactive"]
    assert interactive["type"] == "button"
    button_ids = [b["reply"]["id"] for b in interactive["action"]["buttons"]]
    # Should NOT receive language selection buttons
    assert "LANG_EN" not in button_ids
    assert "LANG_MR" not in button_ids
    # Should receive primary service buttons
    assert "REPORT_WASTE" in button_ids
    assert "GENERAL_COMPLAINT" in button_ids
    assert "OPEN_FULL_MENU" in button_ids
    # Language preference unchanged
    db.refresh(auth_citizen)
    assert auth_citizen.preferred_language == "en"


def test_primary_buttons_invoke_correct_workflows(db, auth_citizen):
    """
    Tapping each primary button ID routes to the correct conversation workflow.
    - REPORT_WASTE      → AWAITING_PHOTO
    - GENERAL_COMPLAINT → AWAITING_GENERAL_COMPLAINT
    - OPEN_FULL_MENU    → full_menu_presented (8-option interactive list)
    """
    # REPORT_WASTE
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="REPORT_WASTE"
    )
    assert res["status"] == "awaiting_photo"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_PHOTO"

    # Reset state
    auth_citizen.conversation_state = "IDLE"
    db.commit()

    # GENERAL_COMPLAINT
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="GENERAL_COMPLAINT"
    )
    assert res["status"] == "awaiting_general_complaint"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_GENERAL_COMPLAINT"

    # Reset state
    auth_citizen.conversation_state = "IDLE"
    db.commit()

    # OPEN_FULL_MENU
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="OPEN_FULL_MENU"
    )
    assert res["status"] == "full_menu_presented"


def test_help_language_switch_updates_preference_and_sends_primary_buttons(db, auth_citizen, sent_messages):
    """
    Switching language via MENU_HELP_LANG → LANG_MR updates preferred_language to 'mr'
    and sends a localized response. Subsequent greeting returns Marathi primary buttons.
    """
    # Step 1: Open help
    res_help = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_HELP_LANG"
    )
    assert res_help["status"] == "help"
    # Help message should include LANG_EN and LANG_MR buttons
    help_interactive = sent_messages[-1]["interactive"]
    help_btn_ids = [b["reply"]["id"] for b in help_interactive["action"]["buttons"]]
    assert "LANG_EN" in help_btn_ids
    assert "LANG_MR" in help_btn_ids

    # Step 2: Switch to Marathi
    sent_messages.clear()
    res_switch = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="LANG_MR"
    )
    assert res_switch["status"] == "help"  # existing language switch path keeps status="help"
    db.refresh(auth_citizen)
    assert auth_citizen.preferred_language == "mr"

    # Step 3: Send greeting — should now receive Marathi primary buttons
    sent_messages.clear()
    res_menu = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="hello"
    )
    assert res_menu["status"] == "menu_presented"
    primary_interactive = sent_messages[0]["interactive"]
    button_titles = [b["reply"]["title"] for b in primary_interactive["action"]["buttons"]]
    # Marathi buttons should contain Marathi text characters
    combined = " ".join(button_titles)
    assert "कचरा" in combined or "तक्रार" in combined or "मेनू" in combined


def test_build_language_selection_interactive_spec_compliance():
    """
    build_language_selection_interactive() returns a well-formed Meta button payload
    with exactly 2 buttons (English, मराठी) and all titles within the 20-char limit.
    """
    payload = WhatsAppService.build_language_selection_interactive()
    assert payload["type"] == "button"
    buttons = payload["action"]["buttons"]
    assert len(buttons) == 2
    ids = [b["reply"]["id"] for b in buttons]
    assert "LANG_EN" in ids
    assert "LANG_MR" in ids
    for b in buttons:
        assert len(b["reply"]["title"]) <= 20


def test_build_primary_buttons_interactive_spec_compliance():
    """
    build_primary_buttons_interactive() returns a well-formed Meta button payload
    with exactly 3 buttons and all titles within the 20-char Meta API limit.
    """
    for lang in ["en", "mr"]:
        payload = WhatsAppService.build_primary_buttons_interactive(lang=lang)
        assert payload["type"] == "button"
        buttons = payload["action"]["buttons"]
        assert len(buttons) == 3
        ids = [b["reply"]["id"] for b in buttons]
        assert "REPORT_WASTE" in ids
        assert "GENERAL_COMPLAINT" in ids
        assert "OPEN_FULL_MENU" in ids
        for b in buttons:
            title = b["reply"]["title"]
            assert len(title) <= 20, (
                f"[lang={lang}] Button title exceeds 20 chars ({len(title)}): {title!r}"
            )


@pytest.mark.parametrize("cmd", ["START", "start", "LANG", "LANGUAGE", "lang", "language"])
def test_explicit_commands_reopen_language_selection(db, auth_citizen, sent_messages, cmd):
    """
    Explicit START, LANG, and LANGUAGE commands reopen language selection,
    even for existing citizens who already have a preferred_language set and are in IDLE state.
    """
    assert auth_citizen.preferred_language == "en"
    assert auth_citizen.conversation_state == "IDLE"

    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body=cmd
    )
    assert res["status"] == "awaiting_language"
    assert len(sent_messages) == 1
    interactive = sent_messages[0]["interactive"]
    assert interactive["type"] == "button"
    button_ids = [b["reply"]["id"] for b in interactive["action"]["buttons"]]
    assert "LANG_EN" in button_ids
    assert "LANG_MR" in button_ids

    # Citizen state is updated to AWAITING_LANGUAGE
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_LANGUAGE"


@pytest.mark.parametrize("greeting_cmd", ["hey", "hello", "hi", "yoo", "yo", "namaskar", "namaste", "नमस्कार", "hello!", "yoo!"])
def test_normalized_greetings_use_consistent_welcome_handler(db, auth_citizen, sent_messages, greeting_cmd):
    """
    Normalized greetings (hey, hello, hi, yoo, yo, namaskar) all invoke one consistent
    welcome handler, delivering localized welcome text and the 3 primary buttons.
    Never produces 'Unrecognized option'.
    """
    assert auth_citizen.preferred_language == "en"
    assert auth_citizen.conversation_state == "IDLE"

    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body=greeting_cmd
    )
    assert res["status"] == "menu_presented"
    assert len(sent_messages) == 1
    msg = sent_messages[0]
    assert "Unrecognized option" not in msg["message_text"]
    assert msg["interactive"]["type"] == "button"
    button_ids = [b["reply"]["id"] for b in msg["interactive"]["action"]["buttons"]]
    assert "REPORT_WASTE" in button_ids
    assert "GENERAL_COMPLAINT" in button_ids
    assert "OPEN_FULL_MENU" in button_ids



def test_open_full_menu_sends_immediate_full_menu_without_secondary_list_cta(db, auth_citizen, sent_messages):
    """
    Selecting OPEN_FULL_MENU opens the dedicated Meta interactive list containing all
    8 civic services instead of re-sending the welcome message with the same 3 buttons.
    """
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="OPEN_FULL_MENU"
    )
    assert res["status"] == "full_menu_presented"
    assert len(sent_messages) == 1
    interactive = sent_messages[0]["interactive"]
    assert interactive["type"] == "list"
    rows = interactive["action"]["sections"][0]["rows"]
    assert len(rows) == 8
    row_ids = [r["id"] for r in rows]
    assert "OPEN_FULL_MENU" not in row_ids
    assert "MENU_REPORT_WASTE" in row_ids
    assert "MENU_COLLECTION_SCHEDULE" in row_ids

    body_text = interactive["body"]["text"]
    assert "EcoPulse AI — Municipal Services" in body_text
    assert "1. 🗑️ Report Waste" in body_text
    assert "2. ⚠️ General Complaint" in body_text
    assert "3. 🚛 Garbage Vehicle Tracking" in body_text
    assert "4. 🗓️ Event Planning" in body_text
    assert "5. 🪙 EcoWallet & Rewards" in body_text
    assert "6. 📋 My Complaints" in body_text
    assert "7. 🏆 Municipal Notices" in body_text
    assert "8. ❓ Help & Language" in body_text


def test_repeated_open_full_menu_clicks_prevent_recursion_and_duplicates(db, auth_citizen, sent_messages):
    """
    Repeated clicks on OPEN_FULL_MENU send exactly one interactive list message per invocation.
    Never produces recursive handlers or duplicate messages.
    """
    # First click
    res1 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="OPEN_FULL_MENU"
    )
    assert res1["status"] == "full_menu_presented"
    assert len(sent_messages) == 1
    assert sent_messages[0]["interactive"]["type"] == "list"

    # Second click
    sent_messages.clear()
    res2 = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="OPEN_FULL_MENU"
    )
    assert res2["status"] == "full_menu_presented"
    assert len(sent_messages) == 1
    assert sent_messages[0]["interactive"]["type"] == "list"


@pytest.mark.parametrize("callback_id,expected_status", [
    ("MENU_REPORT_WASTE", "awaiting_photo"),
    ("MENU_GENERAL_COMPLAINT", "awaiting_general_complaint"),
    ("MENU_VEHICLE_TRACKING", "truck_unavailable"),
    ("MENU_COLLECTION_SCHEDULE", "event_flow_sent"),
    ("MENU_ECO_WALLET", "wallet_info"),
    ("MENU_MY_COMPLAINTS", "track_complaints"),
    ("MENU_NOTICES", "notices_unavailable"),
    ("MENU_HELP_LANG", "help"),
])
def test_all_eight_full_menu_list_callbacks_route_to_handlers(
    db, auth_citizen, sent_messages, callback_id, expected_status
):
    auth_citizen.conversation_state = "IDLE"
    db.commit()
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body=callback_id
    )
    assert res["status"] == expected_status
    assert len(sent_messages) == 1


@pytest.mark.parametrize("option_num,expected_status", [
    ("1", "awaiting_photo"),
    ("2", "awaiting_general_complaint"),
    ("3", "truck_unavailable"),
    ("4", "event_flow_sent"),
    ("5", "wallet_info"),
    ("6", "track_complaints"),
    ("7", "notices_unavailable"),
    ("8", "help"),
])
def test_all_eight_numbered_replies_route_to_intended_workflows(db, auth_citizen, sent_messages, option_num, expected_status):
    """
    All eight numbered options (1 through 8) are directly selectable via their numbered text replies
    and correctly route to their designated workflows.
    """
    auth_citizen.conversation_state = "IDLE"
    db.commit()

    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body=option_num
    )
    assert res["status"] == expected_status
    assert len(sent_messages) == 1


def test_marathi_full_menu_localization_and_quick_action_buttons(db, auth_citizen, sent_messages):
    """
    When Marathi preferred language is set, OPEN_FULL_MENU delivers bilingual Marathi-first
    heading, greeting, all 8 numbered services, and the localized interactive list menu.
    """
    auth_citizen.preferred_language = "mr"
    auth_citizen.conversation_state = "IDLE"
    db.commit()

    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="OPEN_FULL_MENU"
    )
    assert res["status"] == "full_menu_presented"
    assert len(sent_messages) == 1
    interactive = sent_messages[0]["interactive"]
    assert interactive["type"] == "list"
    assert len(interactive["action"]["button"]) <= 20
    assert interactive["action"]["button"] == "मेनू उघडा"
    rows = interactive["action"]["sections"][0]["rows"]
    assert len(rows) == 8
    for r in rows:
        assert len(r["title"]) <= 24
        assert len(r["description"]) <= 72

    body_text = interactive["body"]["text"]
    assert "EcoPulse AI — नागरी सेवा" in body_text
    assert "नमस्कार" in body_text
    assert "1. 🗑️ कचरा नोंदवा / Report Waste" in body_text
    assert "2. ⚠️ सामान्य तक्रार / General Complaint" in body_text
    assert "3. 🚛 घंटागाडी ट्रॅकिंग / Garbage Vehicle Tracking" in body_text
    assert "4. 🗓️ कार्यक्रम नियोजन / Event Planning" in body_text
    assert "5. 🪙 इको-वॉलेट आणि रिवॉर्ड्स / EcoWallet & Rewards" in body_text
    assert "6. 📋 माझ्या तक्रारी / My Complaints" in body_text
    assert "7. 🏆 महापालिका सूचना / Municipal Notices" in body_text
    assert "8. ❓ मदत आणि भाषा / Help & Language" in body_text


def test_greeting_sends_approved_municipal_template_with_all_services(db, auth_citizen, sent_messages):
    """
    Normal greeting displays the approved EcoPulse municipal template with
    municipal heading, localized greeting, all eight numbered services, and three primary buttons.
    """
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="hello"
    )
    assert res["status"] == "menu_presented"
    assert len(sent_messages) == 1
    msg = sent_messages[0]
    assert msg["interactive"] is not None
    assert msg["interactive"]["type"] == "button"
    assert len(msg["interactive"]["action"]["buttons"]) == 3
    # Numbered options 1 through 8 must be present in the approved municipal template
    for i in range(1, 9):
        assert f"{i}." in msg["message_text"]


def test_first_time_citizen_prompted_for_language_selection_first(db, auth_citizen, sent_messages):
    """
    First-time citizens without a saved preferred_language must receive the language-selection
    message first. The main menu must NOT be sent before language selection.
    """
    auth_citizen.preferred_language = None
    auth_citizen.conversation_state = "IDLE"
    db.commit()

    for trigger in ["hi", "hello", "yoo", "yo", "start"]:
        sent_messages.clear()
        res = WhatsAppService.handle_incoming_message(
            db, auth_citizen.phone_number, "text", text_body=trigger
        )
        assert res["status"] == "awaiting_language"
        assert len(sent_messages) == 1
        interactive = sent_messages[0]["interactive"]
        assert interactive["type"] == "button"
        button_ids = [b["reply"]["id"] for b in interactive["action"]["buttons"]]
        assert "LANG_EN" in button_ids
        assert "LANG_MR" in button_ids
        # Main menu must not be sent
        assert "Report Waste" not in sent_messages[0]["message_text"]


def test_first_time_citizen_selects_language_and_receives_approved_template(db, auth_citizen, sent_messages):
    """
    When a first-time citizen in AWAITING_LANGUAGE selects a language:
    - Language is persisted in preferred_language
    - State returns to IDLE
    - Approved municipal template in chosen language with 3 primary buttons is sent
    """
    # Test English selection
    auth_citizen.preferred_language = None
    auth_citizen.conversation_state = "AWAITING_LANGUAGE"
    db.commit()

    res_en = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="LANG_EN"
    )
    assert res_en["status"] == "language_selected"
    assert res_en["language"] == "en"
    db.refresh(auth_citizen)
    assert auth_citizen.preferred_language == "en"
    assert auth_citizen.conversation_state == "IDLE"
    assert len(sent_messages) == 1
    assert "EcoPulse AI — Municipal Services" in sent_messages[0]["message_text"]
    assert "1. 🗑️ Report Waste" in sent_messages[0]["message_text"]

    # Test Marathi selection
    sent_messages.clear()
    auth_citizen.preferred_language = None
    auth_citizen.conversation_state = "AWAITING_LANGUAGE"
    db.commit()

    res_mr = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="LANG_MR"
    )
    assert res_mr["status"] == "language_selected"
    assert res_mr["language"] == "mr"
    db.refresh(auth_citizen)
    assert auth_citizen.preferred_language == "mr"
    assert auth_citizen.conversation_state == "IDLE"
    assert len(sent_messages) == 1
    assert "EcoPulse AI — नागरी सेवा" in sent_messages[0]["message_text"]
    assert "1. 🗑️ कचरा नोंदवा" in sent_messages[0]["message_text"]


def test_single_response_dispatch_per_incoming_message(db, auth_citizen, sent_messages):
    """
    Every incoming message produces exactly one intended response dispatch.
    Zero duplicate messages across greetings, buttons, and numeric replies.
    """
    # 1. Greeting
    sent_messages.clear()
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="yoo"
    )
    assert len(sent_messages) == 1

    # 2. Open Full Menu button
    sent_messages.clear()
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="OPEN_FULL_MENU"
    )
    assert len(sent_messages) == 1

    # 3. Numeric selection
    sent_messages.clear()
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="5"
    )
    assert len(sent_messages) == 1


def test_option_4_sends_published_event_flow_and_falls_back_when_unset(db, auth_citizen, sent_messages, monkeypatch):
    from server.utils.config import config
    sent_messages.clear()
    monkeypatch.setattr(config, "WHATSAPP_EVENT_FLOW_ID", "1766727588136722")
    res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "interactive", text_body="MENU_COLLECTION_SCHEDULE"
    )
    assert res["status"] == "event_flow_sent"
    assert res["flow_id"] == "1766727588136722"
    db.refresh(auth_citizen)
    assert auth_citizen.conversation_state == "AWAITING_EVENT_FLOW"
    interactive = sent_messages[-1]["interactive"]
    assert interactive["type"] == "flow"
    assert interactive["action"]["name"] == "flow"
    params = interactive["action"]["parameters"]
    assert params["flow_id"] == "1766727588136722"
    assert params["flow_message_version"] == "3"
    assert params["mode"] == "published"
    assert params["flow_token"].startswith(f"evflow_v1_{auth_citizen.id}_")

    # Any new Flow ID uses evflow_v2_ token prefix for strict validation
    monkeypatch.setattr(config, "WHATSAPP_EVENT_FLOW_ID", "NEW_FLOW_ID_PLACEHOLDER")
    v2_res = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="4"
    )
    assert v2_res["status"] == "event_flow_sent"
    assert v2_res["flow_token"].startswith(f"evflow_v2_{auth_citizen.id}_")

    # Fallback when flow ID is empty
    monkeypatch.setattr(config, "WHATSAPP_EVENT_FLOW_ID", "")
    fallback = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "text", text_body="4"
    )
    assert fallback["status"] == "schedule_unavailable"


def test_event_flow_submission_persists_deduplicates_and_validates(db, auth_citizen, sent_messages, future_event_date):
    from datetime import datetime
    from server.models.event_report import EventReport
    expected_date = datetime.strptime(future_event_date, "%d/%m/%Y").date()
    # Valid submission
    sent_messages.clear()
    valid_payload = {
        "event_type": "Public Gathering",
        "event_date": expected_date.strftime("%Y-%m-%d"),
        "start_time": "18:00",
        "end_time": "22:00",
        "cleaning_required": "Both (Before & After)",
        "venue_address": "Shivaji Ground, Dhule",
        "google_maps_link": "https://maps.google.com/?q=20.9042,74.7749",
    }
    res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.001",
        flow_response=valid_payload,
    )
    assert res["status"] == "event_flow_submitted"
    assert res["reference_id"] in res["reply"]
    rows = db.query(EventReport).filter(EventReport.source_message_id == "wamid.flow.001").all()
    assert len(rows) == 1
    assert rows[0].whatsapp_citizen_id == auth_citizen.id
    assert rows[0].category == "Public Gathering"
    assert rows[0].event_time == "18:00"
    assert "Shivaji Ground, Dhule" in rows[0].location_address
    assert "End: 22:00" in rows[0].location_address
    assert "Cleaning: Both (Before & After)" in rows[0].location_address
    assert "Maps: https://maps.google.com/?q=20.9042,74.7749" in rows[0].location_address
    assert rows[0].latitude == pytest.approx(20.9042)
    assert rows[0].longitude == pytest.approx(74.7749)
    assert rows[0].event_date == expected_date
    assert "18:00 - 22:00" in res["reply"]

    # Invalid cleaning_required value is rejected cleanly
    bad_cleaning = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.bad_clean",
        flow_response={
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_time": "09:00",
            "end_time": "11:00",
            "cleaning_required": "Invalid Option",
            "venue_address": "Dhule",
            "google_maps_link": "https://maps.app.goo.gl/abc123",
        },
    )
    assert bad_cleaning["status"] == "event_flow_invalid"
    assert bad_cleaning["reason"] == "invalid_cleaning_required"

    # Missing Google Maps link is rejected with field-specific message
    bad_missing_maps = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.missing_maps",
        flow_response={
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_time": "09:00",
            "end_time": "11:00",
            "venue_address": "Dhule",
        },
    )
    assert bad_missing_maps["status"] == "event_flow_invalid"
    assert bad_missing_maps["reason"] == "missing_required_fields"
    assert "Google Maps Location Link" in bad_missing_maps["reply"]

    # Invalid / non-Google Maps link is rejected cleanly
    for bad_url in ("javascript:alert(1)", "https://example.com/map", "not-a-url"):
        bad_maps = WhatsAppService.handle_incoming_message(
            db,
            auth_citizen.phone_number,
            "interactive",
            text_body="flow_response",
            message_id=f"wamid.flow.bad_maps_{hash(bad_url)}",
            flow_response={
                "event_type": "Rally",
                "event_date": expected_date.strftime("%Y-%m-%d"),
                "start_time": "09:00",
                "end_time": "11:00",
                "venue_address": "Dhule",
                "google_maps_link": bad_url,
            },
        )
        assert bad_maps["status"] == "event_flow_invalid"
        assert bad_maps["reason"] == "invalid_maps_link"

    # Invalid time format & end_time <= start_time rejected cleanly
    bad_time_fmt = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.bad_time_fmt",
        flow_response={
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_time": "9:00 AM",
            "end_time": "11:00",
            "venue_address": "Dhule",
            "google_maps_link": "https://maps.app.goo.gl/abc123",
        },
    )
    assert bad_time_fmt["status"] == "event_flow_invalid"
    assert bad_time_fmt["reason"] == "invalid_start_time"

    bad_time_order = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.bad_time_order",
        flow_response={
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_time": "15:00",
            "end_time": "14:00",
            "venue_address": "Dhule",
            "google_maps_link": "https://maps.app.goo.gl/abc123",
        },
    )
    assert bad_time_order["status"] == "event_flow_invalid"
    assert bad_time_order["reason"] == "end_time_before_start_time"

    # Nested DatePicker epoch-ms payload with screen-prefixed keys and cleaning slug succeeds
    from datetime import datetime, timedelta, timezone
    epoch_ms = int(datetime(expected_date.year, expected_date.month, expected_date.day, tzinfo=timezone.utc).timestamp() * 1000)
    nested_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.nested_ok",
        flow_response={
            "data": {
                "screen_0_event_type_0": "Festival",
                "screen_0_event_date_1": str(epoch_ms),
                "screen_0_start_time_2": "09:15",
                "screen_0_end_time_3": "12:45",
                "screen_0_cleaning_required_4": "both_before_after",
                "screen_0_venue_address_5": "Deopur Ground, Dhule",
                "screen_0_google_maps_link_6": "https://maps.app.goo.gl/xyz789",
            }
        },
    )
    assert nested_res["status"] == "event_flow_submitted"
    nested_row = db.query(EventReport).filter(EventReport.source_message_id == "wamid.flow.nested_ok").one()
    assert nested_row.event_date == expected_date
    assert nested_row.event_time == "09:15"
    assert "End: 12:45" in nested_row.location_address
    assert "Cleaning: Both (Before & After)" in nested_row.location_address
    assert "Maps: https://maps.app.goo.gl/xyz789" in nested_row.location_address

    # Legacy Flow (evflow_v1_*) allows omitting Google Maps link
    legacy_ok = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.legacy_no_maps",
        flow_response={
            "flow_token": f"evflow_v1_{auth_citizen.id}_deadbeef",
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_time": "09:00",
            "end_time": "11:00",
            "venue_address": "Dhule",
        },
    )
    assert legacy_ok["status"] == "event_flow_submitted"

    # New Flow (evflow_v2_*) rejects missing Google Maps link
    v2_no_maps = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.v2_no_maps",
        flow_response={
            "flow_token": f"evflow_v2_{auth_citizen.id}_deadbeef",
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_hour": "09",
            "start_minute": "00",
            "start_period": "AM",
            "end_hour": "11",
            "end_minute": "00",
            "end_period": "AM",
            "venue_address": "Dhule",
        },
    )
    assert v2_no_maps["status"] == "event_flow_invalid"
    assert v2_no_maps["reason"] == "missing_required_fields"
    assert "Google Maps Location Link" in v2_no_maps["reply"]

    # New Flow (evflow_v2_*) accepts strict 24-hour HH:MM start_time/end_time with valid Maps link
    v2_hhmm_ok = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.v2_hhmm_ok",
        flow_response={
            "flow_token": f"evflow_v2_{auth_citizen.id}_deadbeef",
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_time": "09:00",
            "end_time": "11:00",
            "venue_address": "Dhule",
            "google_maps_link": "https://maps.app.goo.gl/v2ok123",
        },
    )
    assert v2_hhmm_ok["status"] == "event_flow_submitted"
    v2_hhmm_row = db.query(EventReport).filter(EventReport.source_message_id == "wamid.flow.v2_hhmm_ok").one()
    assert v2_hhmm_row.event_time == "09:00"
    assert "End: 11:00" in v2_hhmm_row.location_address

    # New Flow (evflow_v2_*) rejects partial split selectors
    v2_partial_split = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.v2_partial_split",
        flow_response={
            "flow_token": f"evflow_v2_{auth_citizen.id}_deadbeef",
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_hour": "09",
            "venue_address": "Dhule",
            "google_maps_link": "https://maps.app.goo.gl/v2ok123",
        },
    )
    assert v2_partial_split["status"] == "event_flow_invalid"
    assert v2_partial_split["reason"] == "missing_required_fields"
    assert "Start Minute" in v2_partial_split["reply"]

    # New Flow (evflow_v2_*) rejects invalid HH:MM format and end_time <= start_time
    v2_bad_hhmm = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.v2_bad_hhmm",
        flow_response={
            "flow_token": f"evflow_v2_{auth_citizen.id}_deadbeef",
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_time": "9:00 AM",
            "end_time": "11:00",
            "venue_address": "Dhule",
            "google_maps_link": "https://maps.app.goo.gl/v2ok123",
        },
    )
    assert v2_bad_hhmm["status"] == "event_flow_invalid"
    assert v2_bad_hhmm["reason"] == "invalid_start_time"

    v2_bad_hhmm_order = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.v2_bad_hhmm_order",
        flow_response={
            "flow_token": f"evflow_v2_{auth_citizen.id}_deadbeef",
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_time": "14:00",
            "end_time": "13:00",
            "venue_address": "Dhule",
            "google_maps_link": "https://maps.app.goo.gl/v2ok123",
        },
    )
    assert v2_bad_hhmm_order["status"] == "event_flow_invalid"
    assert v2_bad_hhmm_order["reason"] == "end_time_before_start_time"

    # New Flow (evflow_v2_*) accepts valid split selectors + valid Google Maps link
    v2_ok = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.v2_ok",
        flow_response={
            "flow_token": f"evflow_v2_{auth_citizen.id}_deadbeef",
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_hour": "10",
            "start_minute": "30",
            "start_period": "AM",
            "end_hour": "01",
            "end_minute": "30",
            "end_period": "PM",
            "cleaning_required": "After Event",
            "venue_address": "Dhule",
            "google_maps_link": "https://maps.app.goo.gl/v2ok123",
        },
    )
    assert v2_ok["status"] == "event_flow_submitted"
    v2_row = db.query(EventReport).filter(EventReport.source_message_id == "wamid.flow.v2_ok").one()
    assert v2_row.event_time == "10:30"
    assert "End: 13:30" in v2_row.location_address
    assert "10:30 - 13:30" in v2_ok["reply"]

    # Split time end <= start rejected
    v2_bad_order = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.v2_bad_order",
        flow_response={
            "flow_token": f"evflow_v2_{auth_citizen.id}_deadbeef",
            "event_type": "Rally",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_hour": "03",
            "start_minute": "00",
            "start_period": "PM",
            "end_hour": "02",
            "end_minute": "00",
            "end_period": "PM",
            "venue_address": "Dhule",
            "google_maps_link": "https://maps.app.goo.gl/v2ok123",
        },
    )
    assert v2_bad_order["status"] == "event_flow_invalid"
    assert v2_bad_order["reason"] == "end_time_before_start_time"

    # 12h -> 24h conversion matrix
    assert WhatsAppService._convert_12h_to_24h("12", "00", "AM") == ("00:00", None)
    assert WhatsAppService._convert_12h_to_24h("12", "00", "PM") == ("12:00", None)
    assert WhatsAppService._convert_12h_to_24h("10", "30", "AM") == ("10:30", None)
    assert WhatsAppService._convert_12h_to_24h("01", "30", "PM") == ("13:30", None)
    assert WhatsAppService._convert_12h_to_24h("07", "45", "PM") == ("19:45", None)
    assert WhatsAppService._convert_12h_to_24h("13", "00", "AM") == (None, "invalid_hour")
    assert WhatsAppService._convert_12h_to_24h("00", "00", "AM") == (None, "invalid_hour")
    assert WhatsAppService._convert_12h_to_24h("09", "10", "AM") == (None, "invalid_minute")
    assert WhatsAppService._convert_12h_to_24h("09", "15", "XM") == (None, "invalid_period")

    # Mismatched citizen ID or malformed flow_token must be rejected for both v1 and v2
    wrong_cid = auth_citizen.id + 999
    for bad_tok in (
        f"evflow_v1_{wrong_cid}_deadbeef",
        f"evflow_v2_{wrong_cid}_deadbeef",
        "evflow_v1_notanumber_deadbeef",
        "evflow_unknown_token",
    ):
        bad_tok_res = WhatsAppService.handle_incoming_message(
            db,
            auth_citizen.phone_number,
            "interactive",
            text_body="flow_response",
            message_id=f"wamid.flow.bad_tok_{hash(bad_tok)}",
            flow_response={
                "flow_token": bad_tok,
                "event_type": "Rally",
                "event_date": expected_date.strftime("%Y-%m-%d"),
                "start_time": "09:00",
                "end_time": "11:00",
                "venue_address": "Dhule",
                "google_maps_link": "https://maps.app.goo.gl/v2ok123",
            },
        )
        assert bad_tok_res["status"] == "event_flow_invalid"
        assert bad_tok_res["reason"] == "invalid_flow_token"

    # DatePicker epoch-ms boundary cases in IST (Asia/Kolkata):
    # - IST local midnight (18:30Z of previous day) -> preserves intended IST date
    # - UTC midnight (00:00Z) -> same date in IST (+05:30)
    # - IST afternoon (08:30Z = 14:00 IST) -> same date
    target_date = expected_date
    ist_midnight_ms = int((datetime(target_date.year, target_date.month, target_date.day, 0, 0, tzinfo=timezone.utc) - timedelta(hours=5, minutes=30)).timestamp() * 1000)
    utc_midnight_ms = int(datetime(target_date.year, target_date.month, target_date.day, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
    ist_afternoon_ms = int(datetime(target_date.year, target_date.month, target_date.day, 8, 30, tzinfo=timezone.utc).timestamp() * 1000)
    assert WhatsAppService._parse_flow_date(ist_midnight_ms) == target_date
    assert WhatsAppService._parse_flow_date(utc_midnight_ms) == target_date
    assert WhatsAppService._parse_flow_date(ist_afternoon_ms) == target_date

    # Duplicate message_id replay is idempotent
    dup = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.001",
        flow_response=valid_payload,
    )
    assert dup["status"] == "event_flow_duplicate"
    assert dup["reference_id"] == res["reference_id"]
    assert db.query(EventReport).filter(EventReport.source_message_id == "wamid.flow.001").count() == 1

    # Incomplete / invalid / past-date submissions create no rows
    bad_missing = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.bad1",
        flow_response={"category": "Rally"},
    )
    assert bad_missing["status"] == "event_flow_invalid"

    bad_past = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.bad2",
        flow_response={
            "category": "Rally",
            "event_date": "2020-01-01",
            "event_time": "10:00",
            "location_address": "Dhule",
        },
    )
    assert bad_past["status"] == "event_flow_invalid"
    assert db.query(EventReport).filter(EventReport.source_message_id.in_(["wamid.flow.bad1", "wamid.flow.bad2"])).count() == 0


def test_webhook_parses_nfm_reply_and_persists_event_report(auth_citizen, monkeypatch, future_event_date):
    import hashlib
    import hmac
    import json
    from fastapi.testclient import TestClient
    from server.main import app
    from server.utils.config import config
    from datetime import datetime
    iso_date = datetime.strptime(future_event_date, "%d/%m/%Y").strftime("%Y-%m-%d")

    monkeypatch.setattr(config, "META_APP_SECRET", "test-meta-secret")
    body = json.dumps({
        "entry": [{
            "changes": [{
                "value": {
                    "messages": [{
                        "id": "wamid.flow.webhook.1",
                        "from": auth_citizen.phone_number,
                        "type": "interactive",
                        "interactive": {
                            "type": "nfm_reply",
                            "nfm_reply": {
                                "name": "flow",
                                "body": "Sent",
                                "response_json": json.dumps({
                                    "category": "Festival",
                                    "event_date": iso_date,
                                    "event_time": "19:30",
                                    "location_address": "Deopur, Dhule",
                                }),
                            },
                        },
                    }]
                }
            }]
        }]
    }).encode("utf-8")
    sig = "sha256=" + hmac.new(b"test-meta-secret", body, hashlib.sha256).hexdigest()
    tc = TestClient(app)
    resp = tc.post("/api/whatsapp/webhook", content=body, headers={"X-Hub-Signature-256": sig})
    assert resp.status_code == 200
    assert resp.json()["status"] == "processed"


def test_duplicate_whatsapp_complaint_does_not_claim_ecocoin_reward(db, auth_citizen, sent_messages):
    import json
    from server.models.complaint import Complaint

    auth_citizen.preferred_language = "en"
    auth_citizen.conversation_state = "AWAITING_LOCATION"
    sha = "a" * 64
    phash = "0123456789abcdef"
    auth_citizen.pending_complaint_data = json.dumps({
        "flow": "waste",
        "image_url": "r2:complaints/first.jpg",
        "media_id": "mid-1",
        "sha256": sha,
        "phash": phash,
        "waste_type": "Mixed Municipal Waste",
    })
    db.commit()

    first = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "location", latitude=20.9042, longitude=74.7749, message_id="msg-dup-1"
    )
    assert first["status"] == "complaint_created"
    assert "+20 EcoCoins" in first["reply"]

    # Same image, same location -> linked duplicate, NO +20 EcoCoins reward text
    auth_citizen.conversation_state = "AWAITING_LOCATION"
    auth_citizen.pending_complaint_data = json.dumps({
        "flow": "waste",
        "image_url": "r2:complaints/second.jpg",
        "media_id": "mid-2",
        "sha256": sha,
        "phash": phash,
        "waste_type": "Mixed Municipal Waste",
    })
    db.commit()

    second = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "location", latitude=20.9042, longitude=74.7749, message_id="msg-dup-2"
    )
    assert second["status"] == "complaint_created"
    assert "+20 EcoCoins" not in second["reply"]
    assert "no duplicate EcoCoins" in second["reply"]
    assert first["ticket"] in second["reply"]

    c2 = db.query(Complaint).filter(Complaint.tracking_number == second["ticket"]).one()
    assert c2.duplicate_review_status == "linked_duplicate"

    # Same image, different location -> flagged for review, NO +20 EcoCoins reward text
    auth_citizen.conversation_state = "AWAITING_LOCATION"
    auth_citizen.pending_complaint_data = json.dumps({
        "flow": "waste",
        "image_url": "r2:complaints/third.jpg",
        "media_id": "mid-3",
        "sha256": sha,
        "phash": phash,
        "waste_type": "Mixed Municipal Waste",
    })
    db.commit()

    third = WhatsAppService.handle_incoming_message(
        db, auth_citizen.phone_number, "location", latitude=20.9500, longitude=74.8200, message_id="msg-dup-3"
    )
    assert third["status"] == "complaint_created"
    assert "+20 EcoCoins" not in third["reply"]
    assert "flagged for review" in third["reply"]
    c3 = db.query(Complaint).filter(Complaint.tracking_number == third["ticket"]).one()
    assert c3.duplicate_review_status == "needs_review"


def test_event_planning_native_location_flow_end_to_end(db, auth_citizen, sent_messages, monkeypatch, future_event_date):
    """Covers native location_request_message, context.id correlation, GPS & map pin,
    multiple pending events, invalid coords, expiration, idempotency, and confirmation."""
    from datetime import datetime, timedelta, timezone
    from server.models.event_report import EventReport

    expected_date = datetime.strptime(future_event_date, "%d/%m/%Y").date()
    outbound_counter = {"n": 0}

    def fake_send_meta_whatsapp(to_phone, message_text, buttons=None, interactive=None):
        outbound_counter["n"] += 1
        mid = f"wamid.out.locreq.{outbound_counter['n']}"
        sent_messages.append({
            "to_phone": to_phone,
            "message_text": message_text,
            "buttons": buttons,
            "interactive": interactive,
            "message_id": mid,
        })
        return {"messages": [{"id": mid}]}

    monkeypatch.setattr(WhatsAppService, "send_meta_whatsapp", staticmethod(fake_send_meta_whatsapp))

    # 1. Submit new Flow (no venue_address / google_maps_link) -> awaiting_location + native request
    sent_messages.clear()
    evt1_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.native.1",
        flow_response={
            "event_type": "Wedding",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_time": "10:00",
            "end_time": "14:00",
            "cleaning_required": "Both (Before & After)",
        },
    )
    assert evt1_res["status"] == "event_awaiting_location"
    req1_id = evt1_res["location_request_message_id"]
    assert req1_id
    req_interactive = sent_messages[-1]["interactive"]
    assert req_interactive["type"] == "location_request_message"
    assert req_interactive["action"]["name"] == "send_location"
    assert "event venue location" in sent_messages[-1]["message_text"].lower()

    evt1 = db.query(EventReport).filter(EventReport.reference_id == evt1_res["reference_id"]).one()
    assert evt1.status == "awaiting_location"
    assert evt1.end_time == "14:00"
    assert evt1.cleaning_required == "Both (Before & After)"
    assert evt1.location_request_message_id == req1_id

    # 2. Submit second pending event for same citizen
    evt2_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "interactive",
        text_body="flow_response",
        message_id="wamid.flow.native.2",
        flow_response={
            "event_type": "Festival",
            "event_date": expected_date.strftime("%Y-%m-%d"),
            "start_time": "18:00",
            "end_time": "22:00",
            "cleaning_required": "After Event",
        },
    )
    assert evt2_res["status"] == "event_awaiting_location"
    req2_id = evt2_res["location_request_message_id"]
    assert req2_id != req1_id

    # 3. Location without context.id when multiple pending -> ambiguous, neither confirmed
    ambig = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=20.9042,
        longitude=74.7749,
        message_id="wamid.loc.ambig",
    )
    assert ambig["status"] == "event_location_ambiguous"

    # 4. Invalid out-of-range coordinates with context.id -> rejected, no duplicate event
    before_count = db.query(EventReport).filter(EventReport.whatsapp_citizen_id == auth_citizen.id).count()
    bad_coords = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=120.0,
        longitude=74.7749,
        message_id="wamid.loc.badcoords",
        context_message_id=req1_id,
    )
    assert bad_coords["status"] == "event_location_invalid"
    assert db.query(EventReport).filter(EventReport.whatsapp_citizen_id == auth_citizen.id).count() == before_count
    db.refresh(evt1)
    assert evt1.status == "awaiting_location"
    req1_retry_id = evt1.location_request_message_id

    # 5. Valid manual map pin with context.id confirms evt1 (NOT evt2)
    confirm1 = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=20.9042,
        longitude=74.7749,
        location_name="Shivaji Ground",
        location_address="Station Road, Dhule",
        message_id="wamid.loc.evt1.ok",
        context_message_id=req1_retry_id,
    )
    assert confirm1["status"] == "event_confirmed"
    assert confirm1["reference_id"] == evt1.reference_id
    assert "https://www.google.com/maps?q=20.9042,74.7749" in confirm1["reply"]
    assert evt1.reference_id in confirm1["reply"]
    assert "Wedding" in confirm1["reply"]
    assert "10:00 - 14:00" in confirm1["reply"]
    assert "Both (Before & After)" in confirm1["reply"]
    assert "Shivaji Ground" in confirm1["reply"]

    db.refresh(evt1)
    assert evt1.status == "confirmed"
    assert evt1.latitude == pytest.approx(20.9042)
    assert evt1.longitude == pytest.approx(74.7749)
    assert evt1.location_name == "Shivaji Ground"
    assert evt1.maps_url == "https://www.google.com/maps?q=20.9042,74.7749"
    assert evt1.location_message_id == "wamid.loc.evt1.ok"

    # 6. Duplicate webhook delivery of same location message_id is idempotent
    dup1 = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=20.9042,
        longitude=74.7749,
        message_id="wamid.loc.evt1.ok",
        context_message_id=req1_retry_id,
    )
    assert dup1["status"] == "event_confirmed"
    assert dup1["recovered"] is True
    assert dup1["reference_id"] == evt1.reference_id

    # 7. GPS coordinates without name/address confirm evt2
    evt2 = db.query(EventReport).filter(EventReport.reference_id == evt2_res["reference_id"]).one()
    confirm2 = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=20.9123,
        longitude=74.7812,
        message_id="wamid.loc.evt2.ok",
        context_message_id=req2_id,
    )
    assert confirm2["status"] == "event_confirmed"
    assert confirm2["reference_id"] == evt2.reference_id
    db.refresh(evt2)
    assert evt2.status == "confirmed"
    assert evt2.maps_url == "https://www.google.com/maps?q=20.9123,74.7812"

    # 8. Expired pending event transitions to location_expired
    evt3 = EventReport(
        reference_id="EVT-EXPIRED-001",
        source_message_id="wamid.flow.native.expired",
        citizen_id=auth_citizen.user_id,
        whatsapp_citizen_id=auth_citizen.id,
        category="Rally",
        event_date=expected_date,
        event_time="09:00",
        end_time="11:00",
        cleaning_required="Not Required",
        location_address="Pending venue location",
        status="awaiting_location",
        location_request_message_id="wamid.out.expired.req",
        location_expires_at=datetime.now(timezone.utc) - timedelta(minutes=5),
    )
    db.add(evt3)
    db.commit()

    exp_res = WhatsAppService.handle_incoming_message(
        db,
        auth_citizen.phone_number,
        "location",
        latitude=20.9001,
        longitude=74.7701,
        message_id="wamid.loc.expired",
        context_message_id="wamid.out.expired.req",
    )
    assert exp_res["status"] == "event_location_expired"
    db.refresh(evt3)
    assert evt3.status == "location_expired"

    # 9. Unmatched location message with unknown context.id does not confirm any event
    unmatched = WhatsAppService.handle_event_location_submission(
        db,
        auth_citizen,
        latitude=20.9001,
        longitude=74.7701,
        message_id="wamid.loc.unmatched",
        context_message_id="wamid.out.does.not.exist",
    )
    assert unmatched is None


def test_webhook_location_context_id_confirms_event_report(auth_citizen, monkeypatch, future_event_date, db):
    import hashlib
    import hmac
    import json
    from datetime import datetime, timedelta, timezone
    from fastapi.testclient import TestClient
    from server.main import app
    from server.utils.config import config
    from server.models.event_report import EventReport

    expected_date = datetime.strptime(future_event_date, "%d/%m/%Y").date()
    evt = EventReport(
        reference_id="EVT-WH-LOC-001",
        source_message_id="wamid.flow.wh.loc",
        citizen_id=auth_citizen.user_id,
        whatsapp_citizen_id=auth_citizen.id,
        category="Public Gathering",
        event_date=expected_date,
        event_time="17:00",
        end_time="20:00",
        cleaning_required="Before Event",
        location_address="Pending venue location",
        status="awaiting_location",
        location_request_message_id="wamid.req.wh.001",
        location_expires_at=datetime.now(timezone.utc) + timedelta(hours=12),
    )
    db.add(evt)
    db.commit()

    monkeypatch.setattr(config, "META_APP_SECRET", "test-meta-secret")
    body = json.dumps({
        "entry": [{
            "changes": [{
                "value": {
                    "messages": [{
                        "id": "wamid.loc.wh.001",
                        "from": auth_citizen.phone_number,
                        "type": "location",
                        "context": {"id": "wamid.req.wh.001"},
                        "location": {
                            "latitude": 20.9045,
                            "longitude": 74.7755,
                            "name": "Town Hall",
                            "address": "Agra Road, Dhule",
                        },
                    }]
                }
            }]
        }]
    }).encode("utf-8")
    sig = "sha256=" + hmac.new(b"test-meta-secret", body, hashlib.sha256).hexdigest()
    tc = TestClient(app)
    resp = tc.post("/api/whatsapp/webhook", content=body, headers={"X-Hub-Signature-256": sig})
    assert resp.status_code == 200
    assert resp.json()["status"] == "processed"

    db.refresh(evt)
    assert evt.status == "confirmed"
    assert evt.latitude == pytest.approx(20.9045)
    assert evt.longitude == pytest.approx(74.7755)
    assert evt.maps_url == "https://www.google.com/maps?q=20.9045,74.7755"

