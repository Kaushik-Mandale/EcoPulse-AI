import pytest
import logging
import httpx
from fastapi.testclient import TestClient
from server.main import app
from server.utils.config import config
from server.database.db import SessionLocal
from server.models.user import User
from server.services.whatsapp_service import RetryableWhatsAppError, WhatsAppService
from server.tests.iam_test_helpers import login_admin
from server.utils.security import hash_password

client = TestClient(app)


@pytest.fixture(autouse=True)
def isolate_existing_drivers():
    db = SessionLocal()
    try:
        drivers = db.query(User).filter(User.role == "driver").all()
        original_active_state = {driver.id: driver.is_active for driver in drivers}
        for driver in drivers:
            driver.is_active = False
        db.commit()
        yield
    finally:
        drivers = db.query(User).filter(User.role == "driver").all()
        for driver in drivers:
            if driver.id in original_active_state:
                driver.is_active = original_active_state[driver.id]
        db.commit()
        db.close()


def test_missing_meta_credentials_only_simulate_in_local_or_test(monkeypatch):
    monkeypatch.setattr(config, "WHATSAPP_TOKEN", "")
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "")

    monkeypatch.setattr(config, "ENV", "test")
    assert WhatsAppService.send_meta_whatsapp("15555550123", "test")["status"] == "simulated"

    monkeypatch.setattr(config, "ENV", "production")
    with pytest.raises(RetryableWhatsAppError, match="not configured"):
        WhatsAppService.send_meta_whatsapp("15555550123", "test")


def get_test_admin_token():
    db = SessionLocal()
    try:
        admin = db.query(User).filter(User.email == "admin_test@ecopulse.test").first()
        if admin is None:
            admin = User(
                full_name="Test Administrator",
                email="admin_test@ecopulse.test",
                employee_id="TEST-ADMIN-001",
                role="admin",
                hashed_password=hash_password("Password123!"),
                is_active=True,
                is_verified=True,
                account_status="active",
            )
            db.add(admin)
            db.commit()
            db.refresh(admin)
        response = login_admin(client, admin, "Password123!")
        assert response.status_code == 200, response.text
        return response.json()["access_token"]
    finally:
        db.close()

def test_meta_webhook_verification_handshake():
    # Valid handshake
    res = client.get(
        "/api/whatsapp/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": config.WHATSAPP_VERIFY_TOKEN,
            "hub.challenge": "11582014"
        }
    )
    assert res.status_code == 200
    assert res.text == "11582014"

    # Invalid token handshake
    res_bad = client.get(
        "/api/whatsapp/webhook",
        params={
            "hub.mode": "subscribe",
            "hub.verify_token": "wrong_token_123",
            "hub.challenge": "11582014"
        }
    )
    assert res_bad.status_code == 403

def test_unauthorized_user_prompt():
    import uuid
    unauth_phone = f"9177{uuid.uuid4().int % 100000000:08d}"
    # Ensure this phone starts clean/unauthorized
    # Step 1: First message prompts language selection
    res1 = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": unauth_phone, "message": "Hello", "type": "text"}
    )
    assert res1.status_code == 200
    assert res1.json()["status"] == "awaiting_language"

    # Step 2: Language selected -> unauthorized/not_linked onboarding prompt
    res2 = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": unauth_phone, "message": "LANG_MR", "type": "interactive"}
    )
    assert res2.status_code == 200
    data = res2.json()
    assert data["status"] in ("unauthorized_prompt", "not_linked")
    assert "LINK" in data["reply"] or "ecopulse" in data["reply"].lower()

def test_qr_code_authorization():
    auth_phone = "919988776655"
    res = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": auth_phone, "message": "JOIN SHP-W14-H2045", "type": "text"}
    )
    assert res.status_code == 200
    data = res.json()
    assert data["status"] in ("authorized", "awaiting_language")
    if data["status"] == "awaiting_language":
        res_lang = client.post(
            "/api/whatsapp/simulate-incoming",
            json={"phone": auth_phone, "message": "LANG_MR", "type": "interactive"}
        )
        assert res_lang.status_code == 200
        assert res_lang.json()["status"] == "language_selected"

def test_authorized_dashboard_navigation():
    from server.models.whatsapp_session import WhatsAppCitizen
    test_phone = "919988776655"
    db = SessionLocal()
    try:
        c = db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == test_phone).first()
        if c:
            c.preferred_language = "mr"
            c.is_authorized = True
            c.conversation_state = "IDLE"
            db.commit()
    finally:
        db.close()

    # 1. Track complaints (Option 6 in 9-option menu)
    res_track = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": test_phone, "message": "6", "type": "text"}
    )
    assert res_track.status_code == 200
    assert res_track.json()["status"] == "track_complaints"

    # 2. Eco Wallet (Option 5 in 9-option menu)
    res_wallet = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": test_phone, "message": "5", "type": "text"}
    )
    assert res_wallet.status_code == 200
    assert res_wallet.json()["status"] == "wallet_info"
    wallet_reply = res_wallet.json()["reply"]
    assert "EcoWallet" in wallet_reply or "EcoCoin Wallet" in wallet_reply or "ईको-वॉलेट" in wallet_reply
    assert "unavailable" in wallet_reply.lower() or "उपलब्ध नाहीत" in wallet_reply or "ecocoin wallet" in wallet_reply.lower() or "ईको-वॉलेट" in wallet_reply

    # 3. Live Truck Tracking (Option 3 in 9-option menu)
    res_truck = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": test_phone, "message": "3", "type": "text"}
    )
    assert res_truck.status_code == 200
    assert res_truck.json()["status"] == "truck_unavailable"

def test_photo_and_location_complaint_flow():
    test_phone = "919988776655"

    # Authorize the citizen explicitly in this test so it is self-contained and does not
    # depend on previous tests mutating shared database state.
    res_auth = client.post(
        "/api/whatsapp/simulate-incoming",
        json={
            "phone": test_phone,
            "message": "JOIN SHP-W14-H2045",
            "type": "text"
        }
    )
    assert res_auth.status_code == 200
    if res_auth.json()["status"] == "awaiting_language":
        res_lang = client.post(
            "/api/whatsapp/simulate-incoming",
            json={"phone": test_phone, "message": "LANG_MR", "type": "interactive"}
        )
        assert res_lang.status_code == 200
    else:
        assert res_auth.json()["status"] == "authorized"

    # Step 1: Send Photo
    res_photo = client.post(
        "/api/whatsapp/simulate-incoming",
        json={
            "phone": test_phone,
            "message": "",
            "type": "image",
            "media_url": "r2:complaints/overflow_bin.jpg"
        }
    )
    assert res_photo.status_code == 200
    assert res_photo.json()["status"] == "awaiting_location"

    # Step 2: Send WhatsApp GPS Location Pin
    res_loc = client.post(
        "/api/whatsapp/simulate-incoming",
        json={
            "phone": test_phone,
            "message": "",
            "type": "location",
            "latitude": 21.3487,
            "longitude": 74.8812
        }
    )
    assert res_loc.status_code == 200
    data = res_loc.json()
    assert data["status"] == "complaint_created"
    # Legacy QR ward data is display-only and cannot authorize assignment.
    assert "DHL-2026-W0-" in data["ticket"] or "-W" in data["ticket"]
    assert "+20" in data["reply"] or "coins" in data["reply"].lower() or "गुण" in data["reply"]


@pytest.mark.parametrize("legacy_pending_image", [False, True])
def test_whatsapp_persists_stable_r2_reference_and_confirms_ticket(
    mocked_r2_storage, monkeypatch, legacy_pending_image
):
    import json
    import uuid
    from server.database.db import SessionLocal
    from server.models.whatsapp_session import WhatsAppCitizen

    storage, mock_s3 = mocked_r2_storage
    phone = f"91{int(uuid.uuid4().hex[:10], 16) % 10**10:010d}"
    object_key = f"complaints/wa_{uuid.uuid4().hex}.jpg"
    presigned_url = (
        f"{storage.endpoint_url}/{storage.bucket_name}/{object_key}"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        f"&X-Amz-Credential={'c' * 120}"
        f"&X-Amz-Signature={'s' * 180}"
    )
    stable_reference = f"r2:{object_key}"
    assert len(presigned_url) > 255

    db = SessionLocal()
    citizen = WhatsAppCitizen(
        phone_number=phone,
        full_name="WhatsApp Regression Citizen",
        is_authorized=True,
        preferred_language="en",
        conversation_state="AWAITING_LOCATION" if legacy_pending_image else "IDLE",
        pending_complaint_data=(
            json.dumps({"image_url": presigned_url, "waste_type": "Mixed Municipal Waste"})
            if legacy_pending_image else None
        ),
    )
    db.add(citizen)
    db.commit()
    sent_messages = []

    def capture_outbound_message(
        to_phone, message_text, buttons=None, interactive=None
    ):
        sent_messages.append((to_phone, message_text, buttons, interactive))
        if "DHL-" in message_text:
            verify_db = SessionLocal()
            try:
                assert verify_db.query(Complaint).filter(
                    Complaint.whatsapp_citizen_id == citizen.id
                ).count() == 1
            finally:
                verify_db.close()
        return {"status": "simulated"}

    monkeypatch.setattr(
        WhatsAppService,
        "send_meta_whatsapp",
        staticmethod(capture_outbound_message),
    )

    try:
        if not legacy_pending_image:
            photo_result = WhatsAppService.handle_incoming_message(
                db=db,
                sender_phone=phone,
                message_type="image",
                media_url=presigned_url,
            )
            assert photo_result["status"] == "awaiting_location"
            pending = json.loads(citizen.pending_complaint_data)
            assert pending["image_url"] == stable_reference

        location_result = WhatsAppService.handle_incoming_message(
            db=db,
            sender_phone=phone,
            message_type="location",
            latitude=21.3487,
            longitude=74.8812,
            message_id=f"wamid.stable_ref_{uuid.uuid4().hex}",
        )

        complaint = db.query(Complaint).filter(
            Complaint.whatsapp_citizen_id == citizen.id
        ).one()
        db.refresh(complaint)
        assert location_result["status"] == "complaint_created"
        assert complaint.image_url == stable_reference
        assert Complaint.__table__.c.image_url.type.length == 255
        assert len(complaint.image_url) <= Complaint.__table__.c.image_url.type.length
        assert complaint.tracking_number in location_result["reply"]
        assert location_result["ticket"] == complaint.tracking_number
        assert any(
            location_result["ticket"] in message
            for _, message, _, _ in sent_messages
        )
        mock_s3.generate_presigned_url.assert_not_called()
    finally:
        db.query(Complaint).filter(
            Complaint.whatsapp_citizen_id == citizen.id
        ).delete(synchronize_session=False)
        db.query(WhatsAppCitizen).filter(
            WhatsAppCitizen.id == citizen.id
        ).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_text_followup_while_waiting_for_location_repeats_location_prompt():
    import uuid

    phone = f"91988{uuid.uuid4().int % 1000000000:09d}"
    auth = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": phone, "message": "JOIN SHP-W12-HFOLLOWUP", "type": "text"},
    )
    assert auth.status_code == 200

    photo = client.post(
        "/api/whatsapp/simulate-incoming",
        json={
            "phone": phone,
            "message": "",
            "type": "image",
            "media_url": "r2:complaints/test-followup.jpg",
        },
    )
    assert photo.status_code == 200
    assert photo.json()["status"] == "awaiting_location"

    followup = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": phone, "message": "How do I share my location?", "type": "text"},
    )
    assert followup.status_code == 200
    assert followup.json()["status"] == "awaiting_location"
    assert "Location" in followup.json()["reply"]


@pytest.mark.parametrize(
    ("latitude", "longitude"),
    [(91, 181), (None, None), ("nan", 0), (21.3, None)],
)
def test_invalid_location_does_not_create_complaint_or_use_fallback_coordinates(
    latitude, longitude
):
    import uuid
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.whatsapp_session import WhatsAppCitizen

    phone = f"91989{uuid.uuid4().int % 1000000000:09d}"
    household = f"SHP-W12-H{uuid.uuid4().hex[:8]}"
    auth = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": phone, "message": f"JOIN {household}", "type": "text"},
    )
    assert auth.status_code == 200
    photo = client.post(
        "/api/whatsapp/simulate-incoming",
        json={
            "phone": phone,
            "message": "",
            "type": "image",
            "media_url": "r2:complaints/test-invalid-location.jpg",
        },
    )
    assert photo.status_code == 200

    invalid = client.post(
        "/api/whatsapp/simulate-incoming",
        json={
            "phone": phone,
            "message": "",
            "type": "location",
            "latitude": latitude,
            "longitude": longitude,
        },
    )
    assert invalid.status_code == 200
    assert invalid.json()["status"] == "invalid_location"

    db = SessionLocal()
    try:
        citizen = db.query(WhatsAppCitizen).filter_by(phone_number=phone).one()
        assert citizen.conversation_state == "AWAITING_LOCATION"
        assert citizen.pending_complaint_data
        assert db.query(Complaint).filter(Complaint.description.contains(household)).count() == 0
    finally:
        db.query(WhatsAppCitizen).filter_by(phone_number=phone).delete()
        db.commit()
        db.close()


