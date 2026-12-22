"""Automated tests for direct standalone numeric (1-9) WhatsApp menu routing."""
import json
import uuid
import pytest

from server.database.db import Base, SessionLocal, engine
from server.models.event_report import EventReport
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
        messages.append({"to": to_phone, "text": message_text, "buttons": buttons, "interactive": interactive})
        return {"status": "simulated", "type": "interactive" if interactive else "text"}

    monkeypatch.setattr(WhatsAppService, "send_meta_whatsapp", staticmethod(_capture))
    return messages


@pytest.fixture
def citizen(db):
    run_id = uuid.uuid4().hex[:10]
    phone = f"91{int(run_id, 16) % 10**10:010d}"
    c = WhatsAppCitizen(
        phone_number=phone,
        full_name="Numeric Routing Test Citizen",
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
    db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.phone_number == c.phone_number).delete(synchronize_session=False)
    db.query(WhatsAppCitizen).filter(WhatsAppCitizen.id == c.id).delete(synchronize_session=False)
    db.commit()


@pytest.mark.parametrize(
    ("digit", "expected_status"),
    [
        ("1", "awaiting_photo"),
        ("2", "awaiting_general_complaint_category"),
        ("3", "truck_unavailable"),
        ("4", "event_flow_launched"),
        ("5", "schedule_unavailable"),
        ("6", "wallet_info"),
        ("7", "track_complaints"),
        ("8", "notices_unavailable"),
        ("9", "help"),
    ],
)
def test_direct_numeric_input_1_to_9_without_opening_menu(db, citizen, sent_messages, monkeypatch, digit, expected_status):
    from server.services.gemini_service import GeminiService

    def _fail_if_called(*args, **kwargs):
        raise AssertionError("Gemini NLU must not intercept standalone numeric menu input")

    monkeypatch.setattr(GeminiService, "classify_and_respond", _fail_if_called)

    res = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body=digit)
    assert res["status"] == expected_status
    assert len(sent_messages) == 1

    if digit == "4":
        flow_payload = sent_messages[0]["interactive"]
        assert flow_payload["type"] == "flow"
        assert flow_payload["action"]["parameters"]["flow_id"] == "1766727588136722"


@pytest.mark.parametrize("bad_number", ["0", "10", "99"])
def test_invalid_standalone_numeric_input_shows_valid_1_to_9_range(db, citizen, sent_messages, bad_number):
    res = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body=bad_number)
    assert res["status"] == "menu_presented"
    assert "1 to 9" in res["reply"]
    assert "1-9" in res["reply"]
    assert "4. 🎉 Event Registration" in res["reply"]


def test_menu_command_displays_canonical_nine_options(db, citizen, sent_messages):
    res = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="MENU")
    assert res["status"] == "menu_presented"
    for idx in range(1, 10):
        assert f"{idx}." in res["reply"]
    assert "4. 🎉 Event Registration" in res["reply"]
    assert "5. 🗓️ Collection Schedule" in res["reply"]
    assert "9. ❓ Help & Language" in res["reply"]
    assert "1-9" in res["reply"]


def test_numeric_input_preserves_active_workflows(db, citizen, sent_messages):
    # General Complaint category 5 selects OTHER instead of EcoWallet
    citizen.conversation_state = "GENERAL_COMPLAINT_CATEGORY"
    citizen.pending_complaint_data = json.dumps({"flow": "general_complaint"})
    db.commit()
    res_gc = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="5")
    assert res_gc["status"] == "awaiting_general_complaint_description"
    assert res_gc["category_id"] == "OTHER"

    # AWAITING_PHOTO ignores numeric shortcut as menu redirect
    citizen.conversation_state = "AWAITING_PHOTO"
    citizen.pending_complaint_data = json.dumps({"flow": "waste"})
    db.commit()
    res_photo = WhatsAppService.handle_incoming_message(db, citizen.phone_number, "text", text_body="5")
    assert res_photo["status"] == "awaiting_photo"
    db.refresh(citizen)
    assert citizen.conversation_state == "AWAITING_PHOTO"