def test_whatsapp_tracking_only_returns_the_current_household_complaints(monkeypatch):
    import uuid
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.whatsapp_session import WhatsAppCitizen

    run_id = uuid.uuid4().hex[:10]
    phone = f"91{int(run_id, 16) % 10**10:010d}"
    own_ticket = f"SHP-2026-W12-OWN{run_id}"
    other_ticket = f"SHP-2026-W12-OTHER{run_id}"
    sent = []
    monkeypatch.setattr(
        WhatsAppService,
        "send_meta_whatsapp",
        lambda phone, message, *args, **kwargs: sent.append(message),
    )

    db = SessionLocal()
    try:
        citizen = WhatsAppCitizen(
            phone_number=phone,
            household_id=f"SHP-W12-H{run_id}",
            ward="Ward 12",
            is_authorized=True,
            preferred_language="mr",
        )
        other_citizen = WhatsAppCitizen(
            phone_number=f"91{(int(run_id, 16) + 1) % 10**10:010d}",
            household_id=f"SHP-W12-HOTHER{run_id}",
            ward="Ward 12",
            is_authorized=True,
            preferred_language="mr",
        )
        db.add_all([citizen, other_citizen])
        db.flush()
        db.add_all([
            Complaint(
                tracking_number=own_ticket,
                whatsapp_citizen_id=citizen.id,
                ward="Ward 12",
                location_address="Ward 12",
                waste_type="Mixed Waste",
                status="Pending",
            ),
            Complaint(
                tracking_number=other_ticket,
                whatsapp_citizen_id=other_citizen.id,
                ward="Ward 12",
                location_address="Ward 12",
                waste_type="Mixed Waste",
                status="Pending",
            ),
        ])
        db.commit()

        result = WhatsAppService.handle_incoming_message(
            db=db,
            sender_phone=phone,
            message_type="text",
            text_body="6",
        )
        assert result["status"] == "track_complaints"
        assert own_ticket in sent[-1]
        assert other_ticket not in sent[-1]
    finally:
        db.query(Complaint).filter(
            Complaint.tracking_number.in_([own_ticket, other_ticket])
        ).delete(synchronize_session=False)
        db.query(WhatsAppCitizen).filter(
            WhatsAppCitizen.phone_number.in_([
                phone,
                f"91{(int(run_id, 16) + 1) % 10**10:010d}",
            ])
        ).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_outbound_meta_message_uses_cloud_api_and_surfaces_failure_safely(monkeypatch, caplog):
    from server.services.whatsapp_service import RetryableWhatsAppError

    token = "mock-outbound-token-never-log"
    monkeypatch.setattr(config, "WHATSAPP_TOKEN", token)
    monkeypatch.setattr(config, "WHATSAPP_PHONE_NUMBER_ID", "1234567890")

    def successful_post(self, url, headers, json):
        assert url.endswith("/1234567890/messages")
        assert headers["Authorization"] == f"Bearer {token}"
        assert json["messaging_product"] == "whatsapp"
        assert json["to"] == "919876543210"
        return httpx.Response(
            200,
            request=httpx.Request("POST", url),
            json={"messages": [{"id": "wamid.mock-outbound"}]},
        )

    monkeypatch.setattr(httpx.Client, "post", successful_post)
    response = WhatsAppService.send_meta_whatsapp("919876543210", "Test response")
    assert response["messages"][0]["id"] == "wamid.mock-outbound"

    def failed_post(self, url, headers, json):
        return httpx.Response(
            401,
            request=httpx.Request("POST", url),
            json={"error": {"message": token}},
        )

    monkeypatch.setattr(httpx.Client, "post", failed_post)
    with pytest.raises(RetryableWhatsAppError):
        WhatsAppService.send_meta_whatsapp("919876543210", "Test response")
    assert token not in caplog.text


def test_meta_media_metadata_cannot_redirect_bearer_token_to_untrusted_host(monkeypatch):
    token = "mock-media-token"
    monkeypatch.setattr(config, "WHATSAPP_TOKEN", token)
    requested = []

    def fake_get(self, url, headers):
        requested.append((url, headers))
        return httpx.Response(
            200,
            request=httpx.Request("GET", url),
            json={
                "url": "https://attacker.example/collect",
                "mime_type": "image/jpeg",
                "file_size": len(SAMPLE_JPEG),
            },
        )

    monkeypatch.setattr(httpx.Client, "get", fake_get)
    result = WhatsAppService.fetch_and_store_meta_media("test-untrusted-media-id")
    assert result["success"] is False
    assert "Untrusted" in result["error"]
    assert len(requested) == 1
    assert "graph.facebook.com" in requested[0][0]

def test_generate_household_qr():
    admin_token = get_test_admin_token()

    res = client.post(
        "/api/whatsapp/generate-qr",
        json={"ward": 14, "household_number": 2045},
        headers={"Authorization": f"Bearer {admin_token}"}
    )
    assert res.status_code == 200
    data = res.json()
    assert data["household_code"] == "SHP-W14-H2045"
    assert "JOIN SHP-W14-H2045" in data["qr_scan_text"]
    assert "wa.me" in data["whatsapp_direct_link"]

def test_list_whatsapp_citizens_unauthenticated():
    res = client.get("/api/whatsapp/citizens")
    assert res.status_code == 401


def test_list_whatsapp_citizens_authorized_admin():
    admin_token = get_test_admin_token()
    admin_headers = {"Authorization": f"Bearer {admin_token}"}

    res = client.get("/api/whatsapp/citizens", headers=admin_headers)
    assert res.status_code == 200
    citizens = res.json()
    assert isinstance(citizens, list)
    assert any(c["household_id"] == "SHP-W14-H2045" for c in citizens)


# -----------------------------------------------------------------
# Task 1 & 7: Meta Webhook HMAC Signature Verification Tests
# -----------------------------------------------------------------

import hmac
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from server.database.db import SessionLocal
from server.models.whatsapp_session import WhatsAppProcessedMessage


def _calc_sig(secret: str, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def _make_meta_payload(msg_id: str, sender: str, text: str = "Hello") -> dict:
    return {
        "object": "whatsapp_business_account",
        "entry": [
            {
                "id": "104829104829104",
                "changes": [
                    {
                        "value": {
                            "messaging_product": "whatsapp",
                            "metadata": {
                                "display_phone_number": "15550234567",
                                "phone_number_id": "104829104829104"
                            },
                            "messages": [
                                {
                                    "from": sender,
                                    "id": msg_id,
                                    "timestamp": "1710000000",
                                    "type": "text",
                                    "text": {"body": text}
                                }
                            ]
                        },
                        "field": "messages"
                    }
                ]
            }
        ]
    }


def test_meta_webhook_signature_valid():
    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "super_secure_meta_app_secret_123"
    try:
        payload = _make_meta_payload("wamid.test_sig_001", "919876543210", "Hello")
        raw_body = json.dumps(payload).encode("utf-8")
        sig = _calc_sig(config.META_APP_SECRET, raw_body)

        res = client.post(
            "/api/whatsapp/webhook",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": sig
            }
        )
        assert res.status_code == 200
        assert res.json()["status"] == "processed"
    finally:
        config.META_APP_SECRET = orig_secret


def test_meta_webhook_signature_invalid():
    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "super_secure_meta_app_secret_123"
    try:
        payload = _make_meta_payload("wamid.test_sig_002", "919876543210", "Hello")
        raw_body = json.dumps(payload).encode("utf-8")

        res = client.post(
            "/api/whatsapp/webhook",
            content=raw_body,
            headers={
                "Content-Type": "application/json",
                "X-Hub-Signature-256": "sha256=invalid_bogus_signature_hash_hex"
            }
        )
        assert res.status_code == 403
        assert "Invalid signature" in res.json()["detail"]
    finally:
        config.META_APP_SECRET = orig_secret


def test_meta_webhook_signature_missing():
    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "super_secure_meta_app_secret_123"
    try:
        payload = _make_meta_payload("wamid.test_sig_003", "919876543210", "Hello")
        raw_body = json.dumps(payload).encode("utf-8")

        res = client.post(
            "/api/whatsapp/webhook",
            content=raw_body,
            headers={"Content-Type": "application/json"}
        )
        assert res.status_code == 403
        assert "Missing" in res.json()["detail"]
    finally:
        config.META_APP_SECRET = orig_secret


# -----------------------------------------------------------------
# Task 3 & 7: Message Idempotency & Deduplication Tests
# -----------------------------------------------------------------

def test_message_idempotency_first_and_duplicate():
    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "test_idempotency_secret"
    try:
        msg_id = "wamid.idempotency_test_first_001"
        sender = "919988776655"
        payload = _make_meta_payload(msg_id, sender, "3")
        raw_body = json.dumps(payload).encode("utf-8")
        sig = _calc_sig(config.META_APP_SECRET, raw_body)
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": sig}

        # First delivery: processed
        res1 = client.post("/api/whatsapp/webhook", content=raw_body, headers=headers)
        assert res1.status_code == 200
        assert res1.json()["status"] == "processed"

        # Verify DB records processed message
        db = SessionLocal()
        try:
            record = db.query(WhatsAppProcessedMessage).filter(
                WhatsAppProcessedMessage.message_id == msg_id
            ).first()
            assert record is not None
            assert record.phone_number == sender
        finally:
            db.close()

        # Second delivery (replay / retry): should be ignored cleanly with 200
        res2 = client.post("/api/whatsapp/webhook", content=raw_body, headers=headers)
        assert res2.status_code == 200
        assert res2.json()["status"] == "processed"
    finally:
        config.META_APP_SECRET = orig_secret


def test_message_idempotency_concurrent():
    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "concurrent_secret"
    try:
        msg_id = "wamid.concurrent_test_batch_001"
        sender = "919988776655"
        payload = _make_meta_payload(msg_id, sender, "1")
        raw_body = json.dumps(payload).encode("utf-8")
        sig = _calc_sig(config.META_APP_SECRET, raw_body)
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": sig}

        def _send():
            return client.post("/api/whatsapp/webhook", content=raw_body, headers=headers)

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(_send) for _ in range(4)]
            results = [f.result() for f in futures]

        for r in results:
            assert r.status_code == 200

        # Verify exactly one record exists in DB for this message_id
        db = SessionLocal()
        try:
            count = db.query(WhatsAppProcessedMessage).filter(
                WhatsAppProcessedMessage.message_id == msg_id
            ).count()
            assert count == 1
        finally:
            db.close()
    finally:
        config.META_APP_SECRET = orig_secret


# -----------------------------------------------------------------
# Task 5 & 7: Simulator Environment Protection Tests
# -----------------------------------------------------------------

def test_simulator_environment_protection():
    orig_env = config.ENV

    # 1. Development: works
    config.ENV = "development"
    res_dev = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": "919988776655", "message": "1", "type": "text"}
    )
    assert res_dev.status_code == 200

    # 2. Production: rejected
    config.ENV = "production"
    res_prod = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": "919988776655", "message": "1", "type": "text"}
    )
    assert res_prod.status_code == 403
    assert "disabled in production" in res_prod.json()["detail"]

    # Reset
    config.ENV = orig_env


@pytest.mark.parametrize(
    ("env_name", "env_value"),
    [
        ("ENV", "production"),
        ("ENV", "Production"),
        ("ENV", "pRoDuCtIoN"),
        ("ENV", "  PrOdUcTiOn  "),
        ("ENVIRONMENT", " PrOdUcTiOn "),
    ],
)
def test_simulator_remains_disabled_for_normalized_production_environment(
    monkeypatch, env_name, env_value
):
    from server.utils.config import Config

    monkeypatch.delenv("ENV", raising=False)
    monkeypatch.delenv("ENVIRONMENT", raising=False)
    monkeypatch.setenv(env_name, env_value)
    monkeypatch.setenv("WHATSAPP_SIMULATOR_ENABLED", "true")

    normalized_config = Config()
    assert normalized_config.ENV == "production"
    monkeypatch.setattr(config, "ENV", normalized_config.ENV)

    response = client.post(
        "/api/whatsapp/simulate-incoming",
        json={"phone": "919988776655", "message": "1", "type": "text"},
    )

    assert response.status_code == 403
    assert "disabled in production" in response.json()["detail"]


# =================================================================
# Job 1B: Real WhatsApp Media Pipeline Tests (A through Q)
# =================================================================

import os
from unittest.mock import MagicMock, patch
from server.services.whatsapp_service import WhatsAppService, validate_image_content, MediaValidationError
from server.services.media_storage import R2MediaStorage, set_media_storage
from server.models.complaint import Complaint
from server.models.whatsapp_session import WhatsAppCitizen as _WhatsAppCitizenModel

# Alias for Job 1B tests (WhatsAppCitizen already imported via server.models.whatsapp_session above)
_Citizen1B = _WhatsAppCitizenModel


SAMPLE_JPEG = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00" + b"\x11" * 200
SAMPLE_PNG = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x10\x00\x00\x00\x10\x08\x06\x00\x00\x00" + b"\x22" * 200
SAMPLE_WEBP = b"RIFF\x30\x00\x00\x00WEBPVP8 \x24\x00\x00\x00" + b"\x33" * 200


@pytest.fixture
def mocked_r2_storage():
    mock_s3 = MagicMock()
    storage = R2MediaStorage(
        account_id="mock-account",
        bucket_name="ecopulse-media",
        access_key_id="mock-key",
        secret_access_key="mock-secret",
        s3_client=mock_s3,
    )
    set_media_storage(storage)
    yield storage, mock_s3
    set_media_storage(None)


def _mock_meta_get(mock_media_id: str, content: bytes, mime_type: str = "image/jpeg", meta_status: int = 200, bin_status: int = 200):
    cdn_path = f"/mock_media_cdn/{mock_media_id}"

    def fake_get(url, **kwargs):
        req = httpx.Request("GET", url)
        # Check CDN (binary download) URL FIRST to avoid matching media_id inside CDN path
        if "lookaside.fbsbx.com" in url:
            if bin_status != 200:
                return httpx.Response(bin_status, request=req, content=b"Download error")
            return httpx.Response(200, request=req, content=content)
        # Then check Meta Graph API metadata URL
        elif f"/{mock_media_id}" in url:
            if meta_status != 200:
                return httpx.Response(meta_status, request=req, json={"error": {"message": "Meta Error"}})
            return httpx.Response(200, request=req, json={
                "url": f"https://lookaside.fbsbx.com{cdn_path}",
                "mime_type": mime_type,
                "file_size": len(content),
                "id": mock_media_id
            })
        return httpx.Response(404, request=req)
    return fake_get


def test_media_validation_accepted_formats():
    # C. JPEG accepted
    mime_jpg, ext_jpg = validate_image_content(SAMPLE_JPEG, declared_mime_type="image/jpeg")
    assert mime_jpg == "image/jpeg"
    assert ext_jpg == ".jpg"

    # D. PNG accepted
    mime_png, ext_png = validate_image_content(SAMPLE_PNG, declared_mime_type="image/png")
    assert mime_png == "image/png"
    assert ext_png == ".png"

    # E. WebP accepted
    mime_webp, ext_webp = validate_image_content(SAMPLE_WEBP, declared_mime_type="image/webp")
    assert mime_webp == "image/webp"
    assert ext_webp == ".webp"


def test_media_validation_rejected_unsupported_formats():
    # F. Unsupported MIME rejected (PDF binary)
    pdf_bytes = b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n" + b"\x00" * 100
    with pytest.raises(MediaValidationError, match="Unsupported image format"):
        validate_image_content(pdf_bytes, declared_mime_type="application/pdf")

    # Unsupported declared MIME
    with pytest.raises(MediaValidationError, match="not an allowed image format"):
        validate_image_content(SAMPLE_JPEG, declared_mime_type="image/gif")

    # Mismatched declared MIME vs content
    with pytest.raises(MediaValidationError, match="does not match declared"):
        validate_image_content(SAMPLE_JPEG, declared_mime_type="image/png")


def test_media_validation_oversized_rejected():
    # G. Oversized image rejected
    oversized = b"\xff\xd8\xff" + b"\x00" * (10 * 1024 * 1024 + 10)
    with pytest.raises(MediaValidationError, match="exceeds maximum limit"):
        validate_image_content(oversized, max_size=10 * 1024 * 1024)


def test_media_validation_invalid_corrupted_rejected():
    # H. Invalid / corrupted / truncated binary rejected
    with pytest.raises(MediaValidationError, match="Empty"):
        validate_image_content(b"")

    with pytest.raises(MediaValidationError, match="Corrupted or truncated"):
        validate_image_content(b"\xff\xd8")


def test_meta_media_pipeline_jpeg_success(mocked_r2_storage):
    # A. Metadata retrieval, B. Binary download, C. JPEG, J. R2 persistence
    orig_token = config.WHATSAPP_TOKEN
    config.WHATSAPP_TOKEN = "test_meta_token_val_1"
    media_id = "test_media_wamid_jpeg_100"
    try:
        with patch.object(httpx.Client, "get", side_effect=_mock_meta_get(media_id, SAMPLE_JPEG, "image/jpeg")):
            res = WhatsAppService.fetch_and_store_meta_media(media_id)
            assert res["success"] is True
            assert res["mime_type"] == "image/jpeg"
            assert res["media_id"] == media_id
            assert res["file_size"] == len(SAMPLE_JPEG)
            assert res["storage_ref"].startswith("r2:complaints/wa_")
            assert res["storage_ref"].endswith(".jpg")
            assert mocked_r2_storage[1].put_object.call_args.kwargs["Body"] == SAMPLE_JPEG
    finally:
        config.WHATSAPP_TOKEN = orig_token


def test_meta_media_pipeline_stores_r2_object_reference(monkeypatch):
    mock_s3 = MagicMock()
    r2_storage = R2MediaStorage(
        account_id="mock-account",
        bucket_name="ecopulse-media",
        access_key_id="mock-key",
        secret_access_key="mock-secret",
        s3_client=mock_s3,
    )
    set_media_storage(r2_storage)
    monkeypatch.setattr(config, "WHATSAPP_TOKEN", "test_meta_token_r2")
    media_id = "test_media_wamid_r2"

    try:
        with patch.object(httpx.Client, "get", side_effect=_mock_meta_get(media_id, SAMPLE_JPEG, "image/jpeg")):
            res = WhatsAppService.fetch_and_store_meta_media(media_id)

        assert res["success"] is True
        assert res["storage_ref"].startswith("r2:complaints/wa_")
        assert res["storage_ref"].endswith(".jpg")
        assert mock_s3.put_object.called
        call_kwargs = mock_s3.put_object.call_args.kwargs
        assert call_kwargs["Bucket"] == "ecopulse-media"
        assert call_kwargs["ContentType"] == "image/jpeg"
        assert call_kwargs["Body"] == SAMPLE_JPEG
        assert not mock_s3.generate_presigned_url.called
    finally:
        set_media_storage(None)


def test_meta_media_pipeline_png_and_webp_success(mocked_r2_storage):
    # D. PNG accepted, E. WebP accepted
    orig_token = config.WHATSAPP_TOKEN
    config.WHATSAPP_TOKEN = "test_meta_token_val_2"
    try:
        # PNG
        media_png = "test_media_png_200"
        with patch.object(httpx.Client, "get", side_effect=_mock_meta_get(media_png, SAMPLE_PNG, "image/png")):
            res_png = WhatsAppService.fetch_and_store_meta_media(media_png)
            assert res_png["success"] is True
            assert res_png["mime_type"] == "image/png"
            assert res_png["storage_ref"].startswith("r2:complaints/wa_")
            assert res_png["storage_ref"].endswith(".png")

        # WebP
        media_webp = "test_media_webp_300"
        with patch.object(httpx.Client, "get", side_effect=_mock_meta_get(media_webp, SAMPLE_WEBP, "image/webp")):
            res_webp = WhatsAppService.fetch_and_store_meta_media(media_webp)
            assert res_webp["success"] is True
            assert res_webp["mime_type"] == "image/webp"
            assert res_webp["storage_ref"].startswith("r2:complaints/wa_")
            assert res_webp["storage_ref"].endswith(".webp")
        assert mocked_r2_storage[1].put_object.call_count == 2
    finally:
        config.WHATSAPP_TOKEN = orig_token


def test_meta_media_pipeline_failures_handled_safely():
    # I. Meta API failure handled safely
    orig_token = config.WHATSAPP_TOKEN
    config.WHATSAPP_TOKEN = "test_meta_token_val_3"
    try:
        # 1. Meta 404 metadata
        with patch.object(httpx.Client, "get", side_effect=_mock_meta_get("fail_404", SAMPLE_JPEG, meta_status=404)):
            res_404 = WhatsAppService.fetch_and_store_meta_media("fail_404")
            assert res_404["success"] is False
            assert "404" in res_404["error"]

        # 2. Meta 500 binary download
        with patch.object(httpx.Client, "get", side_effect=_mock_meta_get("fail_500", SAMPLE_JPEG, bin_status=500)):
            res_500 = WhatsAppService.fetch_and_store_meta_media("fail_500")
            assert res_500["success"] is False
            assert "500" in res_500["error"]

        # 3. Timeout
        with patch.object(httpx.Client, "get", side_effect=httpx.TimeoutException("Read timeout")):
            res_to = WhatsAppService.fetch_and_store_meta_media("fail_timeout")
            assert res_to["success"] is False
            assert "timed out" in res_to["error"]

        # 4. Meta returns corrupted binary
        with patch.object(httpx.Client, "get", side_effect=_mock_meta_get("fail_corrupt", b"\x00\x01\x02")):
            res_corrupt = WhatsAppService.fetch_and_store_meta_media("fail_corrupt")
            assert res_corrupt["success"] is False
            assert "Corrupted or truncated" in res_corrupt["error"]
    finally:
        config.WHATSAPP_TOKEN = orig_token


def test_meta_webhook_image_to_location_real_pipeline(monkeypatch, mocked_r2_storage):
    # K. Pending complaint data contains real stored image reference
    # L. Location message creates complaint using stored image reference
    # M. Unsplash fallback is NOT used
    import uuid
    from server.models.whatsapp_session import WhatsAppProcessedMessage as _WPM
    orig_secret = config.META_APP_SECRET
    orig_token = config.WHATSAPP_TOKEN
    config.META_APP_SECRET = "dummy-meta-app-secret-for-tests"
    config.WHATSAPP_TOKEN = "dummy-whatsapp-token-for-tests"
    outbound_messages = []
    monkeypatch.setattr(
        WhatsAppService,
        "send_meta_whatsapp",
        lambda phone, message, *args, **kwargs: (
            outbound_messages.append((phone, message)) or {"status": "simulated"}
        ),
    )
    # Use unique message IDs per test run to avoid idempotency false-positives
    run_id = uuid.uuid4().hex[:12]
    media_id = f"wamid_real_pipeline_media_{run_id}"
    sender = f"91{int(run_id, 16) % 10**10:010d}"
    img_msg_id = f"wamid.img_event_{run_id}"
    loc_msg_id = f"wamid.loc_event_{run_id}"
    created_complaint_id = None

    try:
        # -- Setup: Pre-create & authorize the citizen in DB --
        from server.database.db import SessionLocal as _SessionLocal
        _setup_db = _SessionLocal()
        try:
            _setup_db.add(_WhatsAppCitizenModel(
                phone_number=sender,
                full_name="Test Citizen Real Pipeline",
                ward="Ward 99",
                household_id=f"SHP-W99-H{run_id}",
                is_authorized=True,
                conversation_state="IDLE",
            ))
            _setup_db.commit()
        finally:
            _setup_db.close()

        # Step 1: Send Image via official Meta Webhook event format
        image_payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "104829104829104",
                    "changes": [
                        {
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {"display_phone_number": "15550234567", "phone_number_id": "104829104829104"},
                                "messages": [
                                    {
                                        "from": sender,
                                        "id": img_msg_id,
                                        "timestamp": "1710000000",
                                        "type": "image",
                                        "image": {
                                            "id": media_id,
                                            "mime_type": "image/jpeg",
                                            "sha256": "abc123mock"
                                        }
                                    }
                                ]
                            },
                            "field": "messages"
                        }
                    ]
                }
            ]
        }
        raw_body_img = json.dumps(image_payload).encode("utf-8")
        sig_img = _calc_sig(config.META_APP_SECRET, raw_body_img)

        with patch.object(httpx.Client, "get", side_effect=_mock_meta_get(media_id, SAMPLE_JPEG, "image/jpeg")):
            res_img = client.post(
                "/api/whatsapp/webhook",
                content=raw_body_img,
                headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig_img}
            )
            assert res_img.status_code == 200

        # Check DB citizen pending data (K)
        db = SessionLocal()
        try:
            citizen = db.query(_WhatsAppCitizenModel).filter(_WhatsAppCitizenModel.phone_number == sender).first()
            assert citizen.conversation_state == "AWAITING_LOCATION"
            pending = json.loads(citizen.pending_complaint_data)
            stored_url = pending["image_url"]
            assert stored_url.startswith("r2:complaints/wa_")
            assert "unsplash.com" not in stored_url
            assert pending["media_id"] == media_id
            assert pending["mime_type"] == "image/jpeg"
            assert outbound_messages[-1][0] == sender
            assert "Location" in outbound_messages[-1][1]

            assert mocked_r2_storage[1].put_object.called
        finally:
            db.close()

        # Step 2: Send Location Pin via official Meta Webhook
        loc_payload = {
            "object": "whatsapp_business_account",
            "entry": [
                {
                    "id": "104829104829104",
                    "changes": [
                        {
                            "value": {
                                "messaging_product": "whatsapp",
                                "metadata": {"display_phone_number": "15550234567", "phone_number_id": "104829104829104"},
                                "messages": [
                                    {
                                        "from": sender,
                                        "id": loc_msg_id,
                                        "timestamp": "1710000001",
                                        "type": "location",
                                        "location": {
                                            "latitude": 21.3487,
                                            "longitude": 74.8812
                                        }
                                    }
                                ]
                            },
                            "field": "messages"
                        }
                    ]
                }
            ]
        }
        raw_body_loc = json.dumps(loc_payload).encode("utf-8")
        sig_loc = _calc_sig(config.META_APP_SECRET, raw_body_loc)

        res_loc = client.post(
            "/api/whatsapp/webhook",
            content=raw_body_loc,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig_loc}
        )
        assert res_loc.status_code == 200

        # Check Complaint created in DB (L, M)
        db = SessionLocal()
        try:
            complaint = db.query(Complaint).filter(
                Complaint.whatsapp_citizen_id == citizen.id
            ).one()
            created_complaint_id = complaint.id
            assert complaint is not None
            assert complaint.image_url == stored_url
            assert complaint.image_url.startswith("r2:")
            assert len(complaint.image_url) <= Complaint.__table__.c.image_url.type.length
            assert "unsplash" not in complaint.image_url
            assert complaint.latitude == 21.3487
            assert complaint.longitude == 74.8812
            assert complaint.citizen_id is None
            assert complaint.created_at is not None
            assert complaint.status == "Pending"
            assert complaint.tracking_number in outbound_messages[-1][1]
            assert not mocked_r2_storage[1].generate_presigned_url.called
        finally:
            db.close()

    finally:
        config.META_APP_SECRET = orig_secret
        config.WHATSAPP_TOKEN = orig_token
        # Cleanup: remove test citizen and processed message records to avoid pollution
        _cleanup_db = SessionLocal()
        try:
            if created_complaint_id:
                from server.models.task import DriverTask
                _cleanup_db.query(DriverTask).filter(
                    DriverTask.complaint_id == created_complaint_id
                ).delete(synchronize_session=False)
                _cleanup_db.query(Complaint).filter(
                    Complaint.id == created_complaint_id
                ).delete(synchronize_session=False)
            _cleanup_db.query(_WhatsAppCitizenModel).filter(
                _WhatsAppCitizenModel.phone_number == sender
            ).delete()
            _cleanup_db.query(_WPM).filter(
                _WPM.message_id.in_([img_msg_id, loc_msg_id])
            ).delete(synchronize_session=False)
            _cleanup_db.commit()
        finally:
            _cleanup_db.close()


def test_meta_location_webhook_normalizes_presigned_pending_image_before_complaint(
    monkeypatch, mocked_r2_storage
):
    import json
    import uuid
    from server.database.db import SessionLocal
    from server.models.task import DriverTask
    from server.models.whatsapp_session import (
        WhatsAppCitizen as WhatsAppCitizenModel,
        WhatsAppProcessedMessage,
    )
    from server.services import whatsapp_service as whatsapp_service_module

    storage, mock_s3 = mocked_r2_storage
    run_id = uuid.uuid4().hex[:12]
    sender = f"91{int(run_id, 16) % 10**10:010d}"
    message_id = f"wamid.legacy_r2_location_{run_id}"
    object_key = f"complaints/wa_{run_id}.jpg"
    stable_reference = f"r2:{object_key}"
    presigned_url = (
        f"{storage.endpoint_url}/{storage.bucket_name}/{object_key}"
        "?X-Amz-Algorithm=AWS4-HMAC-SHA256"
        f"&X-Amz-Credential={'test-only-credential-' * 8}"
        "&X-Amz-Expires=3600"
        f"&X-Amz-Signature={'test-only-signature-' * 8}"
    )
    assert len(presigned_url) > Complaint.__table__.c.image_url.type.length

    secret = "test-only-meta-webhook-secret"
    monkeypatch.setattr(config, "META_APP_SECRET", secret)
    monkeypatch.setattr(
        whatsapp_service_module,
        "normalize_presigned_r2_url",
        lambda reference: reference,
    )

    model_image_urls = []
    original_complaint_init = Complaint.__init__

    def capture_complaint_image(self, *args, **kwargs):
        if "image_url" in kwargs:
            model_image_urls.append(kwargs["image_url"])
        original_complaint_init(self, *args, **kwargs)

    monkeypatch.setattr(Complaint, "__init__", capture_complaint_image)

    db = SessionLocal()
    citizen = WhatsAppCitizenModel(
        phone_number=sender,
        is_authorized=True,
        conversation_state="AWAITING_LOCATION",
        pending_complaint_data=json.dumps({
            "image_url": presigned_url,
            "waste_type": "Mixed Municipal Waste",
        }),
    )
    db.add(citizen)
    db.commit()
    citizen_id = citizen.id
    db.close()

    outbound_messages = []
    persisted_image_urls = []

    def capture_confirmation(_to_phone, message, *_args, **_kwargs):
        outbound_messages.append(message)
        if "DHL-" in message:
            verify_db = SessionLocal()
            try:
                complaint = verify_db.query(Complaint).filter(
                    Complaint.whatsapp_citizen_id == citizen_id
                ).one()
                persisted_image_urls.append(complaint.image_url)
            finally:
                verify_db.close()
        return {"status": "simulated"}

    monkeypatch.setattr(
        WhatsAppService,
        "send_meta_whatsapp",
        staticmethod(capture_confirmation),
    )

    payload = {
        "object": "whatsapp_business_account",
        "entry": [{
            "id": "test-business-account",
            "changes": [{
                "value": {
                    "messaging_product": "whatsapp",
                    "metadata": {
                        "display_phone_number": "15550234567",
                        "phone_number_id": "test-phone-number",
                    },
                    "messages": [{
                        "from": sender,
                        "id": message_id,
                        "timestamp": "1710000300",
                        "type": "location",
                        "location": {
                            "latitude": 21.3487,
                            "longitude": 74.8812,
                        },
                    }],
                },
                "field": "messages",
            }],
        }],
    }
    raw_body = json.dumps(payload).encode("utf-8")
    response = client.post(
        "/api/whatsapp/webhook",
        content=raw_body,
        headers={
            "Content-Type": "application/json",
            "X-Hub-Signature-256": _calc_sig(secret, raw_body),
        },
    )

    try:
        cleanup_db = SessionLocal()
        assert response.status_code == 200
        complaint = cleanup_db.query(Complaint).filter(
            Complaint.whatsapp_citizen_id == citizen_id
        ).one()
        if complaint.image_url != stable_reference:
            pytest.fail("Complaint persisted a presigned or non-stable image URL")
        if persisted_image_urls != [stable_reference]:
            pytest.fail("Ticket confirmation preceded stable image persistence")
        assert len(complaint.image_url) <= Complaint.__table__.c.image_url.type.length
        if len(model_image_urls) != 1:
            pytest.fail("Expected exactly one Complaint model construction")
        if model_image_urls[0] != stable_reference:
            pytest.fail("A presigned URL reached the Complaint model")
        assert "X-Amz-Signature" not in model_image_urls[0]
        assert outbound_messages and complaint.tracking_number in outbound_messages[-1]
        mock_s3.generate_presigned_url.assert_not_called()
    finally:
        cleanup_db = SessionLocal()
        try:
            complaint_ids = [
                complaint_id
                for (complaint_id,) in cleanup_db.query(Complaint.id).filter(
                    Complaint.whatsapp_citizen_id == citizen_id
                ).all()
            ]
            if complaint_ids:
                cleanup_db.query(DriverTask).filter(
                    DriverTask.complaint_id.in_(complaint_ids)
                ).delete(synchronize_session=False)
            cleanup_db.query(Complaint).filter(
                Complaint.whatsapp_citizen_id == citizen_id
            ).delete(synchronize_session=False)
            cleanup_db.query(WhatsAppProcessedMessage).filter(
                WhatsAppProcessedMessage.message_id == message_id
            ).delete(synchronize_session=False)
            cleanup_db.query(WhatsAppCitizenModel).filter(
                WhatsAppCitizenModel.id == citizen_id
            ).delete(synchronize_session=False)
            cleanup_db.commit()
        finally:
            cleanup_db.close()


def test_meta_media_token_never_logged_or_exposed(caplog, mocked_r2_storage):
    # N. No WhatsApp token appears in logs/errors/responses
    orig_token = config.WHATSAPP_TOKEN
    secret_token_str = "SUPER_SECRET_TOKEN_NEVER_LOG_99999"
    config.WHATSAPP_TOKEN = secret_token_str
    media_id = "test_media_token_privacy_001"

    try:
        with caplog.at_level(logging.DEBUG):
            # 1. Success flow
            with patch.object(httpx.Client, "get", side_effect=_mock_meta_get(media_id, SAMPLE_JPEG)):
                res_ok = WhatsAppService.fetch_and_store_meta_media(media_id)
                assert res_ok["success"] is True

            # 2. Failure flow
            with patch.object(httpx.Client, "get", side_effect=_mock_meta_get("fail_token_test", SAMPLE_JPEG, meta_status=401)):
                res_err = WhatsAppService.fetch_and_store_meta_media("fail_token_test")
                assert res_err["success"] is False

        # Verify secret token is NEVER present in logged output
        assert secret_token_str not in caplog.text
        # Verify secret token is NEVER in returned dict
        assert secret_token_str not in json.dumps(res_ok)
        assert secret_token_str not in json.dumps(res_err)

    finally:
        config.WHATSAPP_TOKEN = orig_token


# -----------------------------------------------------------------
# Job 1C: Dynamic Driver Assignment and WhatsApp Citizen Identity
# -----------------------------------------------------------------

def test_whatsapp_citizen_unambiguous_phone_match():
    # 1. WhatsApp citizen with an unambiguous existing phone-number match
    # 4. Complaint creation with the correct citizen association
    import random
    from uuid import uuid4
    from server.database.db import SessionLocal
    from server.models.user import User
    from server.models.complaint import Complaint
    from server.models.whatsapp_session import WhatsAppCitizen

    run_id = uuid4().hex[:8]
    test_phone = f"91987{random.randint(1000000, 9999999)}"
    test_email = f"citizen_{run_id}@cityswap.io"

    db = SessionLocal()
    created_user_id = None
    try:
        test_user = User(
            full_name=f"Verified Citizen {run_id}",
            email=test_email,
            phone=test_phone,
            role="citizen",
            hashed_password="dummy",
            ward="Ward 12",
            eco_coins=100
        )
        db.add(test_user)
        db.commit()
        db.refresh(test_user)
        created_user_id = test_user.id

        w_citizen = WhatsAppCitizen(
            phone_number=test_phone,
            full_name="WhatsApp Reporter",
            ward="Ward 12",
            household_id="SHP-W12-H1042",
            is_authorized=True,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/test.jpg", "waste_type": "Mixed Waste"})
        )
        db.add(w_citizen)
        db.commit()

        res = client.post(
            "/api/whatsapp/simulate-incoming",
            json={
                "phone": test_phone,
                "message": "",
                "type": "location",
                "latitude": 21.3487,
                "longitude": 74.8812
            }
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "complaint_created"

        complaint = db.query(Complaint).filter(Complaint.tracking_number == data["ticket"]).first()
        assert complaint is not None
        assert complaint.citizen_id == created_user_id

        db.refresh(test_user)
        assert test_user.eco_coins == 100

    finally:
        from server.models.task import DriverTask as _DT1
        if created_user_id:
            # Delete associated DriverTasks before deleting Complaints (avoids orphaned tasks
            # that cause SQLite to reuse complaint IDs in subsequent tests).
            complaints_to_delete = db.query(Complaint).filter(
                Complaint.citizen_id == created_user_id
            ).all()
            for c in complaints_to_delete:
                db.query(_DT1).filter(_DT1.complaint_id == c.id).delete()
            db.query(Complaint).filter(Complaint.citizen_id == created_user_id).delete()
            db.query(User).filter(User.id == created_user_id).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == test_phone).delete()
        db.commit()
        db.close()


def test_whatsapp_sender_no_matching_citizen_account():
    # 2. WhatsApp sender with no matching citizen account (guest-citizen flow)
    import random
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.whatsapp_session import WhatsAppCitizen

    test_phone = f"91986{random.randint(1000000, 9999999)}"
    db = SessionLocal()
    ticket_created = None
    try:
        w_citizen = WhatsAppCitizen(
            phone_number=test_phone,
            full_name="Guest Resident",
            ward="Ward 12",
            household_id="SHP-W12-H9999",
            is_authorized=True,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/test_guest.jpg", "waste_type": "Plastic Waste"})
        )
        db.add(w_citizen)
        db.commit()

        res = client.post(
            "/api/whatsapp/simulate-incoming",
            json={
                "phone": test_phone,
                "message": "",
                "type": "location",
                "latitude": 21.3487,
                "longitude": 74.8812
            }
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "complaint_created"
        ticket_created = data["ticket"]

        complaint = db.query(Complaint).filter(Complaint.tracking_number == ticket_created).first()
        assert complaint is not None
        assert complaint.citizen_id is None

    finally:
        from server.models.task import DriverTask as _DT2
        if ticket_created:
            c_to_del = db.query(Complaint).filter(
                Complaint.tracking_number == ticket_created
            ).first()
            if c_to_del:
                db.query(_DT2).filter(_DT2.complaint_id == c_to_del.id).delete()
            db.query(Complaint).filter(Complaint.tracking_number == ticket_created).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == test_phone).delete()
        db.commit()
        db.close()


def test_whatsapp_sender_ambiguous_duplicate_phone_matches():
    # 3. Ambiguous or duplicate phone-number matches safely handled
    import random
    from uuid import uuid4
    from server.database.db import SessionLocal
    from server.models.user import User
    from server.models.complaint import Complaint
    from server.models.whatsapp_session import WhatsAppCitizen

    run_id = uuid4().hex[:8]
    test_phone = f"91985{random.randint(1000000, 9999999)}"
    user_ids = []
    db = SessionLocal()
    ticket_created = None
    try:
        u1 = User(full_name=f"Dupe 1 {run_id}", email=f"dupe1_{run_id}@cityswap.io", phone=test_phone, role="citizen", hashed_password="dummy")
        u2 = User(full_name=f"Dupe 2 {run_id}", email=f"dupe2_{run_id}@cityswap.io", phone=test_phone[2:], role="citizen", hashed_password="dummy")
        db.add_all([u1, u2])
        db.commit()
        db.refresh(u1)
        db.refresh(u2)
        user_ids = [u1.id, u2.id]

        w_citizen = WhatsAppCitizen(
            phone_number=test_phone,
            full_name="Ambiguous Reporter",
            ward="Ward 12",
            household_id="SHP-W12-H1111",
            is_authorized=True,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/ambig.jpg", "waste_type": "Mixed Waste"})
        )
        db.add(w_citizen)
        db.commit()

        res = client.post(
            "/api/whatsapp/simulate-incoming",
            json={
                "phone": test_phone,
                "message": "",
                "type": "location",
                "latitude": 21.3487,
                "longitude": 74.8812
            }
        )
        assert res.status_code == 200
        data = res.json()
        assert data["status"] == "complaint_created"
        ticket_created = data["ticket"]

        complaint = db.query(Complaint).filter(Complaint.tracking_number == ticket_created).first()
        assert complaint is not None
        assert complaint.citizen_id is None

    finally:
        from server.models.task import DriverTask as _DT3
        if ticket_created:
            c_to_del2 = db.query(Complaint).filter(
                Complaint.tracking_number == ticket_created
            ).first()
            if c_to_del2:
                db.query(_DT3).filter(_DT3.complaint_id == c_to_del2.id).delete()
            db.query(Complaint).filter(Complaint.tracking_number == ticket_created).delete()
        if user_ids:
            db.query(User).filter(User.id.in_(user_ids)).delete(synchronize_session=False)
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == test_phone).delete()
        db.commit()
        db.close()


def test_dynamic_driver_assignment_least_active_workload():
    # 5. Assignment to a real eligible driver by least active workload
    import random
    from uuid import uuid4
    from server.database.db import SessionLocal
    from server.models.user import User
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen
    from server.services.whatsapp_service import WhatsAppService

    run_id = uuid4().hex[:8]
    test_phone = f"91984{random.randint(1000000, 9999999)}"
    db = SessionLocal()
    driver_ids = []
    task_ids = []
    try:
        d_busy = User(
            full_name=f"Busy Driver {run_id}",
            email=f"busy_{run_id}@cityswap.io",
            employee_id=f"EMP-BSY-{run_id}",
            role="driver",
            ward="Ward 12",
            is_active=True,
            is_verified=True,
            account_status="active",
            is_locked=False,
            hashed_password="dummy"
        )
        d_idle = User(
            full_name=f"Idle Driver {run_id}",
            email=f"idle_{run_id}@cityswap.io",
            employee_id=f"EMP-IDL-{run_id}",
            role="driver",
            ward="Ward 12",
            is_active=True,
            is_verified=True,
            account_status="active",
            is_locked=False,
            hashed_password="dummy"
        )
        db.add_all([d_busy, d_idle])
        db.commit()
        db.refresh(d_busy)
        db.refresh(d_idle)
        driver_ids = [d_busy.id, d_idle.id]

        t1 = DriverTask(driver_id=d_busy.id, location_name="Loc 1", status="Pending")
        t2 = DriverTask(driver_id=d_busy.id, location_name="Loc 2", status="In Progress")
        db.add_all([t1, t2])
        db.commit()
        db.refresh(t1)
        db.refresh(t2)
        task_ids = [t1.id, t2.id]

        w_citizen = WhatsAppCitizen(
            phone_number=test_phone,
            is_authorized=True,
            ward="Ward 12",
            household_id="SHP-W12-H7777",
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/workload.jpg", "waste_type": "Mixed Waste"})
        )
        db.add(w_citizen)
        db.commit()

        selected = WhatsAppService.select_eligible_driver(db, "Ward 12")
        assert selected is not None
        assert selected.role == "driver"
        assert selected.id != d_busy.id

    finally:
        if task_ids:
            db.query(DriverTask).filter(DriverTask.id.in_(task_ids)).delete(synchronize_session=False)
        if driver_ids:
            db.query(User).filter(User.id.in_(driver_ids)).delete(synchronize_session=False)
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == test_phone).delete()
        db.commit()
        db.close()


def test_no_eligible_driver_retains_unassigned_complaint_and_task():
    # 6. No eligible driver available: complaint and task are retained safely unassigned.
    # Calls the service directly (not via HTTP) to avoid cross-session driver-visibility
    # issues that arise when multiple SQLite connections see different snapshots.
    import random
    from server.database.db import SessionLocal
    from server.models.user import User
    from server.models.task import DriverTask
    from server.models.complaint import Complaint
    from server.models.whatsapp_session import WhatsAppCitizen
    from server.services.whatsapp_service import WhatsAppService

    test_ward = f"Ward {random.randint(500, 999)}"
    test_phone = f"91983{random.randint(1000000, 9999999)}"
    db = SessionLocal()
    ticket_created = None
    # Record original active state for ALL drivers so we can restore.
    drivers = db.query(User).filter(User.role == "driver").all()
    orig_active = {d.id: d.is_active for d in drivers}
    try:
        # Deactivate every driver in this session so select_eligible_driver returns None.
        for d in drivers:
            d.is_active = False
        db.commit()

        # Set up the WhatsApp citizen in AWAITING_LOCATION state (same session).
        w_citizen = WhatsAppCitizen(
            phone_number=test_phone,
            is_authorized=True,
            ward=test_ward,
            household_id=f"SHP-W99-H{random.randint(1000, 9999)}",
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({
                "image_url": "r2:complaints/nodriver.jpg",
                "waste_type": "Mixed Waste"
            })
        )
        db.add(w_citizen)
        db.commit()

        # Call the service directly with the same db session, bypassing the HTTP layer.
        # This guarantees select_eligible_driver sees the same committed state as above.
        result = WhatsAppService.handle_incoming_message(
            db=db,
            sender_phone=test_phone,
            message_type="location",
            latitude=21.3487,
            longitude=74.8812,
        )
        assert result["status"] == "complaint_created"
        ticket_created = result["ticket"]

        # Verify complaint is unassigned.
        complaint = db.query(Complaint).filter(
            Complaint.tracking_number == ticket_created
        ).first()
        assert complaint is not None
        assert complaint.assigned_driver_id is None
        assert complaint.assigned_driver_name is None
        assert complaint.status == "Pending"

        # Unassigned complaints are retained without creating a driver task.
        task = db.query(DriverTask).filter(
            DriverTask.complaint_id == complaint.id
        ).first()
        assert task is None

    finally:
        # Restore all drivers.
        if orig_active:
            to_restore = db.query(User).filter(User.id.in_(list(orig_active.keys()))).all()
            for d in to_restore:
                d.is_active = orig_active.get(d.id, True)
        if ticket_created:
            complaint = db.query(Complaint).filter(
                Complaint.tracking_number == ticket_created
            ).first()
            if complaint:
                db.query(DriverTask).filter(DriverTask.complaint_id == complaint.id).delete()
                db.query(Complaint).filter(Complaint.id == complaint.id).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == test_phone).delete()
        db.commit()
        db.close()


def test_citizen_account_never_selected_as_driver():
    # 7. A citizen account is never selected as a driver
    from server.database.db import SessionLocal
    from server.models.user import User
    from server.services.whatsapp_service import WhatsAppService

    db = SessionLocal()
    drivers = db.query(User).filter(User.role == "driver").all()
    orig_active = {d.id: d.is_active for d in drivers}
    try:
        for d in drivers:
            d.is_active = False
        citizen = User(
            full_name="Active Citizen Never Driver",
            email="citizen_never_driver@cityswap.io",
            role="citizen",
            is_active=True,
            is_locked=False,
            hashed_password="dummy"
        )
        db.add(citizen)
        db.commit()
        db.refresh(citizen)

        selected = WhatsAppService.select_eligible_driver(db, "Ward 12")
        assert selected is None

    finally:
        for d in drivers:
            d.is_active = orig_active.get(d.id, True)
        db.query(User).filter(User.email == "citizen_never_driver@cityswap.io").delete()
        db.commit()
        db.close()


def test_whatsapp_assignment_uses_linked_profile_ward_and_retry_is_idempotent(monkeypatch):
    """A spoofed WA ward cannot cross-assign; only the linked profile ward is used."""
    import json
    from uuid import uuid4
    from server.models.complaint import Complaint
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage
    from server.models.task_evidence import TaskEvidence
    from server.models.task_event import TaskEvent
    from server.tests.iam_test_helpers import admin_access_token, citizen_access_token

    run_id = uuid4().hex[:10]
    sender = f"91970{int(run_id[:7], 16) % 10000000:07d}"
    message_id = f"wamid.ward-{run_id}"
    db = SessionLocal()
    created_user_ids = []
    complaint_id = None
    try:
        class MemoryStorage:
            def save_image(self, content, extension, mime_type, media_id=None):
                return f"r2:complaints/{media_id}{extension}"

            def get_url(self, storage_ref, expires_in=900):
                return "https://mock-r2.example.test/signed"

        monkeypatch.setattr("server.routes.driver.get_media_storage", lambda: MemoryStorage())
        monkeypatch.setattr("server.services.task_lifecycle_service.get_media_storage", lambda: MemoryStorage())
        linked_user = User(full_name="Ward A Reporter", phone=sender, role="citizen", ward="Ward A",
                           is_active=True, is_verified=True, account_status="active")
        same_ward = User(full_name="Ward A Driver", email=f"driver-a-{run_id}@test.invalid",
                         employee_id=f"WARD-A-{run_id}", role="driver", ward="Ward A",
                         is_active=True, is_verified=True, is_locked=False, account_status="active")
        other_ward = User(full_name="Ward B Driver", email=f"driver-b-{run_id}@test.invalid",
                          employee_id=f"WARD-B-{run_id}", role="driver", ward="Ward B",
                          is_active=True, is_verified=True, is_locked=False, account_status="active")
        inactive = User(full_name="Inactive A Driver", email=f"driver-i-{run_id}@test.invalid",
                        employee_id=f"WARD-I-{run_id}", role="driver", ward="Ward A",
                        is_active=False, is_verified=True, is_locked=False, account_status="active")
        unverified = User(full_name="Unverified A Driver", email=f"driver-u-{run_id}@test.invalid",
                          employee_id=f"WARD-U-{run_id}", role="driver", ward="Ward A",
                          is_active=True, is_verified=False, is_locked=False, account_status="active")
        no_ward = User(full_name="Unassigned Ward Driver", email=f"driver-n-{run_id}@test.invalid",
                       employee_id=f"WARD-N-{run_id}", role="driver", ward=" ",
                       is_active=True, is_verified=True, is_locked=False, account_status="active")
        db.add_all([linked_user, same_ward, other_ward, inactive, unverified, no_ward])
        db.flush()
        created_user_ids = [u.id for u in (linked_user, same_ward, other_ward, inactive, unverified, no_ward)]
        citizen = WhatsAppCitizen(
            phone_number=sender, user_id=linked_user.id, is_authorized=True,
            ward="Ward B",  # Deliberately conflicts with the linked server profile.
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/ward-test.jpg", "waste_type": "Mixed Waste"}),
        )
        db.add(citizen)
        processed = WhatsAppProcessedMessage(message_id=message_id, phone_number=sender,
                                             message_type="location", status="PROCESSING")
        db.add(processed)
        db.commit()

        first = WhatsAppService.handle_incoming_message(
            db=db, sender_phone=sender, message_type="location",
            latitude=21.3487, longitude=74.8812, message_id=message_id,
        )
        assert first["status"] == "complaint_created"
        complaint = db.query(Complaint).filter(Complaint.tracking_number == first["ticket"]).one()
        complaint_id = complaint.id
        assert complaint.ward == "Ward A"
        assert complaint.assigned_driver_id == same_ward.id
        assert db.query(DriverTask).filter(DriverTask.complaint_id == complaint.id).count() == 1

        retry = WhatsAppService.handle_incoming_message(
            db=db, sender_phone=sender, message_type="location",
            latitude=21.3487, longitude=74.8812, message_id=message_id,
        )
        assert retry["status"] == "complaint_created"
        assert retry["ticket"] == first["ticket"]
        assert db.query(Complaint).filter(Complaint.whatsapp_citizen_id == citizen.id).count() == 1
        assert db.query(DriverTask).filter(DriverTask.complaint_id == complaint.id).count() == 1
        db.refresh(processed)
        assert processed.complaint_id == complaint.id

        # Continue this WhatsApp-created task through the same HTTP Driver and
        # Municipal Admin lifecycle used by the web complaint journey.
        task = db.query(DriverTask).filter(DriverTask.complaint_id == complaint.id).one()
        driver_headers = {"Authorization": f"Bearer {citizen_access_token(same_ward)}"}
        admin = db.query(User).filter(User.email == "admin@cityswap.io").one()
        admin_headers = {"Authorization": f"Bearer {admin_access_token(admin)}"}
        assert client.post(f"/api/driver/tasks/{task.id}/accept", headers=driver_headers).status_code == 200
        assert client.post(f"/api/driver/tasks/{task.id}/start", headers=driver_headers).status_code == 200
        assert client.post(
            f"/api/driver/tasks/{task.id}/evidence", headers=driver_headers,
            files={"after_photo": ("after.jpg", b"\xff\xd8\xff" + (b"\x00" * 16), "image/jpeg")},
            data={"notes": "WhatsApp complaint collection completed."},
        ).status_code == 200
        assert client.post(f"/api/driver/tasks/{task.id}/submit-for-verification", headers=driver_headers).status_code == 200
        approved = client.post(f"/api/admin/tasks/{task.id}/approve", headers=admin_headers)
        assert approved.status_code == 200, approved.text
        assert approved.json()["status"] == "Completed"
        db.refresh(complaint)
        assert complaint.status == "Completed"
    finally:
        if complaint_id:
            db.query(TaskEvent).filter(TaskEvent.task_id.in_(
                db.query(DriverTask.id).filter(DriverTask.complaint_id == complaint_id)
            )).delete(synchronize_session=False)
            db.query(TaskEvidence).filter(TaskEvidence.complaint_id == complaint_id).delete(synchronize_session=False)
            db.query(DriverTask).filter(DriverTask.complaint_id == complaint_id).delete(synchronize_session=False)
            db.query(Complaint).filter(Complaint.id == complaint_id).delete(synchronize_session=False)
        db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == message_id).delete(synchronize_session=False)
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == sender).delete(synchronize_session=False)
        if created_user_ids:
            db.query(User).filter(User.id.in_(created_user_ids)).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_no_same_ward_driver_leaves_complaint_unassigned_then_admin_can_assign():
    import json
    from uuid import uuid4
    from server.models.complaint import Complaint
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen
    from server.tests.iam_test_helpers import admin_access_token

    run_id = uuid4().hex[:10]
    sender = f"91971{int(run_id[:7], 16) % 10000000:07d}"
    db = SessionLocal()
    created_user_ids = []
    complaint_id = None
    try:
        linked_user = User(full_name="Ward A Reporter", phone=sender, role="citizen", ward="Ward A",
                           is_active=True, is_verified=True, account_status="active")
        cross_ward = User(full_name="Only Ward B Driver", email=f"only-b-{run_id}@test.invalid",
                          employee_id=f"ONLY-B-{run_id}", role="driver", ward="Ward B",
                          is_active=True, is_verified=True, is_locked=False, account_status="active")
        db.add_all([linked_user, cross_ward])
        db.flush()
        created_user_ids = [linked_user.id, cross_ward.id]
        citizen = WhatsAppCitizen(
            phone_number=sender, user_id=linked_user.id, is_authorized=True, ward="Ward B",
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/no-same-ward.jpg", "waste_type": "Mixed Waste"}),
        )
        db.add(citizen)
        db.commit()

        result = WhatsAppService.handle_incoming_message(
            db=db, sender_phone=sender, message_type="location", latitude=21.3487, longitude=74.8812,
        )
        complaint = db.query(Complaint).filter(Complaint.tracking_number == result["ticket"]).one()
        complaint_id = complaint.id
        assert complaint.ward == "Ward A"
        assert complaint.status == "Pending"
        assert complaint.assigned_driver_id is None
        assert db.query(DriverTask).filter(DriverTask.complaint_id == complaint.id).count() == 0

        same_ward = User(full_name="Available Ward A Driver", email=f"available-a-{run_id}@test.invalid",
                         employee_id=f"AVAILABLE-A-{run_id}", role="driver", ward="Ward A",
                         is_active=True, is_verified=True, is_locked=False, account_status="active")
        admin = db.query(User).filter(User.email == "admin@cityswap.io").one()
        db.add(same_ward)
        db.commit()
        created_user_ids.append(same_ward.id)
        response = client.post("/api/admin/assign-task", json={
            "complaint_id": complaint.id, "driver_name": same_ward.employee_id,
        }, headers={"Authorization": f"Bearer {admin_access_token(admin)}"})
        assert response.status_code == 200, response.text
        db.refresh(complaint)
        assert complaint.assigned_driver_id == same_ward.id
        assert complaint.status == "In Progress"
        task = db.query(DriverTask).filter(DriverTask.complaint_id == complaint.id).one()
        assert task.driver_id == same_ward.id and task.status == "Pending"
    finally:
        if complaint_id:
            db.query(DriverTask).filter(DriverTask.complaint_id == complaint_id).delete(synchronize_session=False)
            db.query(Complaint).filter(Complaint.id == complaint_id).delete(synchronize_session=False)
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == sender).delete(synchronize_session=False)
        if created_user_ids:
            db.query(User).filter(User.id.in_(created_user_ids)).delete(synchronize_session=False)
        db.commit()
        db.close()


def test_assigned_task_accessible_through_driver_workflow():
    # 8. The assigned task is accessible through the existing driver workflow
    from uuid import uuid4
    from server.database.db import SessionLocal
    from server.models.user import User
    from server.models.task import DriverTask
    from server.utils.security import create_access_token

    run_id = uuid4().hex[:8]
    db = SessionLocal()
    driver_id = None
    task_id = None
    try:
        driver = User(
            full_name=f"Duty Driver {run_id}",
            email=f"duty_{run_id}@cityswap.io",
            employee_id=f"EMP-DUTY-{run_id}",
            role="driver",
            is_active=True,
            is_verified=True,
            account_status="active",
            is_locked=False,
            hashed_password="dummy"
        )
        db.add(driver)
        db.commit()
        db.refresh(driver)
        driver_id = driver.id

        task = DriverTask(
            driver_id=driver.id,
            location_name=f"Assigned Street {run_id}",
            status="Pending",
            route_order=1
        )
        db.add(task)
        db.commit()
        db.refresh(task)
        task_id = task.id

        token = create_access_token({
            "sub": driver.email,
            "role": driver.role,
            "id": driver.id,
            "sv": driver.session_version,
        })
        res = client.get("/api/driver/tasks", headers={"Authorization": f"Bearer {token}"})
        assert res.status_code == 200
        tasks = res.json()
        assert any(t["id"] == task_id for t in tasks)

    finally:
        if task_id:
            db.query(DriverTask).filter(DriverTask.id == task_id).delete()
        if driver_id:
            db.query(User).filter(User.id == driver_id).delete()
        db.commit()
        db.close()


def test_duplicate_webhook_delivery_idempotency_for_tasks_and_complaints():
    # 9. Duplicate webhook delivery does not create duplicate complaints or tasks
    import random
    from uuid import uuid4
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage

    run_id = uuid4().hex[:12]
    msg_id = f"wamid.idem_dup_{run_id}"
    sender = f"91981{random.randint(1000000, 9999999)}"
    unique_household = f"SHP-IDEM-{run_id}"

    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "idem_test_secret"

    db = SessionLocal()
    created_complaint_id = None
    try:
        w_citizen = WhatsAppCitizen(
            phone_number=sender,
            is_authorized=True,
            household_id=unique_household,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/idem.jpg", "waste_type": "Mixed Waste"})
        )
        db.add(w_citizen)
        db.commit()

        loc_payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "104829104829104",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550234567", "phone_number_id": "104829104829104"},
                        "messages": [{
                            "from": sender,
                            "id": msg_id,
                            "timestamp": "1710000002",
                            "type": "location",
                            "location": {"latitude": 21.3487, "longitude": 74.8812}
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        raw_bytes = json.dumps(loc_payload).encode("utf-8")
        sig = _calc_sig(config.META_APP_SECRET, raw_bytes)

        # 1st Delivery -> Creates complaint & task
        res1 = client.post(
            "/api/whatsapp/webhook",
            content=raw_bytes,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig}
        )
        assert res1.status_code == 200

        # Capture the uniquely created complaint ID
        created_c = db.query(Complaint).filter(
            Complaint.description.like(f"%{unique_household}%")
        ).first()
        if created_c:
            created_complaint_id = created_c.id

        initial_complaints = db.query(Complaint).count()
        initial_tasks = db.query(DriverTask).count()

        # 2nd Delivery (exact duplicate retry)
        res2 = client.post(
            "/api/whatsapp/webhook",
            content=raw_bytes,
            headers={"Content-Type": "application/json", "X-Hub-Signature-256": sig}
        )
        assert res2.status_code == 200

        # Assert no duplicate complaints or tasks were created
        assert db.query(Complaint).count() == initial_complaints
        assert db.query(DriverTask).count() == initial_tasks

    finally:
        config.META_APP_SECRET = orig_secret
        if created_complaint_id:
            db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).delete()
            db.query(Complaint).filter(Complaint.id == created_complaint_id).delete()
        else:
            fallback_c = db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).first()
            if fallback_c:
                db.query(DriverTask).filter(DriverTask.complaint_id == fallback_c.id).delete()
                db.delete(fallback_c)
        db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == sender).delete()
        db.commit()
        db.close()

    # Verify no test-created complaint or task was left in the database
    verify_db = SessionLocal()
    try:
        assert verify_db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).count() == 0
        if created_complaint_id:
            assert verify_db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).count() == 0
    finally:
        verify_db.close()


def test_whatsapp_invalid_phone_normalization_never_matches_empty_phone_user():
    # Fix 2 Regression: invalid input such as "", "+", "abc", whitespace never matches a user with phone=""
    from uuid import uuid4
    from server.database.db import SessionLocal
    from server.models.user import User
    from server.services.whatsapp_service import WhatsAppService

    run_id = uuid4().hex[:8]
    db = SessionLocal()
    user_id = None
    try:
        # User registered with empty string phone (e.g. from web registration without phone)
        blank_phone_user = User(
            full_name=f"No Phone Citizen {run_id}",
            email=f"nophone_{run_id}@cityswap.io",
            phone="",
            role="citizen",
            is_active=True,
            hashed_password="dummy"
        )
        db.add(blank_phone_user)
        db.commit()
        db.refresh(blank_phone_user)
        user_id = blank_phone_user.id

        # Verify normalize_phone outputs
        assert WhatsAppService.normalize_phone("") == ""
        assert WhatsAppService.normalize_phone("+") == ""
        assert WhatsAppService.normalize_phone("abc") == ""
        assert WhatsAppService.normalize_phone("   ") == ""
        assert WhatsAppService.normalize_phone(None) == ""

        # Verify none of these invalid inputs resolve to the user with phone=""
        assert WhatsAppService.find_matching_citizen_user(db, "") is None
        assert WhatsAppService.find_matching_citizen_user(db, "+") is None
        assert WhatsAppService.find_matching_citizen_user(db, "abc") is None
        assert WhatsAppService.find_matching_citizen_user(db, "   ") is None
        assert WhatsAppService.find_matching_citizen_user(db, "+--") is None
        assert WhatsAppService.find_matching_citizen_user(db, "12345") is None  # < 10 digits
        assert WhatsAppService.find_matching_citizen_user(db, None) is None

    finally:
        if user_id:
            db.query(User).filter(User.id == user_id).delete()
            db.commit()
        db.close()


def test_whatsapp_valid_indian_phone_matching_formats():
    # Fix 2: Preserves valid matching for +91, 91, and 10-digit Indian formats
    from uuid import uuid4
    import random
    from server.database.db import SessionLocal
    from server.models.user import User
    from server.services.whatsapp_service import WhatsAppService

    run_id = uuid4().hex[:8]
    base_10 = f"987{random.randint(1000000, 9999999)}"
    db = SessionLocal()
    user_id = None
    try:
        # Citizen registered with raw 10-digit phone
        user = User(
            full_name=f"Standard Indian Citizen {run_id}",
            email=f"indian_{run_id}@cityswap.io",
            phone=base_10,
            role="citizen",
            is_active=True,
            hashed_password="dummy"
        )
        db.add(user)
        db.commit()
        db.refresh(user)
        user_id = user.id

        # All 3 incoming formats resolve to this user
        match_raw = WhatsAppService.find_matching_citizen_user(db, base_10)
        assert match_raw is not None and match_raw.id == user_id

        match_with_plus = WhatsAppService.find_matching_citizen_user(db, f"+91{base_10}")
        assert match_with_plus is not None and match_with_plus.id == user_id

        match_with_91 = WhatsAppService.find_matching_citizen_user(db, f"91{base_10}")
        assert match_with_91 is not None and match_with_91.id == user_id

    finally:
        if user_id:
            db.query(User).filter(User.id == user_id).delete()
            db.commit()
        db.close()


def test_atomic_complaint_task_rollback_on_task_persistence_failure(monkeypatch):
    # Fix 3: Simulate task persistence failure and verify atomic rollback (no partial complaint/task persisted)
    from uuid import uuid4
    import random
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen
    from server.services.whatsapp_service import WhatsAppService

    run_id = uuid4().hex[:8]
    test_phone = f"91989{random.randint(1000000, 9999999)}"
    unique_household = f"SHP-ATOMIC-{run_id}"

    db = SessionLocal()
    driver_id = None
    reporter_id = None
    try:
        reporter = User(
            full_name=f"Atomic Reporter {run_id}",
            phone=test_phone,
            role="citizen",
            ward="Ward 12",
            is_active=True,
            is_verified=True,
            account_status="active",
        )
        driver = User(
            full_name=f"Atomic Test Driver {run_id}",
            email=f"atomic_driver_{run_id}@example.test",
            employee_id=f"EMP-ATOMIC-{run_id}",
            role="driver",
            ward="Ward 12",
            is_active=True,
            is_verified=True,
            account_status="active",
        )
        db.add_all([reporter, driver])
        db.commit()
        db.refresh(reporter)
        db.refresh(driver)
        driver_id = driver.id
        reporter_id = reporter.id

        w_citizen = WhatsAppCitizen(
            phone_number=test_phone,
            user_id=reporter.id,
            is_authorized=True,
            household_id=unique_household,
            ward="Ward 12",
            eco_coins=100,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/atomic.jpg", "waste_type": "Mixed Waste"})
        )
        db.add(w_citizen)
        db.commit()

        # Monkeypatch DriverTask instantiation to simulate an unexpected error during task creation
        def failing_init(self, *args, **kwargs):
            raise RuntimeError("Simulated failure during DriverTask creation")

        monkeypatch.setattr(DriverTask, "__init__", failing_init)

        # Call handle_incoming_message and assert exception is raised
        with pytest.raises(RuntimeError, match="Simulated failure during DriverTask creation"):
            WhatsAppService.handle_incoming_message(
                db=db,
                sender_phone=test_phone,
                message_type="location",
                latitude=21.3487,
                longitude=74.8812
            )

        # Verify that atomic rollback prevented the Complaint from being committed
        uncommitted_complaint = db.query(Complaint).filter(
            Complaint.description.like(f"%{unique_household}%")
        ).first()
        assert uncommitted_complaint is None, "Complaint was committed despite task creation failure!"

        # Verify citizen state was rolled back to AWAITING_LOCATION and eco_coins unchanged
        db.refresh(w_citizen)
        assert w_citizen.conversation_state == "AWAITING_LOCATION"
        assert w_citizen.eco_coins == 100

    finally:
        # Cleanup
        db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == test_phone).delete()
        if driver_id:
            db.query(User).filter(User.id == driver_id).delete()
        if reporter_id:
            db.query(User).filter(User.id == reporter_id).delete()
        db.commit()
        db.close()


# =================================================================
# Job 1D: Webhook Idempotency State Machine & Retry Hardening Tests
# =================================================================

def test_webhook_transient_failure_then_successful_retry():
    # Job 1D: Transient failure allows safe retry with same message ID
    # Verifies failure does not leave message permanently unretryable or completed
    from uuid import uuid4
    import random
    from unittest.mock import patch
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage

    run_id = uuid4().hex[:12]
    msg_id = f"wamid.retry_test_{run_id}"
    sender = f"91971{random.randint(1000000, 9999999)}"
    unique_household = f"SHP-RETRY-{run_id}"

    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "job1d_retry_secret"

    db = SessionLocal()
    created_complaint_id = None
    try:
        # Pre-create authorized citizen awaiting location
        w_citizen = WhatsAppCitizen(
            phone_number=sender,
            is_authorized=True,
            household_id=unique_household,
            ward="Ward 12",
            eco_coins=100,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/retry.jpg", "waste_type": "Mixed Waste"})
        )
        db.add(w_citizen)
        db.commit()

        loc_payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "104829104829104",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550234567", "phone_number_id": "104829104829104"},
                        "messages": [{
                            "from": sender,
                            "id": msg_id,
                            "timestamp": "1710000100",
                            "type": "location",
                            "location": {"latitude": 21.3487, "longitude": 74.8812}
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        raw_bytes = json.dumps(loc_payload).encode("utf-8")
        sig = _calc_sig(config.META_APP_SECRET, raw_bytes)
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": sig}

        # ----------------------------------------------------
        # Attempt 1: Transient processing error occurs
        # ----------------------------------------------------
        with patch.object(WhatsAppService, "handle_incoming_message", side_effect=RuntimeError("Transient DB connection glitch")):
            res1 = client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)
            assert res1.status_code == 500

        # Verify DB state after failure:
        # 1. Message recorded as FAILED with error detail
        msg_record = db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).first()
        assert msg_record is not None
        assert msg_record.status == "FAILED"
        assert msg_record.error_message == "RuntimeError"

        # 2. No complaint or task created
        assert db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).count() == 0

        # 3. Citizen coins NOT awarded
        db.refresh(w_citizen)
        assert w_citizen.eco_coins == 100

        # ----------------------------------------------------
        # Attempt 2: Meta retries with the SAME message ID (success)
        # ----------------------------------------------------
        res2 = client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)
        assert res2.status_code == 200
        assert res2.json()["status"] == "processed"

        # Verify DB state after retry success:
        # 1. Message status updated to COMPLETED
        db.refresh(msg_record)
        assert msg_record.status == "COMPLETED"
        assert msg_record.error_message is None

        # 2. Exactly one complaint created
        complaint = db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).first()
        assert complaint is not None
        created_complaint_id = complaint.id

        # 3. No task is created until an eligible driver is assigned.
        task = db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).first()
        assert task is None

        # 4. No reward balance is changed without a supported rewards ledger.
        db.refresh(w_citizen)
        assert w_citizen.eco_coins == 100

        # ----------------------------------------------------
        # Attempt 3: Duplicate delivery after COMPLETED (idempotency replay)
        # ----------------------------------------------------
        res3 = client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)
        assert res3.status_code == 200

        # Verify no duplicates were created
        assert db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).count() == 1
        assert db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).count() == 0
        db.refresh(w_citizen)
        assert w_citizen.eco_coins == 100

    finally:
        config.META_APP_SECRET = orig_secret
        if created_complaint_id:
            db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).delete()
            db.query(Complaint).filter(Complaint.id == created_complaint_id).delete()
        db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == sender).delete()
        db.commit()
        db.close()


def test_webhook_processing_failure_records_failed_status_with_error_detail():
    # Job 1D: A processing failure must not leave the message marked as COMPLETED
    from uuid import uuid4
    from unittest.mock import patch
    from server.database.db import SessionLocal
    from server.models.whatsapp_session import WhatsAppProcessedMessage

    run_id = uuid4().hex[:12]
    msg_id = f"wamid.fail_audit_{run_id}"
    sender = "919720001122"

    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "dummy-meta-webhook-secret"

    payload = _make_meta_payload(msg_id, sender, "test message")
    raw_bytes = json.dumps(payload).encode("utf-8")
    sig = _calc_sig(config.META_APP_SECRET, raw_bytes)
    headers = {"Content-Type": "application/json", "X-Hub-Signature-256": sig}

    db = SessionLocal()
    try:
        with patch.object(WhatsAppService, "handle_incoming_message", side_effect=ValueError("Custom processing failure")):
            res = client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)
            assert res.status_code == 500

        record = db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).first()
        assert record is not None
        assert record.status == "FAILED"
        assert record.error_message == "ValueError"
    finally:
        config.META_APP_SECRET = orig_secret
        db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).delete()
        db.commit()
        db.close()


def test_webhook_concurrent_duplicate_delivery_state_machine_safety():
    # Job 1D: Concurrent duplicate deliveries do not create duplicate complaints or tasks
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4
    import random
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage

    run_id = uuid4().hex[:12]
    msg_id = f"wamid.concurrent_idem_{run_id}"
    sender = f"91973{random.randint(1000000, 9999999)}"
    unique_household = f"SHP-CONC-{run_id}"

    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "job1d_conc_secret"

    db = SessionLocal()
    created_complaint_id = None
    try:
        w_citizen = WhatsAppCitizen(
            phone_number=sender,
            is_authorized=True,
            household_id=unique_household,
            ward="Ward 12",
            eco_coins=100,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/conc.jpg", "waste_type": "Mixed Waste"})
        )
        db.add(w_citizen)
        db.commit()

        loc_payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "104829104829104",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550234567", "phone_number_id": "104829104829104"},
                        "messages": [{
                            "from": sender,
                            "id": msg_id,
                            "timestamp": "1710000200",
                            "type": "location",
                            "location": {"latitude": 21.3487, "longitude": 74.8812}
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        raw_bytes = json.dumps(loc_payload).encode("utf-8")
        sig = _calc_sig(config.META_APP_SECRET, raw_bytes)
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": sig}

        def _send():
            return client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)

        # Send 4 duplicate deliveries simultaneously
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(_send) for _ in range(4)]
            responses = [f.result() for f in futures]

        for r in responses:
            assert r.status_code == 200

        # Assert exactly one complaint and one task were created across all concurrent requests
        complaints = db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).all()
        assert len(complaints) == 1
        created_complaint_id = complaints[0].id

        tasks = db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).all()
        assert len(tasks) == 0

        # Assert message record is COMPLETED
        record = db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).first()
        assert record is not None
        assert record.status == "COMPLETED"

    finally:
        config.META_APP_SECRET = orig_secret
        if created_complaint_id:
            db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).delete()
            db.query(Complaint).filter(Complaint.id == created_complaint_id).delete()
        db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == sender).delete()
        db.commit()
        db.close()


def test_webhook_failure_after_handler_commit_does_not_duplicate_on_retry(monkeypatch):
    # Job 1D: Verifies that if a failure occurs after business logic commits but before
    # the message is marked COMPLETED, retrying with the same message ID does not create duplicate complaints.
    from uuid import uuid4
    import random
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage

    run_id = uuid4().hex[:12]
    msg_id = f"wamid.post_commit_fail_{run_id}"
    sender = f"91974{random.randint(1000000, 9999999)}"
    unique_household = f"SHP-PFAIL-{run_id}"

    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "dummy-meta-webhook-secret"

    db = SessionLocal()
    created_complaint_id = None
    try:
        w_citizen = WhatsAppCitizen(
            phone_number=sender,
            is_authorized=True,
            household_id=unique_household,
            ward="Ward 12",
            eco_coins=100,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/pfail.jpg", "waste_type": "Mixed Waste"})
        )
        db.add(w_citizen)
        db.commit()

        loc_payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "104829104829104",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550234567", "phone_number_id": "104829104829104"},
                        "messages": [{
                            "from": sender,
                            "id": msg_id,
                            "timestamp": "1710000300",
                            "type": "location",
                            "location": {"latitude": 21.3487, "longitude": 74.8812}
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        raw_bytes = json.dumps(loc_payload).encode("utf-8")
        sig = _calc_sig(config.META_APP_SECRET, raw_bytes)
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": sig}

        # -------------------------------------------------------------------------
        # Attempt 1: Handler commits complaint, but status update to COMPLETED raises
        # -------------------------------------------------------------------------
        real_handle = WhatsAppService.handle_incoming_message
        def handle_and_explode(*args, **kwargs):
            real_handle(*args, **kwargs)
            # Simulate unexpected failure after complaint commits but before route marks COMPLETED
            raise RuntimeError("Post-business-commit network glitch")

        monkeypatch.setattr(WhatsAppService, "handle_incoming_message", handle_and_explode)

        res1 = client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)
        assert res1.status_code == 500

        # Complaint exists from attempt 1
        complaint = db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).first()
        assert complaint is not None
        created_complaint_id = complaint.id

        # Message is FAILED in DB but complaint_id is preserved
        msg_record = db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).first()
        assert msg_record.status == "FAILED"
        assert msg_record.complaint_id == created_complaint_id

        # -------------------------------------------------------------------------
        # Attempt 2: Meta retries with same message ID (un-patched)
        # -------------------------------------------------------------------------
        monkeypatch.setattr(WhatsAppService, "handle_incoming_message", real_handle)

        res2 = client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)
        assert res2.status_code == 200

        # Verify that NO duplicate complaint or task was created on retry
        complaints_after = db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).all()
        assert len(complaints_after) == 1, "Duplicate complaint was created on retry!"

        tasks_after = db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).all()
        assert len(tasks_after) == 0, "A task was created without an assigned driver."

        # Message is now marked COMPLETED
        db.refresh(msg_record)
        assert msg_record.status == "COMPLETED"

        # Verify correct recovery behavior: conversation state remains IDLE and coins not duplicated
        db.refresh(w_citizen)
        assert w_citizen.conversation_state == "IDLE", "Conversation state should remain IDLE, not reset to AWAITING_PHOTO"
        assert w_citizen.eco_coins == 100, "Complaint retry must not change unsupported reward balances."

    finally:
        config.META_APP_SECRET = orig_secret
        if created_complaint_id:
            db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).delete()
            db.query(Complaint).filter(Complaint.id == created_complaint_id).delete()
        db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == sender).delete()
        db.commit()
        db.close()


def test_ensure_whatsapp_processed_messages_schema_repeatable():
    # Job 1D: Schema helper is idempotent, repeatable, and ensures required columns exist
    from sqlalchemy import inspect
    from server.database.db import engine
    from server.models.whatsapp_session import ensure_whatsapp_processed_messages_schema

    # Call twice to prove idempotence and safety
    ensure_whatsapp_processed_messages_schema(engine)
    ensure_whatsapp_processed_messages_schema(engine)

    insp = inspect(engine)
    cols = {col["name"] for col in insp.get_columns("whatsapp_processed_messages")}
    assert "status" in cols
    assert "complaint_id" in cols
    assert "error_message" in cols
    assert "updated_at" in cols
    assert "message_id" in cols


def test_webhook_concurrent_failed_retry_ownership():
    # Job 1D: Verifies that when a message in FAILED status is retried concurrently by multiple workers,
    # exactly one worker wins the atomic update claim and executes the business logic.
    from concurrent.futures import ThreadPoolExecutor
    from uuid import uuid4
    import random
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage

    run_id = uuid4().hex[:12]
    msg_id = f"wamid.conc_retry_{run_id}"
    sender = f"91975{random.randint(1000000, 9999999)}"
    unique_household = f"SHP-CRETRY-{run_id}"

    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "job1d_cretry_secret"

    db = SessionLocal()
    created_complaint_id = None
    try:
        w_citizen = WhatsAppCitizen(
            phone_number=sender,
            is_authorized=True,
            household_id=unique_household,
            ward="Ward 12",
            eco_coins=100,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/cretry.jpg", "waste_type": "Mixed Waste"})
        )
        db.add(w_citizen)
        # Pre-seed a FAILED message record
        w_msg = WhatsAppProcessedMessage(
            message_id=msg_id,
            phone_number=sender,
            message_type="location",
            status="FAILED",
            error_message="Previous timeout"
        )
        db.add(w_msg)
        db.commit()

        loc_payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "104829104829104",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550234567", "phone_number_id": "104829104829104"},
                        "messages": [{
                            "from": sender,
                            "id": msg_id,
                            "timestamp": "1710000400",
                            "type": "location",
                            "location": {"latitude": 21.3487, "longitude": 74.8812}
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        raw_bytes = json.dumps(loc_payload).encode("utf-8")
        sig = _calc_sig(config.META_APP_SECRET, raw_bytes)
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": sig}

        def _send():
            return client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)

        # 3 workers race to retry the failed message simultaneously
        with ThreadPoolExecutor(max_workers=3) as executor:
            futures = [executor.submit(_send) for _ in range(3)]
            responses = [f.result() for f in futures]

        for r in responses:
            assert r.status_code == 200

        # Verify exactly one complaint and no task without an assigned driver.
        complaints = db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).all()
        assert len(complaints) == 1
        created_complaint_id = complaints[0].id

        tasks = db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).all()
        assert len(tasks) == 0

        # Complaint processing must not change unsupported reward balances.
        db.refresh(w_citizen)
        assert w_citizen.eco_coins == 100

        # Verify message status transitioned to COMPLETED
        db.refresh(w_msg)
        assert w_msg.status == "COMPLETED"

    finally:
        config.META_APP_SECRET = orig_secret
        if created_complaint_id:
            db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).delete()
            db.query(Complaint).filter(Complaint.id == created_complaint_id).delete()
        db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == sender).delete()
        db.commit()
        db.close()


def test_webhook_post_commit_failure_recovery_returns_original_confirmation_and_preserves_state(monkeypatch):
    # Job 1D Final Check: Verifies that after a post-commit processing failure, a retry:
    # 1. Distinguishes the already-applied business operation from an unassisted message
    # 2. Recovers and delivers the original complaint confirmation (not "ask_photo")
    # 3. Leaves conversation state as IDLE (not reset to AWAITING_PHOTO)
    # 4. Does not create duplicate complaints, tasks, or coin awards
    from uuid import uuid4
    import random
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage

    run_id = uuid4().hex[:12]
    msg_id = f"wamid.recovery_check_{run_id}"
    sender = f"91976{random.randint(1000000, 9999999)}"
    unique_household = f"SHP-RECOV-{run_id}"

    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "job1d_recov_secret"

    outbound_messages = []
    def mock_send(to_phone, msg_text, *args, **kwargs):
        outbound_messages.append({"to": to_phone, "text": msg_text})
        return {"status": "simulated", "recipient": to_phone}

    monkeypatch.setattr(WhatsAppService, "send_meta_whatsapp", mock_send)

    db = SessionLocal()
    created_complaint_id = None
    try:
        w_citizen = WhatsAppCitizen(
            phone_number=sender,
            is_authorized=True,
            household_id=unique_household,
            ward="Ward 12",
            eco_coins=100,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({"image_url": "r2:complaints/recov.jpg", "waste_type": "Mixed Waste"})
        )
        db.add(w_citizen)
        db.commit()

        loc_payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "104829104829104",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550234567", "phone_number_id": "104829104829104"},
                        "messages": [{
                            "from": sender,
                            "id": msg_id,
                            "timestamp": "1710000500",
                            "type": "location",
                            "location": {"latitude": 21.3487, "longitude": 74.8812}
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        raw_bytes = json.dumps(loc_payload).encode("utf-8")
        sig = _calc_sig(config.META_APP_SECRET, raw_bytes)
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": sig}

        # Attempt 1: Handler commits complaint, but raises right after
        real_handle = WhatsAppService.handle_incoming_message
        def handle_and_crash(*args, **kwargs):
            real_handle(*args, **kwargs)
            raise RuntimeError("Post-business-commit network crash")

        monkeypatch.setattr(WhatsAppService, "handle_incoming_message", handle_and_crash)

        res1 = client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)
        assert res1.status_code == 500

        # Verify Attempt 1 created complaint and marked message FAILED with complaint_id correlated
        complaint = db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).first()
        assert complaint is not None
        assert "[msg:" not in complaint.description, "Complaint description must remain clean civic text without technical message ID tags"
        created_complaint_id = complaint.id
        original_ticket = complaint.tracking_number

        msg_rec = db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).first()
        assert msg_rec.status == "FAILED"
        assert msg_rec.complaint_id == created_complaint_id

        # Attempt 2: Meta retries with same message ID
        monkeypatch.setattr(WhatsAppService, "handle_incoming_message", real_handle)
        outbound_messages.clear()

        res2 = client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)
        assert res2.status_code == 200

        # Verify no duplicate business records
        complaints_after = db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).all()
        assert len(complaints_after) == 1
        assert complaints_after[0].tracking_number == original_ticket

        tasks_after = db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).all()
        assert len(tasks_after) == 0

        # Verify citizen state and coin rewards
        db.refresh(w_citizen)
        assert w_citizen.conversation_state == "IDLE", "State should remain IDLE, not reset to AWAITING_PHOTO"
        assert w_citizen.eco_coins == 100, "Complaint retry must not change unsupported reward balances."

        # Verify message status is COMPLETED
        db.refresh(msg_rec)
        assert msg_rec.status == "COMPLETED"

        # Verify outbound WhatsApp message delivered was the ticket confirmation, NOT ask_photo
        assert len(outbound_messages) >= 1
        last_outbound = outbound_messages[-1]["text"]
        assert original_ticket in last_outbound
        assert "कचऱ्याचा" not in last_outbound and "photo" not in last_outbound.lower()

    finally:
        config.META_APP_SECRET = orig_secret
        if created_complaint_id:
            db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).delete()
            db.query(Complaint).filter(Complaint.id == created_complaint_id).delete()
        db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == sender).delete()
        db.commit()
        db.close()


def test_whatsapp_complaint_visible_in_admin_complaints_api():
    """Verify that a complaint created via the WhatsApp webhook is returned by GET /api/admin/complaints.

    Tests the end-to-end backend integration path:
    1. Delivers a signed Meta WhatsApp location event (following an image upload state).
    2. Verifies the complaint is persisted with a unique tracking number.
    3. Unauthenticated requests to GET /api/admin/complaints are rejected (401).
    4. Authenticates as an admin user to obtain a JWT bearer token.
    5. Queries GET /api/admin/complaints and asserts the WhatsApp complaint appears
       with its exact tracking number, ward, type, status, location address, and image URL.
    6. Cleans up all test data to leave the database in a clean state.
    """
    import json
    import random
    from uuid import uuid4
    from server.database.db import SessionLocal
    from server.models.complaint import Complaint
    from server.models.task import DriverTask
    from server.models.whatsapp_session import WhatsAppCitizen, WhatsAppProcessedMessage
    run_id = uuid4().hex[:12]
    msg_id = f"wamid.admin_vis_{run_id}"
    sender = f"91983{random.randint(1000000, 9999999)}"
    unique_household = f"SHP-ADMIN-{run_id}"
    image_url = f"r2:complaints/complaint_{run_id}.jpg"

    orig_secret = config.META_APP_SECRET
    config.META_APP_SECRET = "job1jb_admin_vis_secret"

    db = SessionLocal()
    created_complaint_id = None
    try:
        # Pre-create authorized WhatsApp citizen in AWAITING_LOCATION state
        w_citizen = WhatsAppCitizen(
            phone_number=sender,
            is_authorized=True,
            household_id=unique_household,
            ward="Ward 12",
            eco_coins=100,
            conversation_state="AWAITING_LOCATION",
            pending_complaint_data=json.dumps({
                "image_url": image_url,
                "waste_type": "Plastic Waste"
            })
        )
        db.add(w_citizen)
        db.commit()

        # Build and sign a Meta WhatsApp location pin payload
        loc_payload = {
            "object": "whatsapp_business_account",
            "entry": [{
                "id": "104829104829104",
                "changes": [{
                    "value": {
                        "messaging_product": "whatsapp",
                        "metadata": {"display_phone_number": "15550234567", "phone_number_id": "104829104829104"},
                        "messages": [{
                            "from": sender,
                            "id": msg_id,
                            "timestamp": "1710000300",
                            "type": "location",
                            "location": {"latitude": 21.3487, "longitude": 74.8812}
                        }]
                    },
                    "field": "messages"
                }]
            }]
        }
        raw_bytes = json.dumps(loc_payload).encode("utf-8")
        sig = _calc_sig(config.META_APP_SECRET, raw_bytes)
        headers = {"Content-Type": "application/json", "X-Hub-Signature-256": sig}

        # Step 1: Deliver webhook to create complaint
        webhook_res = client.post("/api/whatsapp/webhook", content=raw_bytes, headers=headers)
        assert webhook_res.status_code == 200, f"Webhook delivery failed: {webhook_res.text}"

        # Step 2: Confirm complaint created in database and extract tracking number
        complaint = db.query(Complaint).filter(Complaint.description.like(f"%{unique_household}%")).first()
        assert complaint is not None, "Complaint was not created by WhatsApp webhook"
        created_complaint_id = complaint.id
        tracking_number = complaint.tracking_number
        from datetime import datetime, timezone
        current_year = datetime.now(timezone.utc).year
        assert tracking_number.startswith(f"DHL-{current_year}-W0-")

        # Step 3: Unauthenticated access to admin complaints API must be rejected
        unauth_res = client.get("/api/admin/complaints")
        assert unauth_res.status_code == 401

        # Step 4: Authenticate an explicit test administrator with employee ID, password, and MFA.
        admin_token = get_test_admin_token()
        admin_headers = {"Authorization": f"Bearer {admin_token}"}

        # Step 5: Query admin complaints API
        admin_res = client.get("/api/admin/complaints", headers=admin_headers)
        assert admin_res.status_code == 200, f"Admin complaints API failed: {admin_res.text}"
        admin_complaints = admin_res.json()
        assert isinstance(admin_complaints, list)

        # Step 6: Assert the WhatsApp complaint is returned with matching fields
        matching = [c for c in admin_complaints if c.get("id") == tracking_number]
        assert len(matching) == 1, (
            f"Expected complaint {tracking_number} in admin complaints response, but got IDs: "
            f"{[c.get('id') for c in admin_complaints]}"
        )
        item = matching[0]
        assert item["id"] == tracking_number
        assert item["db_id"] == created_complaint_id
        assert item["ward"] == "Unassigned"
        assert item["type"] == "Plastic Waste"
        assert item["status"] == "Pending"
        assert item["location"] == complaint.location_address
        assert item["has_image"] is True
        assert item["image_url"] == f"/api/complaints/{tracking_number}/image"

    finally:
        config.META_APP_SECRET = orig_secret
        if created_complaint_id:
            db.query(DriverTask).filter(DriverTask.complaint_id == created_complaint_id).delete()
            db.query(Complaint).filter(Complaint.id == created_complaint_id).delete()
        db.query(WhatsAppProcessedMessage).filter(WhatsAppProcessedMessage.message_id == msg_id).delete()
        db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == sender).delete()
        db.commit()
        db.close()
