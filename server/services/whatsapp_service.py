import json
import logging
import re
import secrets
import string
import hashlib
import math
import httpx
from typing import Optional
from urllib.parse import urlsplit
from datetime import datetime, date, timezone, timedelta
from zoneinfo import ZoneInfo

try:
    _IST_TZ = ZoneInfo("Asia/Kolkata")
except Exception:
    _IST_TZ = timezone(timedelta(hours=5, minutes=30))

_LEGACY_EVENT_FLOW_ID = "1766727588136722"
from sqlalchemy.orm import Session
from sqlalchemy.exc import IntegrityError
from sqlalchemy import or_, inspect, func
from server.utils.config import config, is_local_or_test_environment
from server.models.whatsapp_session import WhatsAppCitizen
from server.models.complaint import Complaint
from server.models.task import DriverTask
from server.models.user import User
from server.models.event_report import EventReport
from server.services.media_storage import (
    get_media_storage,
    normalize_complaint_image_reference,
    normalize_presigned_r2_url,
)
from server.services.complaint_service import _is_tracking_number_collision
from server.services.duplicate_image_service import compute_image_hashes, find_duplicate_complaint
from server.services.waste_classifier_service import (
    ClassificationOutcome,
    ClassifierError,
    ClassifierResponseError,
    ClassifierUnavailableError,
    QualityStatus,
    assess_image_quality,
    build_quality_resubmission_result,
    get_waste_classifier,
)

logger = logging.getLogger(__name__)

# Shared alphabet for tracking IDs: uppercase alphanumeric minus ambiguous I and O.
_ID_ALPHABET = (string.ascii_uppercase + string.digits).translate(
    str.maketrans("", "", "IO")
)
_ID_SUFFIX_LEN = 9
_WA_MAX_RETRIES = 5
_EVENT_CATEGORIES = (
    ("PUBLIC", "🎉 सार्वजनिक / Public", "सार्वजनिक कार्यक्रम / Public Event"),
    ("RELIGIOUS", "🙏 धार्मिक / Religious", "धार्मिक कार्यक्रम / Religious Event"),
    ("WEDDING", "💍 लग्न / Wedding", "लग्न समारंभ / Wedding"),
    ("FESTIVAL", "🎊 उत्सव / Festival", "उत्सव / Festival"),
    ("SCHOOL", "🏫 शाळा / School", "कॉलेज किंवा शाळेचा कार्यक्रम / College or School Event"),
    ("CLEANUP", "🧹 स्वच्छता / Clean-up", "स्वच्छता अभियान / Clean-up Drive"),
    ("OTHER", "📌 इतर / Other", "इतर कार्यक्रम / Other Event"),
)


def _generate_event_reference_id() -> str:
    """Generate a collision-resistant WhatsApp public event reference ID.

    Format: EVT-2026-<8 uppercase alphanumeric chars>
    Total length: 17 chars — fits String(32).
    """
    suffix = "".join(secrets.choice(_ID_ALPHABET) for _ in range(8))
    year = datetime.now(timezone.utc).year
    return f"EVT-{year}-{suffix}"


def _is_column_in_table(db: Session, table_name: str, column_name: str) -> bool:
    """Check whether a column actually exists in the database table schema.
    Use this guard before accessing IAM/Municipal columns that may not exist
    in older database deployments (e.g. is_locked, account_status).
    """
    try:
        bind = db.get_bind()
        insp = inspect(bind)
        cols = {c["name"] for c in insp.get_columns(table_name)}
        return column_name in cols
    except Exception:
        return False


def _generate_whatsapp_tracking_id(ward: str) -> str:
    """Generate a collision-resistant WhatsApp complaint tracking number.

    Format: <PREFIX>2026-W<ward_number>-<9 uppercase alphanumeric chars>
    Example: DHL-2026-W12-A7BZ3XKQR
    Total length: ≤ 28 chars — fits String(30).
    """
    prefix = getattr(config, "TRACKING_PREFIX", "DHL-").rstrip("-") + "-"
    ward_num = ward.replace("Ward ", "").strip() if ward else "0"
    suffix = "".join(secrets.choice(_ID_ALPHABET) for _ in range(_ID_SUFFIX_LEN))
    year = datetime.now(timezone.utc).year
    return f"{prefix}{year}-W{ward_num}-{suffix}"


class MediaValidationError(Exception):
    """Raised when an incoming WhatsApp media fails validation rules."""
    pass


class RetryableWhatsAppError(Exception):
    """Raised when Meta is temporarily unavailable and webhook redelivery is useful."""
    pass


def _is_trusted_meta_media_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        hostname = (parsed.hostname or "").lower().rstrip(".")
        trusted_domain = (
            hostname == "lookaside.fbsbx.com"
            or hostname.endswith(".fbcdn.net")
        )
        return (
            parsed.scheme == "https"
            and trusted_domain
            and parsed.username is None
            and parsed.password is None
            and parsed.port in (None, 443)
            and not parsed.fragment
        )
    except ValueError:
        return False


def validate_image_content(
    content: bytes,
    declared_mime_type: str = None,
    max_size: int = None
) -> tuple[str, str]:
    """
    Validates binary content against size limits, supported MIME types, and file magic numbers.
    Returns (detected_mime_type, file_extension).
    Allowed formats: JPEG (image/jpeg), PNG (image/png), WebP (image/webp).
    """
    if not content:
        raise MediaValidationError("Empty media file received")

    size_limit = max_size if max_size is not None else config.MAX_UPLOAD_SIZE
    if len(content) > size_limit:
        raise MediaValidationError(f"File size ({len(content)} bytes) exceeds maximum limit of {size_limit} bytes")

    if len(content) < 12:
        raise MediaValidationError("Corrupted or truncated image content (less than 12 bytes)")

    # Magic byte inspection
    detected_mime = None
    ext = None

    if content[:3] == b"\xff\xd8\xff":
        detected_mime = "image/jpeg"
        ext = ".jpg"
    elif content[:8] == b"\x89PNG\r\n\x1a\n":
        detected_mime = "image/png"
        ext = ".png"
    elif content[:4] == b"RIFF" and content[8:12] == b"WEBP":
        detected_mime = "image/webp"
        ext = ".webp"
    else:
        raise MediaValidationError("Unsupported image format. Allowed formats: JPEG, PNG, WebP.")

    # Validate declared MIME type from Meta metadata if supplied
    if declared_mime_type:
        norm_declared = declared_mime_type.strip().lower()
        allowed_mimes = {"image/jpeg", "image/jpg", "image/png", "image/webp"}
        if norm_declared not in allowed_mimes:
            raise MediaValidationError(f"Declared MIME type '{declared_mime_type}' is not an allowed image format.")

        # Check agreement between declared and binary magic bytes
        if norm_declared in ("image/jpeg", "image/jpg") and detected_mime != "image/jpeg":
            raise MediaValidationError("Image binary format does not match declared JPEG MIME type.")
        elif norm_declared == "image/png" and detected_mime != "image/png":
            raise MediaValidationError("Image binary format does not match declared PNG MIME type.")
        elif norm_declared == "image/webp" and detected_mime != "image/webp":
            raise MediaValidationError("Image binary format does not match declared WebP MIME type.")

    return detected_mime, ext


# ---------------------------------------------------------------------------
# Bilingual UI Strings — EcoPulse AI · Dhule Municipal Waste Management
# ---------------------------------------------------------------------------
from server.services.whatsapp_templates import WhatsAppTemplates, build_response_templates


def _build_texts() -> dict:
    """Return bilingual UI copy for Dhule Municipal Corporation via WhatsAppTemplates."""
    return build_response_templates()


class WhatsAppService:

    @staticmethod
    def normalize_phone(phone: str) -> str:
        """Normalize phone numbers by removing spaces, dashes, and leading plus."""
        if not phone:
            return ""
        cleaned = re.sub(r'[^0-9]', '', str(phone))
        # Ensure 10-digit Indian numbers get country code 91
        if len(cleaned) == 10:
            cleaned = '91' + cleaned
        return cleaned

    @staticmethod
    def get_or_create_citizen(db: Session, phone: str) -> WhatsAppCitizen:
        normalized = WhatsAppService.normalize_phone(phone)
        citizen = db.query(WhatsAppCitizen).filter(WhatsAppCitizen.phone_number == normalized).first()
        if not citizen:
            citizen = WhatsAppCitizen(
                phone_number=normalized,
                full_name="Dhule Citizen",
                ward=None,
                household_id=None,
                is_authorized=False,
                preferred_language=None,          # triggers AWAITING_LANGUAGE flow
                eco_coins=0,
                conversation_state="AWAITING_LANGUAGE"
            )
            db.add(citizen)
            db.commit()
            db.refresh(citizen)
        elif citizen.full_name in {"Shirpur Resident", "Dhule Citizen"}:
            citizen.full_name = "WhatsApp Citizen"
            db.commit()
        return citizen

    @staticmethod
    def find_matching_citizen_user(db: Session, sender_phone: str) -> Optional[User]:
        if not sender_phone:
            return None
        norm = WhatsAppService.normalize_phone(sender_phone)
        if not norm or len(norm) < 10:
            return None

        candidate_phones = {norm, f"+{norm}"}
        if norm.startswith("91") and len(norm) == 12:
            local_10 = norm[2:]
            candidate_phones.add(local_10)
            candidate_phones.add(f"+91{local_10}")

        matches = db.query(User).filter(
            User.phone.in_(candidate_phones),
            User.role == "citizen",
            User.is_active == True
        ).all()

        valid_matches = [
            u for u in matches
            if u.phone and u.phone.strip() and u.phone in candidate_phones
        ]

        if len(valid_matches) == 1:
            return valid_matches[0]
        elif len(valid_matches) > 1:
            logger.warning("[WHATSAPP IDENTITY] Ambiguous citizen phone match (%d accounts).", len(valid_matches))
            return None
        return None

    @staticmethod
    def authoritative_linked_citizen_ward(
        citizen: WhatsAppCitizen, citizen_user: Optional[User]
    ) -> Optional[str]:
        """Return the server-side profile ward only for a linked WhatsApp identity.

        Legacy QR values and WhatsAppCitizen.ward can originate from user input,
        so they are never an assignment authority.
        """
        if not citizen.user_id or not citizen_user or citizen_user.id != citizen.user_id:
            return None
        ward = (citizen_user.ward or "").strip()
        if not ward or ward.casefold() == "unassigned":
            return None
        return ward

    @staticmethod
    def select_eligible_driver(db: Session, complaint_ward: Optional[str] = None) -> Optional[User]:
        """
        Selects an eligible registered driver using deterministic least-active-workload.
        Workload = count of tasks with status 'Pending' or 'In Progress'.
        Ties are broken deterministically by driver.id ascending.
        Returns None if no eligible driver is available.
        """
        requested_ward = (complaint_ward or "").strip()
        if not requested_ward:
            logger.warning(
                "[DRIVER ASSIGNMENT] No validated complaint ward; leaving complaint unassigned."
            )
            return None

        ward_key = requested_ward.casefold()
        eligible_drivers = db.query(User).filter(
            User.role == "driver",
            User.is_active.is_(True),
            User.is_locked.is_(False),
            User.is_verified.is_(True),
            User.account_status == "active",
            User.ward.is_not(None),
            func.trim(User.ward) != "",
            func.lower(func.trim(User.ward)) == ward_key,
        ).all()

        if not eligible_drivers:
            logger.info(
                "[DRIVER ASSIGNMENT] No active, verified Driver for complaint ward '%s'; leaving complaint unassigned.",
                requested_ward,
            )
            return None

        # Calculate active workload for each eligible driver
        driver_workloads = []
        for d in eligible_drivers:
            # Strictly ensure driver role
            if d.role != "driver":
                continue
            active_task_count = db.query(DriverTask).filter(
                DriverTask.driver_id == d.id,
                DriverTask.status.in_([
                    "Pending", "Accepted", "In Progress", "Evidence Submitted",
                    "Pending Verification", "Requires Rework",
                ])
            ).count()
            driver_workloads.append((active_task_count, d.id, d))

        if not driver_workloads:
            return None

        # Sort by least active tasks first, then by driver id ascending (deterministic)
        driver_workloads.sort(key=lambda item: (item[0], item[1]))
        selected_driver = driver_workloads[0][2]
        logger.info(
            f"[DRIVER ASSIGNMENT] Selected driver {selected_driver.full_name} "
            f"(ID: {selected_driver.id}, ward: {selected_driver.ward}, active tasks: {driver_workloads[0][0]})"
        )
        return selected_driver


    @staticmethod
    def build_full_menu_text(citizen=None, db=None, lang: str = "mr") -> str:
        """Construct the complete 8-option full menu text matching reference layout.

        Visual structure:
        - Municipal Heading: EcoPulse AI — Municipal Services
        - Localized Greeting: नमस्कार! Hello! 👋
        - Account Info & EcoCoin Balance (where applicable)
        - Service Selection Prompt: Please select a service / कृपया सेवा निवडा:
        - Numbered Services 1–8 with icons
        - Quick actions section: ⚡ Quick actions / झटपट सेवा
        """
        is_mr = (lang or "mr").lower() == "mr"

        # 1. Municipal Heading
        heading = (
            "🏛️ *EcoPulse AI — Municipal Services / नागरी सेवा*"
            if not is_mr
            else "🏛️ *EcoPulse AI — नागरी सेवा / Municipal Services*"
        )

        # 2. Localized Greeting & Account Info
        c_name = ""
        if citizen and db:
            if getattr(citizen, "user_id", None):
                u_obj = db.query(User).filter(User.id == citizen.user_id).first()
                if u_obj and u_obj.full_name:
                    c_name = u_obj.full_name
            elif getattr(citizen, "full_name", None) and citizen.full_name != "Shirpur Resident":
                c_name = citizen.full_name

        coins = (getattr(citizen, "eco_coins", 0) or 0) if citizen else 0
        rupees = coins // 2

        if c_name:
            greeting = f"नमस्कार {c_name}! Hello! 👋" if is_mr else f"Hello {c_name}! नमस्कार! 👋"
            account_line = (
                f"✅ आपले EcoPulse खाते सक्रिय आहे.\n🪙 *ईको-कॉइन्स शिल्लक: {coins} गुण (₹{rupees} कर सवलत)*"
                if is_mr
                else f"✅ Your EcoPulse account is active.\n🪙 *EcoCoin Balance: {coins} pts (₹{rupees} rebate)*"
            )
        elif coins > 0:
            greeting = "नमस्कार! Hello! 👋"
            account_line = (
                f"🪙 *ईको-कॉइन्स शिल्लक: {coins} गुण (₹{rupees} कर सवलत)*"
                if is_mr
                else f"🪙 *EcoCoin Balance: {coins} pts (₹{rupees} rebate)*"
            )
        else:
            greeting = "नमस्कार! Hello! 👋"
            account_line = ""

        # 3. Prompt
        prompt = (
            "कृपया खालीलपैकी सेवा निवडा / Please select a service:"
            if is_mr
            else "Please select a service / कृपया खालीलपैकी सेवा निवडा:"
        )

        # 4. Numbered 1-8 Services
        if is_mr:
            services = (
                "1. 🗑️ कचरा नोंदवा / Report Waste\n"
                "2. ⚠️ सामान्य तक्रार / General Complaint\n"
                "3. 🚛 घंटागाडी ट्रॅकिंग / Garbage Vehicle Tracking\n"
                "4. 🗓️ कार्यक्रम नियोजन / Event Planning\n"
                "5. 🪙 इको-वॉलेट आणि रिवॉर्ड्स / EcoWallet & Rewards\n"
                "6. 📋 माझ्या तक्रारी / My Complaints\n"
                "7. 🏆 महापालिका सूचना / Municipal Notices\n"
                "8. ❓ मदत आणि भाषा / Help & Language"
            )
        else:
            services = (
                "1. 🗑️ Report Waste / कचरा नोंदवा\n"
                "2. ⚠️ General Complaint / सामान्य तक्रार\n"
                "3. 🚛 Garbage Vehicle Tracking / घंटागाडी ट्रॅकिंग\n"
                "4. 🗓️ Event Planning / कार्यक्रम नियोजन\n"
                "5. 🪙 EcoWallet & Rewards / इको-वॉलेट आणि रिवॉर्ड्स\n"
                "6. 📋 My Complaints / माझ्या तक्रारी\n"
                "7. 🏆 Municipal Notices / महापालिका सूचना\n"
                "8. ❓ Help & Language / मदत आणि भाषा"
            )

        # 5. Quick actions section
        quick_actions = (
            "⚡ *Quick actions / झटपट सेवा*\n"
            "👉 *क्रमांक (1-8) पाठवा किंवा खालील बटण दाबा:*"
            if is_mr
            else "⚡ *Quick actions / झटपट सेवा*\n"
            "👉 *Reply with a number (1-8) or select a quick action below:*"
        )

        parts = [heading, greeting]
        if account_line:
            parts.append(account_line)
        parts.append(prompt)
        parts.append(services)
        parts.append(quick_actions)

        return "\n\n".join(parts)


    @staticmethod
    def build_language_selection_interactive(body_text: Optional[str] = None) -> dict:
        """Construct a Meta WhatsApp Cloud API reply button payload for language selection.

        Presents two buttons: English (LANG_EN) and मराठी (LANG_MR).
        Sent to first-time citizens whose conversation_state == 'AWAITING_LANGUAGE'.
        """
        text = body_text or (
            "Welcome to EcoPulse AI 🏛️\n\n"
            "Choose your preferred language / कृपया भाषा निवडा"
        )
        return WhatsAppService.build_quick_buttons_interactive(
            body_text=text,
            buttons=[
                ("LANG_EN", "English"),
                ("LANG_MR", "मराठी"),
            ],
            header_text="EcoPulse AI",
            footer_text="Dhule Municipal Corporation"
        )

    @staticmethod
    def build_primary_buttons_interactive(lang: str = "mr", body_text: Optional[str] = None) -> dict:
        """Construct a Meta WhatsApp Cloud API reply button payload for the 3 primary service buttons.

        Titles are kept ≤ 20 characters to comply with Meta Cloud API limits.
        Sent after language selection and to returning users on the main menu.
        """
        is_mr = (lang or "mr").lower() == "mr"
        if not body_text:
            body_text = (
                "EcoPulse AI — नागरी सेवा\n\nआज आम्ही आपली कशी मदत करू शकतो?"
                if is_mr
                else "EcoPulse AI — Citizen Services\n\nHow can we assist you today?"
            )
        buttons = (
            [
                ("REPORT_WASTE",        "🗑️ कचरा नोंदवा"),
                ("GENERAL_COMPLAINT",   "💬 सामान्य तक्रार"),
                ("OPEN_FULL_MENU",      "📋 पूर्ण मेनू"),
            ]
            if is_mr
            else [
                ("REPORT_WASTE",        "🗑️ Report Waste"),
                ("GENERAL_COMPLAINT",   "💬 General Complaint"),
                ("OPEN_FULL_MENU",      "📋 Open Full Menu"),
            ]
        )
        footer = "धुळे महानगरपालिका" if is_mr else "Dhule Municipal Corporation"
        return WhatsAppService.build_quick_buttons_interactive(
            body_text=body_text,
            buttons=buttons,
            footer_text=footer
        )

    @staticmethod
    def send_meta_interactive_list(
        to_phone: str,
        body_text: str,
        button_label: str,
        sections: list,
        header_text: Optional[str] = None,
        footer_text: Optional[str] = None,
        fallback_text: Optional[str] = None
    ) -> dict:
        """Send a native Meta interactive list message with plain text fallback."""
        interactive = {
            "type": "list",
            "body": {"text": (body_text or "")[:1024]},
            "action": {
                "button": (button_label or "Menu")[:20],
                "sections": sections
            }
        }
        if header_text:
            interactive["header"] = {"type": "text", "text": header_text[:60]}
        if footer_text:
            interactive["footer"] = {"text": footer_text[:60]}
        return WhatsAppService.send_meta_whatsapp(
            to_phone=to_phone,
            message_text=fallback_text or body_text,
            interactive=interactive
        )

    @staticmethod
    def send_meta_interactive_buttons(
        to_phone: str,
        body_text: str,
        buttons: list,
        header_text: Optional[str] = None,
        footer_text: Optional[str] = None,
        fallback_text: Optional[str] = None
    ) -> dict:
        """Send native Meta quick-reply buttons (up to 3) with plain text fallback."""
        interactive = WhatsAppService.build_quick_buttons_interactive(
            body_text=body_text,
            buttons=buttons,
            header_text=header_text,
            footer_text=footer_text
        )
        return WhatsAppService.send_meta_whatsapp(
            to_phone=to_phone,
            message_text=fallback_text or body_text,
            interactive=interactive
        )

    @staticmethod
    def send_meta_whatsapp(
        to_phone: str,
        message_text: str,
        buttons: list = None,
        interactive: Optional[dict] = None
    ) -> dict:
        """Send message via official Meta WhatsApp Business Cloud API.

        Supports both traditional text messages and native interactive messages (lists and buttons).
        If interactive message delivery fails or is rejected, gracefully falls back to plain text.
        """
        token = config.WHATSAPP_TOKEN
        phone_id = config.WHATSAPP_PHONE_NUMBER_ID
        api_version = config.WHATSAPP_GRAPH_API_VERSION or "v20.0"

        if not token or not phone_id:
            logger.info("[MOCK META WHATSAPP] Outbound message simulated; provider credentials are not configured.")
            return {
                "status": "simulated",
                "type": "interactive" if interactive else "text",
                "interactive": interactive
            }

        url = f"https://graph.facebook.com/{api_version}/{phone_id}/messages"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }


    @staticmethod
    def build_main_menu_interactive(lang: str = "mr", greeting_text: str = "") -> dict:
        """Construct a Meta WhatsApp Cloud API interactive list message payload for the 8-option main menu."""
        is_mr = (lang or "mr").lower() == "mr"
        header_text = "🏛️ EcoPulse AI"
        footer_text = "धुळे महानगरपालिका" if is_mr else "Dhule Municipal Corporation"
        button_label = "मेनू उघडा" if is_mr else "Main Menu"
        section_title = "नागरी सेवा" if is_mr else "Civic Services"

        menu_rows = [
            {
                "id": "MENU_REPORT_WASTE",
                "title": "🗑️ कचरा / Report Waste",
                "description": "कचरा तक्रार नोंदवा / Report waste"
            },
            {
                "id": "MENU_GENERAL_COMPLAINT",
                "title": "⚠️ तक्रार / Complaint",
                "description": "सामान्य तक्रार / General complaint"
            },
            {
                "id": "MENU_VEHICLE_TRACKING",
                "title": "🚛 घंटागाडी / Tracking",
                "description": "घंटागाडी ट्रॅकिंग / Vehicle tracking"
            },
            {
                "id": "MENU_COLLECTION_SCHEDULE",
                "title": "📅 नियोजन / Event Plan",
                "description": "कार्यक्रम नियोजन / Event planning & registration"
            },
            {
                "id": "MENU_ECO_WALLET",
                "title": "🪙 इको-वॉलेट / Rewards",
                "description": "इको-वॉलेट आणि रिवॉर्ड्स / EcoWallet & rewards"
            },
            {
                "id": "MENU_MY_COMPLAINTS",
                "title": "📋 तक्रारी / Complaints",
                "description": "माझ्या तक्रारी तपासा / My complaints status"
            },
            {
                "id": "MENU_NOTICES",
                "title": "🏛️ सूचना / Notices",
                "description": "महानगरपालिका सूचना / Municipal notices"
            },
            {
                "id": "MENU_HELP_LANG",
                "title": "❓ मदत / Help & Lang",
                "description": "मदत व भाषा बदला / Help & change language"
            }
        ]

        body = (greeting_text or "").strip()
        if not body:
            body = (
                "🏛️ *इकोपल्स AI — धुळे महानगरपालिका*\nकृपया खालील मेनूमधून सेवा निवडा:"
                if is_mr
                else "🏛️ *EcoPulse AI — Dhule Municipal Services*\nPlease select a service from the menu:"
            )

        return {
            "type": "list",
            "header": {
                "type": "text",
                "text": header_text[:60]
            },
            "body": {
                "text": body[:1024]
            },
            "footer": {
                "text": footer_text[:60]
            },
            "action": {
                "button": button_label[:20],
                "sections": [
                    {
                        "title": section_title[:24],
                        "rows": [
                            {
                                "id": r["id"][:200],
                                "title": r["title"][:24],
                                "description": r["description"][:72]
                            }
                            for r in menu_rows
                        ]
                    }
                ]
            }
        }

    @staticmethod
    def build_location_request_interactive(prompt_text: str) -> dict:
        """Construct a Meta WhatsApp Cloud API location_request_message payload."""
        return {
            "type": "location_request_message",
            "body": {
                "text": (prompt_text or "")[:1024]
            },
            "action": {
                "name": "send_location"
            }
        }

    @staticmethod
    def send_meta_location_request(
        to_phone: str,
        body_text: str,
        fallback_text: Optional[str] = None
    ) -> dict:
        """Send a native Meta WhatsApp location_request_message with fallback."""
        interactive = WhatsAppService.build_location_request_interactive(body_text)
        return WhatsAppService.send_meta_whatsapp(
            to_phone,
            fallback_text or body_text,
            interactive=interactive
        )

    @staticmethod
    def build_event_categories_interactive(lang: str = "mr") -> dict:
        """Construct a Meta WhatsApp interactive list message for the 7 event categories."""
        is_mr = (lang or "mr").lower() == "mr"
        header_text = "🎉 EcoPulse AI — Events"
        footer_text = "धुळे महानगरपालिका" if is_mr else "Dhule Municipal Corporation"
        button_label = "श्रेणी निवडा" if is_mr else "Select Category"
        section_title = "कार्यक्रम प्रकार" if is_mr else "Event Categories"

        rows = [
            {
                "id": "EVENT_CAT_PUBLIC",
                "title": "🎉 सार्वजनिक / Public",
                "description": "सार्वजनिक कार्यक्रम / Public Event"
            },
            {
                "id": "EVENT_CAT_RELIGIOUS",
                "title": "🙏 धार्मिक / Religious",
                "description": "धार्मिक कार्यक्रम / Religious Event"
            },
            {
                "id": "EVENT_CAT_WEDDING",
                "title": "💍 लग्न / Wedding",
                "description": "लग्न समारंभ / Wedding"
            },
            {
                "id": "EVENT_CAT_FESTIVAL",
                "title": "🎊 उत्सव / Festival",
                "description": "उत्सव / Festival"
            },
            {
                "id": "EVENT_CAT_SCHOOL",
                "title": "🏫 शाळा/कॉलेज / School",
                "description": "कॉलेज किंवा शाळेचा कार्यक्रम / College or School Event"
            },
            {
                "id": "EVENT_CAT_CLEANUP",
                "title": "🧹 स्वच्छता / Clean-up",
                "description": "स्वच्छता अभियान / Clean-up Drive"
            },
            {
                "id": "EVENT_CAT_OTHER",
                "title": "📌 इतर / Other",
                "description": "इतर कार्यक्रम / Other Event"
            }
        ]

        return {
            "type": "list",
            "header": {
                "type": "text",
                "text": header_text[:60]
            },
            "body": {
                "text": "कृपया कार्यक्रमाचा प्रकार निवडा / Please select the event category:"[:1024]
            },
            "footer": {
                "text": footer_text[:60]
            },
            "action": {
                "button": button_label[:20],
                "sections": [
                    {
                        "title": section_title[:24],
                        "rows": rows
                    }
                ]
            }
        }

    @staticmethod
    def parse_and_validate_event_date(date_str: str) -> tuple[bool, Optional[date], Optional[str]]:
        """Validate event date in DD/MM/YYYY format and reject past dates."""
        cleaned = (date_str or "").strip()
        match = re.match(r'^\s*(\d{1,2})[/-](\d{1,2})[/-](\d{4})\s*$', cleaned)
        if not match:
            return False, None, "Invalid format. Expected DD/MM/YYYY (e.g. 25/12/2026)."
        try:
            day, month, year = int(match.group(1)), int(match.group(2)), int(match.group(3))
            parsed = date(year, month, day)
        except (ValueError, OverflowError):
            return False, None, "Invalid calendar date."
        today = datetime.now(timezone.utc).date()
        if parsed < today:
            return False, None, "Event date cannot be in the past."
        return True, parsed, None

    @staticmethod
    def parse_and_validate_event_time(time_str: str) -> tuple[bool, Optional[str], Optional[str]]:
        """Validate event time in 12-hour or 24-hour format."""
        cleaned = (time_str or "").strip()
        formats = [
            "%I:%M %p",
            "%I:%M%p",
            "%I %p",
            "%I%p",
            "%H:%M",
            "%H",
        ]
        for fmt in formats:
            try:
                t = datetime.strptime(cleaned.upper(), fmt).time()
                return True, t.strftime("%I:%M %p"), None
            except ValueError:
                pass
        return False, None, "Invalid time format. Example: 06:00 PM or 18:00."

    @staticmethod
    def build_quick_buttons_interactive(
        body_text: str,
        buttons: list,
        header_text: Optional[str] = None,
        footer_text: Optional[str] = None
    ) -> dict:
        """Construct a Meta WhatsApp Cloud API reply button interactive payload (up to 3 buttons)."""
        clean_buttons = []
        for btn in buttons[:3]:
            if isinstance(btn, (list, tuple)) and len(btn) >= 2:
                btn_id, btn_title = str(btn[0]), str(btn[1])
            elif isinstance(btn, dict):
                btn_id = str(btn.get("id", ""))
                btn_title = str(btn.get("title", ""))
            else:
                continue
            clean_buttons.append({
                "type": "reply",
                "reply": {
                    "id": btn_id[:256],
                    "title": btn_title[:20]
                }
            })

        interactive = {
            "type": "button",
            "body": {"text": (body_text or "")[:1024]},
            "action": {"buttons": clean_buttons}
        }
        if header_text:
            interactive["header"] = {"type": "text", "text": header_text[:60]}
        if footer_text:
            interactive["footer"] = {"text": footer_text[:60]}
        return interactive

    @staticmethod
    def send_meta_interactive_list(
        to_phone: str,
        body_text: str,
        button_label: str,
        sections: list,
        header_text: Optional[str] = None,
        footer_text: Optional[str] = None,
        fallback_text: Optional[str] = None
    ) -> dict:
        """Send a native Meta interactive list message with plain text fallback."""
        interactive = {
            "type": "list",
            "body": {"text": (body_text or "")[:1024]},
            "action": {
                "button": (button_label or "Menu")[:20],
                "sections": sections
            }
        }
        if header_text:
            interactive["header"] = {"type": "text", "text": header_text[:60]}
        if footer_text:
            interactive["footer"] = {"text": footer_text[:60]}

        return WhatsAppService.send_meta_whatsapp(
            to_phone,
            fallback_text or body_text,
            interactive=interactive
        )

    @staticmethod
    def build_flow_interactive(
        body_text: str,
        flow_id: str,
        flow_cta: str,
        flow_token: str,
        mode: str = "published",
        flow_action: str = "navigate",
        screen: Optional[str] = None,
        header_text: Optional[str] = None,
        footer_text: Optional[str] = None,
    ) -> dict:
        """Build a Meta WhatsApp Cloud API interactive Flow message payload."""
        parameters: dict = {
            "flow_message_version": "3",
            "flow_token": flow_token,
            "flow_id": str(flow_id),
            "flow_cta": (flow_cta or "Open")[:20],
            "flow_action": flow_action if flow_action in {"navigate", "data_exchange"} else "navigate",
        }
        if mode in {"draft", "published"}:
            parameters["mode"] = mode
        if parameters["flow_action"] == "navigate" and screen:
            parameters["flow_action_payload"] = {"screen": screen}

        interactive: dict = {
            "type": "flow",
            "body": {"text": (body_text or "")[:1024]},
            "action": {
                "name": "flow",
                "parameters": parameters,
            },
        }
        if header_text:
            interactive["header"] = {"type": "text", "text": header_text[:60]}
        if footer_text:
            interactive["footer"] = {"text": footer_text[:60]}
        return interactive

    @staticmethod
    def send_meta_flow(
        to_phone: str,
        body_text: str,
        flow_id: str,
        flow_cta: str,
        flow_token: str,
        mode: str = "published",
        flow_action: str = "navigate",
        screen: Optional[str] = None,
        header_text: Optional[str] = None,
        footer_text: Optional[str] = None,
        fallback_text: Optional[str] = None,
    ) -> dict:
        """Send a published Meta WhatsApp Flow message via the existing Cloud API helper."""
        interactive = WhatsAppService.build_flow_interactive(
            body_text=body_text,
            flow_id=flow_id,
            flow_cta=flow_cta,
            flow_token=flow_token,
            mode=mode,
            flow_action=flow_action,
            screen=screen,
            header_text=header_text,
            footer_text=footer_text,
        )
        return WhatsAppService.send_meta_whatsapp(
            to_phone,
            fallback_text or body_text,
            interactive=interactive,
        )

    @staticmethod
    def _extract_coords_from_maps_link(maps_url: str) -> tuple[Optional[float], Optional[float]]:
        """Extract finite (lat, lng) coordinates from a Google Maps URL without network I/O."""
        if not maps_url:
            return None, None
        parsed = urlsplit(maps_url)
        if parsed.scheme.lower() not in {"http", "https"}:
            return None, None
        for pattern in (
            r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)",
            r"[?&](?:q|ll|destination)=(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)",
        ):
            match = re.search(pattern, maps_url)
            if match:
                try:
                    lat_v, lng_v = float(match.group(1)), float(match.group(2))
                    if math.isfinite(lat_v) and math.isfinite(lng_v) and -90.0 <= lat_v <= 90.0 and -180.0 <= lng_v <= 180.0:
                        return lat_v, lng_v
                except (TypeError, ValueError):
                    return None, None
        return None, None

    @staticmethod
    def _is_valid_google_maps_url(maps_url: str) -> bool:
        """Return True only for HTTP/HTTPS URLs pointing to recognized Google Maps hosts/paths."""
        if not maps_url or not isinstance(maps_url, str):
            return False
        trimmed = maps_url.strip()
        if not trimmed or any(ch.isspace() for ch in trimmed):
            return False
        parsed = urlsplit(trimmed)
        if parsed.scheme.lower() not in {"http", "https"}:
            return False
        host = (parsed.hostname or "").lower()
        path = (parsed.path or "").lower()
        if host in {"maps.app.goo.gl", "maps.google.com", "maps.google.co.in"}:
            return True
        if host == "goo.gl" and path.startswith("/maps"):
            return True
        if host in {"google.com", "www.google.com", "google.co.in", "www.google.co.in"} and path.startswith("/maps"):
            return True
        return False

    @staticmethod
    def _convert_12h_to_24h(hour_raw: str, minute_raw: str, period_raw: str) -> tuple[Optional[str], Optional[str]]:
        """Convert split 12-hour selector values into strict 24-hour ``HH:MM``.

        Allowed values:
        - hour: ``01``..``12`` (or ``1``..``12`` normalized? strict ``01``..``12`` matching dropdown IDs)
        - minute: ``00``, ``15``, ``30``, ``45``
        - period: ``AM``, ``PM`` (case-insensitive)
        """
        hour_str = str(hour_raw or "").strip()
        minute_str = str(minute_raw or "").strip()
        period_str = str(period_raw or "").strip().upper()

        if hour_str not in {f"{h:02d}" for h in range(1, 13)}:
            return None, "invalid_hour"
        if minute_str not in {"00", "15", "30", "45"}:
            return None, "invalid_minute"
        if period_str not in {"AM", "PM"}:
            return None, "invalid_period"

        hour_12 = int(hour_str)
        if period_str == "AM":
            hour_24 = 0 if hour_12 == 12 else hour_12
        else:
            hour_24 = 12 if hour_12 == 12 else hour_12 + 12

        return f"{hour_24:02d}:{minute_str}", None

    @staticmethod
    def _parse_hhmm_minutes(raw_time: str) -> Optional[int]:
        """Parse a strict 24-hour HH:MM time string into minutes since midnight."""
        if not raw_time:
            return None
        match = re.fullmatch(r"([01]\d|2[0-3]):([0-5]\d)", raw_time.strip())
        if not match:
            return None
        return int(match.group(1)) * 60 + int(match.group(2))

    @staticmethod
    def _parse_flow_date(raw_date) -> Optional[date]:
        """Parse Meta Flow date strings (ISO, DD/MM/YYYY, DD-MM-YYYY) or epoch timestamps.

        Epoch timestamp semantics:
        Meta's ``DatePicker`` returns epoch milliseconds representing the selected
        calendar date. Converting in ``Asia/Kolkata`` (UTC+05:30) safely preserves
        the selected Indian calendar date for both UTC-midnight timestamps
        (``00:00Z`` -> ``05:30 IST``, same date) and IST-local-midnight
        timestamps (``18:30Z`` previous day -> ``00:00 IST``, intended date),
        as well as afternoon selections.
        """
        if raw_date is None:
            return None
        if isinstance(raw_date, (int, float)) and not isinstance(raw_date, bool):
            ts = float(raw_date)
            if ts > 1e11:  # milliseconds
                ts /= 1000.0
            try:
                return datetime.fromtimestamp(ts, tz=_IST_TZ).date()
            except (OverflowError, OSError, ValueError):
                return None
        text_val = str(raw_date).strip()
        if not text_val:
            return None
        if re.fullmatch(r"\d{10,13}", text_val):
            ts = float(text_val)
            if len(text_val) >= 12:
                ts /= 1000.0
            try:
                return datetime.fromtimestamp(ts, tz=_IST_TZ).date()
            except (OverflowError, OSError, ValueError):
                return None
        for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y"):
            try:
                return datetime.strptime(text_val, fmt).date()
            except (ValueError, TypeError):
                continue
        return None

    @staticmethod
    def _normalize_flow_payload(flow_response: dict) -> dict:
        """Unwrap nested Meta Flow response containers and normalize keys to snake_case."""
        current = flow_response
        for wrapper in ("data", "response", "payload"):
            if isinstance(current.get(wrapper), dict) and len(current) == 1:
                current = current[wrapper]
        normalized: dict = {}
        for key, value in current.items():
            raw_key = str(key).strip().lower()
            # Strip Meta Flow Builder screen prefixes like "screen_0_event_type_0"
            raw_key = re.sub(r"^screen_\d+_", "", raw_key)
            raw_key = re.sub(r"_\d+$", "", raw_key)
            clean_key = re.sub(r"[\s\-]+", "_", raw_key).strip("_")
            normalized[clean_key] = value
        return normalized

    @staticmethod
    def _extract_outbound_message_id(send_result: Optional[dict]) -> Optional[str]:
        """Extract Meta outbound wamid from send_meta_whatsapp / send_meta_location_request response."""
        if not isinstance(send_result, dict):
            return None
        messages = send_result.get("messages")
        if isinstance(messages, list) and messages and isinstance(messages[0], dict):
            msg_id = (messages[0].get("id") or "").strip()
            return msg_id or None
        msg_id = (send_result.get("message_id") or "").strip()
        return msg_id or None

    @staticmethod
    def handle_event_location_submission(
        db: Session,
        citizen: WhatsAppCitizen,
        latitude=None,
        longitude=None,
        location_name: Optional[str] = None,
        location_address: Optional[str] = None,
        message_id: Optional[str] = None,
        context_message_id: Optional[str] = None,
        lang: str = "mr",
        strings: Optional[dict] = None,
    ) -> Optional[dict]:
        """Correlate and persist an incoming native WhatsApp location for a pending EventReport.

        Returns None when the location does not correspond to any Event Planning
        location request (so callers can let the existing waste-complaint flow handle it).
        """
        if strings is None:
            all_texts = _build_texts()
            strings = all_texts.get(lang, all_texts["mr"])

        now = datetime.now(timezone.utc)

        def _format_confirmed(evt: EventReport) -> str:
            time_display = f"{evt.event_time} - {evt.end_time}" if evt.end_time else evt.event_time
            cleaning_display = evt.cleaning_required or "Not Specified"
            maps_display = evt.maps_url or (
                f"https://www.google.com/maps?q={evt.latitude},{evt.longitude}"
                if evt.latitude is not None and evt.longitude is not None
                else ""
            )
            return strings["event_flow_location_confirmed"].format(
                reference_id=evt.reference_id,
                category=evt.category,
                event_date=evt.event_date.isoformat() if evt.event_date else "",
                event_time=time_display,
                cleaning=cleaning_display,
                location=evt.location_address,
                maps_url=maps_display,
            )

        # 1. Idempotency: duplicate webhook delivery of the same location message_id
        if message_id:
            already = db.query(EventReport).filter(
                EventReport.location_message_id == message_id,
                EventReport.whatsapp_citizen_id == citizen.id,
            ).first()
            if already:
                reply = _format_confirmed(already)
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {
                    "status": "event_confirmed",
                    "reference_id": already.reference_id,
                    "reply": reply,
                    "recovered": True,
                }

        # 2. Exact correlation using Meta context.id -> location_request_message_id
        target_event: Optional[EventReport] = None
        if context_message_id:
            target_event = db.query(EventReport).filter(
                EventReport.location_request_message_id == context_message_id,
                EventReport.whatsapp_citizen_id == citizen.id,
            ).first()
            if target_event is None:
                return None
        else:
            # No context.id: only fall back to pending events when NOT in waste AWAITING_LOCATION
            if citizen.conversation_state == "AWAITING_LOCATION":
                return None
            pending_events = db.query(EventReport).filter(
                EventReport.whatsapp_citizen_id == citizen.id,
                EventReport.status == "awaiting_location",
            ).order_by(EventReport.id.desc()).all()
            if not pending_events:
                return None
            if len(pending_events) > 1:
                reply = strings["event_flow_location_ambiguous"]
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {"status": "event_location_ambiguous", "reply": reply}
            target_event = pending_events[0]

        # 3. Already confirmed event replied to again
        if target_event.status == "confirmed":
            reply = _format_confirmed(target_event)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
            return {
                "status": "event_confirmed",
                "reference_id": target_event.reference_id,
                "reply": reply,
                "recovered": True,
            }

        # 4. Expiration check
        expires_at = target_event.location_expires_at
        if expires_at is not None:
            if expires_at.tzinfo is None:
                expires_at = expires_at.replace(tzinfo=timezone.utc)
            if expires_at < now or target_event.status == "location_expired":
                if target_event.status != "location_expired":
                    target_event.status = "location_expired"
                    db.commit()
                reply = strings["event_flow_location_expired"].format(reference_id=target_event.reference_id)
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {
                    "status": "event_location_expired",
                    "reference_id": target_event.reference_id,
                    "reply": reply,
                }
        elif target_event.status == "location_expired":
            reply = strings["event_flow_location_expired"].format(reference_id=target_event.reference_id)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
            return {
                "status": "event_location_expired",
                "reference_id": target_event.reference_id,
                "reply": reply,
            }

        # 5. Validate coordinates strictly
        try:
            lat_val = float(latitude)
            lng_val = float(longitude)
            valid_coords = (
                math.isfinite(lat_val)
                and math.isfinite(lng_val)
                and -90.0 <= lat_val <= 90.0
                and -180.0 <= lng_val <= 180.0
            )
        except (TypeError, ValueError):
            valid_coords = False

        if not valid_coords:
            reply = strings["event_flow_location_invalid"]
            send_res = WhatsAppService.send_meta_location_request(citizen.phone_number, reply)
            new_req_id = WhatsAppService._extract_outbound_message_id(send_res)
            if new_req_id and new_req_id != target_event.location_request_message_id:
                target_event.location_request_message_id = new_req_id
                db.commit()
            return {
                "status": "event_location_invalid",
                "reference_id": target_event.reference_id,
                "reply": reply,
            }

        # 6. Persist confirmed venue location & auto-generated Google Maps URL
        clean_name = (str(location_name).strip()[:255]) if location_name and str(location_name).strip() else None
        explicit_parts = [
            str(p).strip() for p in (location_name, location_address)
            if p and str(p).strip()
        ]
        if explicit_parts:
            resolved_address = f"{', '.join(explicit_parts)} ({lat_val:.6f}, {lng_val:.6f})"[:512]
        else:
            resolved_address = f"Shared via WhatsApp ({lat_val:.6f}, {lng_val:.6f})"

        maps_url = f"https://www.google.com/maps?q={lat_val},{lng_val}"
        target_event.latitude = lat_val
        target_event.longitude = lng_val
        target_event.location_name = clean_name
        target_event.location_address = resolved_address
        target_event.maps_url = maps_url
        target_event.location_message_id = message_id or None
        target_event.location_received_at = now
        target_event.status = "confirmed"
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            if message_id:
                existing = db.query(EventReport).filter(
                    EventReport.location_message_id == message_id
                ).first()
                if existing:
                    reply = _format_confirmed(existing)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                    return {
                        "status": "event_confirmed",
                        "reference_id": existing.reference_id,
                        "reply": reply,
                        "recovered": True,
                    }
            raise

        reply = _format_confirmed(target_event)
        WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
        return {
            "status": "event_confirmed",
            "reference_id": target_event.reference_id,
            "maps_url": maps_url,
            "reply": reply,
        }

    @staticmethod
    def handle_event_flow_submission(
        db: Session,
        citizen: WhatsAppCitizen,
        flow_response: dict,
        message_id: Optional[str] = None,
        lang: str = "mr",
        strings: Optional[dict] = None,
    ) -> dict:
        """Validate, deduplicate, and persist a completed Event Planning Flow submission.

        Aligned to Flow ``EcoPulse AI – Event Registration`` (Flow ID ``1766727588136722``):
        1. Event Type (event_type)
        2. Event Date (event_date) — ISO, DD/MM/YYYY, DD-MM-YYYY, or DatePicker epoch ms
        3. Start Time (start_time) — 24-hour HH:MM
        4. End Time (end_time) — 24-hour HH:MM, must be later than Start Time when provided
        5. Cleaning Required (cleaning_required)
        6. Venue Address (venue_address)
        7. Google Maps Location Link (google_maps_link) — required valid HTTP/HTTPS Google Maps URL
        """
        if strings is None:
            all_texts = _build_texts()
            strings = all_texts.get(lang, all_texts["mr"])

        allowed_cleaning_options = {
            "before event": "Before Event",
            "before_event": "Before Event",
            "before": "Before Event",
            "after event": "After Event",
            "after_event": "After Event",
            "after": "After Event",
            "both (before & after)": "Both (Before & After)",
            "both": "Both (Before & After)",
            "both_before_after": "Both (Before & After)",
            "not required": "Not Required",
            "not_required": "Not Required",
            "none": "Not Required",
        }

        def _reject(reason: str, en_msg: str, mr_msg: str) -> dict:
            detail = f"{mr_msg}\n{en_msg}" if lang == "mr" else f"{en_msg}\n{mr_msg}"
            reply = f"{strings['event_flow_invalid']}\n\n• {detail}"
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
            return {"status": "event_flow_invalid", "reason": reason, "reply": reply}

        # Idempotency guard: replay of the same message_id returns existing record
        if message_id:
            existing_evt = db.query(EventReport).filter(
                EventReport.source_message_id == message_id
            ).first()
            if existing_evt:
                dup_reply = strings["event_flow_duplicate"].format(reference_id=existing_evt.reference_id)
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, dup_reply)
                return {
                    "status": "event_flow_duplicate",
                    "reference_id": existing_evt.reference_id,
                    "reply": dup_reply,
                }

        if not isinstance(flow_response, dict) or flow_response.get("_invalid"):
            return _reject(
                "malformed_payload",
                "Form response could not be read. Please submit again.",
                "फॉर्मची माहिती वाचता आली नाही. कृपया पुन्हा सबमिट करा.",
            )

        data = WhatsAppService._normalize_flow_payload(flow_response)

        def _pick(*keys):
            for k in keys:
                val = data.get(k)
                if val is not None and str(val).strip() != "":
                    return val
            return ""

        raw_category = _pick("event_type", "category", "event_category", "type")
        raw_date = _pick("event_date", "date")
        raw_start_time = _pick("start_time", "event_time", "time", "from_time")
        raw_end_time = _pick("end_time", "to_time")
        raw_start_hour = _pick("start_hour")
        raw_start_minute = _pick("start_minute")
        raw_start_period = _pick("start_period")
        raw_end_hour = _pick("end_hour")
        raw_end_minute = _pick("end_minute")
        raw_end_period = _pick("end_period")
        has_any_split_time = any(
            str(v).strip() != ""
            for v in (
                raw_start_hour, raw_start_minute, raw_start_period,
                raw_end_hour, raw_end_minute, raw_end_period,
            )
        )
        raw_cleaning = _pick("cleaning_required", "cleaning", "cleaning_requirement")
        raw_venue = _pick("venue_address", "location_address", "location", "address", "venue")
        raw_maps_link = _pick(
            "google_maps_link",
            "google_maps_location_link",
            "google_maps_url",
            "maps_link",
            "map_link",
            "location_link",
        )

        # Explicit backward-compatible version detection via citizen-bound flow_token.
        # Format: evflow_(v1|v2)_<citizen_id>_<hex>
        # - Valid evflow_v1_<citizen.id>_* (legacy Flow 1766727588136722): Maps link optional, legacy HH:MM supported.
        # - Valid evflow_v2_<citizen.id>_*: requires Maps link; accepts either all 6 split time fields
        #   OR strict 24-hour HH:MM start_time/end_time. Partial split fields are rejected.
        # - Absent token: strict Maps link; accepts split fields (all 6) or legacy HH:MM if no split fields present.
        # - Mismatched citizen ID or malformed token: reject explicitly.
        token_pattern = re.compile(r"^evflow_(v1|v2)_(\d+)_[0-9a-f]{8,32}$")
        submitted_token = str(data.get("flow_token") or flow_response.get("flow_token") or "").strip()
        pending_token = ""
        pending_flow_id = ""
        if citizen.pending_complaint_data:
            try:
                pending_obj = json.loads(citizen.pending_complaint_data)
                if isinstance(pending_obj, dict) and pending_obj.get("flow") == "event_flow":
                    pending_token = str(pending_obj.get("flow_token") or "").strip()
                    pending_flow_id = str(pending_obj.get("flow_id") or "").strip()
            except (ValueError, TypeError):
                pass

        is_explicit_v2 = False
        if submitted_token:
            match = token_pattern.fullmatch(submitted_token)
            if not match or int(match.group(2)) != int(citizen.id):
                return _reject(
                    "invalid_flow_token",
                    "Invalid or expired Event Planning session. Please open Event Planning from the menu and submit again.",
                    "अवैध किंवा कालबाह्य सत्र. कृपया मेनूमधून 'कार्यक्रम नियोजन' पुन्हा उघडून सबमिट करा.",
                )
            is_explicit_v2 = match.group(1) == "v2"
            require_maps_link = is_explicit_v2
        elif pending_token:
            pending_match = token_pattern.fullmatch(pending_token)
            if (
                pending_match
                and int(pending_match.group(2)) == int(citizen.id)
                and pending_match.group(1) == "v1"
                and pending_flow_id == _LEGACY_EVENT_FLOW_ID
            ):
                require_maps_link = False
            else:
                require_maps_link = True
        else:
            require_maps_link = True

        use_split_time = has_any_split_time

        category = str(raw_category).strip()[:80]
        start_time = str(raw_start_time).strip()[:8]
        end_time = str(raw_end_time).strip()[:8]
        cleaning_raw = str(raw_cleaning).strip()
        venue_address = str(raw_venue).strip()
        maps_link = str(raw_maps_link).strip()

        # New native-location Flow mode: when venue_address and google_maps_link are both omitted,
        # persist the EventReport as awaiting_location and send a native WhatsApp location request.
        # Legacy submissions that include venue_address preserve the existing direct-persistence path.
        use_native_location = not venue_address and not maps_link

        missing_fields = []
        if not category:
            missing_fields.append(("Event Type", "कार्यक्रमाचा प्रकार"))
        if raw_date == "" or raw_date is None:
            missing_fields.append(("Event Date", "कार्यक्रमाचा दिनांक"))
        if use_split_time:
            if not str(raw_start_hour).strip():
                missing_fields.append(("Start Hour", "सुरुवातीचा तास"))
            if not str(raw_start_minute).strip():
                missing_fields.append(("Start Minute", "सुरुवातीचे मिनिट"))
            if not str(raw_start_period).strip():
                missing_fields.append(("Start AM/PM", "सुरुवातीचा AM/PM"))
            if not str(raw_end_hour).strip():
                missing_fields.append(("End Hour", "समाप्तीचा तास"))
            if not str(raw_end_minute).strip():
                missing_fields.append(("End Minute", "समाप्तीचे मिनिट"))
            if not str(raw_end_period).strip():
                missing_fields.append(("End AM/PM", "समाप्तीचा AM/PM"))
        else:
            if not start_time:
                missing_fields.append(("Start Time", "सुरुवातीची वेळ"))
            if not end_time:
                missing_fields.append(("End Time", "समाप्तीची वेळ"))
        if not use_native_location:
            if not venue_address:
                missing_fields.append(("Venue Address", "कार्यक्रमाचा पत्ता"))
            if require_maps_link and not maps_link:
                missing_fields.append(("Google Maps Location Link", "Google Maps स्थान लिंक"))

        if missing_fields:
            en_list = ", ".join(en for en, _ in missing_fields)
            mr_list = ", ".join(mr for _, mr in missing_fields)
            return _reject(
                "missing_required_fields",
                f"Missing required field(s): {en_list}.",
                f"आवश्यक माहिती अपूर्ण आहे: {mr_list}.",
            )

        parsed_date = WhatsAppService._parse_flow_date(raw_date)
        if parsed_date is None or parsed_date < datetime.now(_IST_TZ).date():
            return _reject(
                "invalid_event_date",
                "Event Date must be a valid today or future date.",
                "कार्यक्रमाचा दिनांक आजचा किंवा भविष्यातील वैध दिनांक असावा.",
            )

        if use_split_time:
            converted_start, start_err = WhatsAppService._convert_12h_to_24h(
                raw_start_hour, raw_start_minute, raw_start_period
            )
            if start_err:
                return _reject(
                    f"invalid_start_{start_err.split('_', 1)[1]}",
                    "Start Time must use valid Hour (01-12), Minute (00/15/30/45), and AM/PM.",
                    "सुरुवातीच्या वेळेसाठी वैध तास (01-12), मिनिट (00/15/30/45) आणि AM/PM निवडा.",
                )
            converted_end, end_err = WhatsAppService._convert_12h_to_24h(
                raw_end_hour, raw_end_minute, raw_end_period
            )
            if end_err:
                return _reject(
                    f"invalid_end_{end_err.split('_', 1)[1]}",
                    "End Time must use valid Hour (01-12), Minute (00/15/30/45), and AM/PM.",
                    "समाप्तीच्या वेळेसाठी वैध तास (01-12), मिनिट (00/15/30/45) आणि AM/PM निवडा.",
                )
            start_time = converted_start
            end_time = converted_end

        start_minutes = WhatsAppService._parse_hhmm_minutes(start_time)
        if start_minutes is None:
            return _reject(
                "invalid_start_time",
                "Start Time must be in 24-hour HH:MM format (00:00 to 23:45).",
                "सुरुवातीची वेळ 24-तास HH:MM स्वरूपात असावी (00:00 ते 23:45).",
            )

        end_minutes = WhatsAppService._parse_hhmm_minutes(end_time)
        if end_minutes is None:
            return _reject(
                "invalid_end_time",
                "End Time must be in 24-hour HH:MM format (00:00 to 23:45).",
                "समाप्तीची वेळ 24-तास HH:MM स्वरूपात असावी (00:00 ते 23:45).",
            )

        if end_minutes <= start_minutes:
            return _reject(
                "end_time_before_start_time",
                "End Time must be later than Start Time.",
                "समाप्तीची वेळ सुरुवातीच्या वेळेपेक्षा नंतरची असावी.",
            )

        cleaning_label = ""
        if cleaning_raw:
            cleaning_label = allowed_cleaning_options.get(cleaning_raw.casefold(), "")
            if not cleaning_label:
                return _reject(
                    "invalid_cleaning_required",
                    "Cleaning Required must be one of: Before Event, After Event, Both (Before & After), or Not Required.",
                    "स्वच्छता आवश्यक पर्याय अवैध आहे.",
                )

        if maps_link and not WhatsAppService._is_valid_google_maps_url(maps_link):
            return _reject(
                "invalid_maps_link",
                "Google Maps Location Link must be a valid HTTP/HTTPS Google Maps URL (e.g., https://maps.app.goo.gl/... or https://maps.google.com/?q=...).",
                "Google Maps स्थान लिंक ही वैध HTTP/HTTPS Google Maps URL असावी.",
            )

        lat = data.get("latitude")
        lng = data.get("longitude")
        try:
            lat_val = float(lat) if lat is not None and str(lat).strip() != "" else None
            lng_val = float(lng) if lng is not None and str(lng).strip() != "" else None
        except (ValueError, TypeError):
            lat_val, lng_val = None, None
        if (lat_val is None or lng_val is None) and maps_link:
            lat_val, lng_val = WhatsAppService._extract_coords_from_maps_link(maps_link)

        if use_native_location:
            ref_id = _generate_event_reference_id()
            expires_at = datetime.now(timezone.utc) + timedelta(hours=24)
            new_evt = EventReport(
                reference_id=ref_id,
                source_message_id=message_id,
                citizen_id=citizen.user_id,
                whatsapp_citizen_id=citizen.id,
                category=category,
                event_date=parsed_date,
                event_time=start_time,
                end_time=end_time,
                cleaning_required=cleaning_label or None,
                location_address="Pending venue location",
                status="awaiting_location",
                location_expires_at=expires_at,
            )
            try:
                db.add(new_evt)
                citizen.conversation_state = "IDLE"
                citizen.pending_complaint_data = None
                db.commit()
            except IntegrityError:
                db.rollback()
                existing_evt = db.query(EventReport).filter(
                    EventReport.source_message_id == message_id
                ).first() if message_id else None
                if existing_evt:
                    dup_reply = strings["event_flow_duplicate"].format(reference_id=existing_evt.reference_id)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, dup_reply)
                    return {
                        "status": "event_flow_duplicate",
                        "reference_id": existing_evt.reference_id,
                        "reply": dup_reply,
                    }
                raise

            loc_prompt = strings["event_flow_location_request"]
            send_res = WhatsAppService.send_meta_location_request(citizen.phone_number, loc_prompt)
            outbound_msg_id = WhatsAppService._extract_outbound_message_id(send_res)
            if outbound_msg_id:
                new_evt.location_request_message_id = outbound_msg_id
                db.commit()
            return {
                "status": "event_awaiting_location",
                "reference_id": ref_id,
                "location_request_message_id": outbound_msg_id,
                "reply": loc_prompt,
            }

        address_parts = [venue_address, f"End: {end_time}"]
        if cleaning_label:
            address_parts.append(f"Cleaning: {cleaning_label}")
        if maps_link:
            address_parts.append(f"Maps: {maps_link}")
        location_address = " | ".join(address_parts)[:512]

        ref_id = _generate_event_reference_id()
        new_evt = EventReport(
            reference_id=ref_id,
            source_message_id=message_id,
            citizen_id=citizen.user_id,
            whatsapp_citizen_id=citizen.id,
            category=category,
            event_date=parsed_date,
            event_time=start_time,
            end_time=end_time,
            cleaning_required=cleaning_label or None,
            location_address=location_address,
            maps_url=maps_link or (
                f"https://www.google.com/maps?q={lat_val},{lng_val}"
                if lat_val is not None and lng_val is not None
                else None
            ),
            latitude=lat_val,
            longitude=lng_val,
            status="submitted",
        )
        try:
            db.add(new_evt)
            citizen.conversation_state = "IDLE"
            citizen.pending_complaint_data = None
            db.commit()
        except IntegrityError:
            db.rollback()
            existing_evt = db.query(EventReport).filter(
                EventReport.source_message_id == message_id
            ).first() if message_id else None
            if existing_evt:
                dup_reply = strings["event_flow_duplicate"].format(reference_id=existing_evt.reference_id)
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, dup_reply)
                return {
                    "status": "event_flow_duplicate",
                    "reference_id": existing_evt.reference_id,
                    "reply": dup_reply,
                }
            raise

        time_display = f"{start_time} - {end_time}"
        reply = strings["event_flow_success"].format(
            reference_id=ref_id,
            category=category,
            event_date=parsed_date.isoformat(),
            event_time=time_display,
            location=location_address,
        )
        WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
        return {
            "status": "event_flow_submitted",
            "reference_id": ref_id,
            "reply": reply,
        }

    @staticmethod
    def send_meta_interactive_buttons(
        to_phone: str,
        body_text: str,
        buttons: list,
        header_text: Optional[str] = None,
        footer_text: Optional[str] = None,
        fallback_text: Optional[str] = None
    ) -> dict:
        """Send a native Meta interactive reply button message with plain text fallback."""
        interactive = WhatsAppService.build_quick_buttons_interactive(
            body_text=body_text,
            buttons=buttons,
            header_text=header_text,
            footer_text=footer_text
        )
        return WhatsAppService.send_meta_whatsapp(
            to_phone,
            fallback_text or body_text,
            interactive=interactive
        )

    @staticmethod
    def send_meta_whatsapp(
        to_phone: str,
        message_text: str,
        buttons: list = None,
        interactive: Optional[dict] = None
    ) -> dict:
        """Send message via official Meta WhatsApp Business Cloud API.

        Supports both traditional text messages and native interactive messages (lists and buttons).
        If interactive message delivery fails or is rejected, gracefully falls back to plain text.
        """
        token = config.WHATSAPP_TOKEN
        phone_id = config.WHATSAPP_PHONE_NUMBER_ID
        api_version = config.WHATSAPP_GRAPH_API_VERSION or "v20.0"

        if not token or not phone_id:
            if is_local_or_test_environment(config.ENV):
                logger.info("[META WHATSAPP] Outbound message skipped in local/test without provider credentials.")
                return {
                    "status": "simulated",
                    "type": "interactive" if interactive else "text",
                    "interactive": interactive
                }
            logger.error("[META WHATSAPP] Provider configuration is missing outside local/test.")
            raise RetryableWhatsAppError("Meta WhatsApp delivery is not configured")

        url = f"https://graph.facebook.com/{api_version}/{phone_id}/messages"
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json"
        }

        if interactive:
            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": to_phone,
                "type": "interactive",
                "interactive": interactive
            }
        else:
            payload = {
                "messaging_product": "whatsapp",
                "recipient_type": "individual",
                "to": to_phone,
                "type": "text",
                "text": {"body": message_text}
            }

        try:
            with httpx.Client(timeout=10.0) as client:
                res = client.post(url, headers=headers, json=payload)
                # If interactive delivery returns 400 client error, fallback to text
                if res.status_code == 400 and interactive and message_text:
                    logger.warning("[META WHATSAPP] Interactive message rejected (HTTP 400); falling back to plain text.")
                    fallback_payload = {
                        "messaging_product": "whatsapp",
                        "recipient_type": "individual",
                        "to": to_phone,
                        "type": "text",
                        "text": {"body": message_text}
                    }
                    fallback_res = client.post(url, headers=headers, json=fallback_payload)
                    fallback_res.raise_for_status()
                    return fallback_res.json()

                res.raise_for_status()
                return res.json()
        except httpx.HTTPStatusError as exc:
            logger.error("[META WHATSAPP] Outbound request failed (HTTP %d).", exc.response.status_code)
            raise RetryableWhatsAppError(
                f"Meta outbound request failed with HTTP {exc.response.status_code}"
            ) from None
        except httpx.TimeoutException:
            logger.warning("[META WHATSAPP] Outbound request timed out.")
            raise RetryableWhatsAppError("Meta outbound request timed out") from None
        except httpx.RequestError as exc:
            logger.warning("[META WHATSAPP] Outbound request failed (%s).", type(exc).__name__)
            raise RetryableWhatsAppError("Meta outbound request failed") from None
        except ValueError:
            logger.error("[META WHATSAPP] Outbound response was not valid JSON.")
            raise RetryableWhatsAppError("Meta returned an invalid outbound response") from None

    @staticmethod
    def fetch_and_store_meta_media(
        media_id: str,
        *,
        _raw_bytes_out: Optional[list[bytes]] = None,
    ) -> dict:
        """
        Executes two-step Meta Graph API media retrieval:
        1. Fetch media metadata (download URL, MIME type, size)
        2. Download binary bytes with Authorization header
        3. Validate binary against allowed types and maximum size
        4. Store safely via media storage abstraction
        """
        token = config.WHATSAPP_TOKEN
        api_version = config.WHATSAPP_GRAPH_API_VERSION or "v20.0"

        if not token:
            logger.warning("[META MEDIA] WHATSAPP_TOKEN is not configured; cannot retrieve image.")
            return {"success": False, "error": "WHATSAPP_TOKEN is not configured"}

        if not media_id or not str(media_id).strip():
            return {"success": False, "error": "Invalid media_id"}

        meta_url = f"https://graph.facebook.com/{api_version}/{media_id}"
        headers = {"Authorization": f"Bearer {token}"}

        try:
            with httpx.Client(timeout=15.0, follow_redirects=False) as client:
                # Step 1: Request metadata from Meta Graph API
                meta_res = client.get(meta_url, headers=headers)
                if meta_res.status_code != 200:
                    retryable = meta_res.status_code == 429 or meta_res.status_code >= 500
                    logger.warning("[META MEDIA] Metadata request failed (HTTP %d).", meta_res.status_code)
                    return {
                        "success": False,
                        "retryable": retryable,
                        "error": f"Meta metadata request failed with HTTP {meta_res.status_code}",
                    }

                try:
                    meta_data = meta_res.json()
                except Exception:
                    logger.error("[META MEDIA] Invalid metadata response from Meta.")
                    return {"success": False, "error": "Invalid metadata response from Meta"}

                download_url = meta_data.get("url")
                if not download_url:
                    logger.error("[META MEDIA] No download URL returned.")
                    return {"success": False, "error": "No download URL returned by Meta"}
                if not _is_trusted_meta_media_url(download_url):
                    logger.error("[META MEDIA] Rejected an untrusted media download host.")
                    return {"success": False, "error": "Untrusted media download URL"}

                try:
                    declared_size = int(meta_data.get("file_size", 0) or 0)
                except (TypeError, ValueError):
                    return {"success": False, "error": "Invalid media size returned by Meta"}
                if declared_size < 0 or declared_size > config.MAX_UPLOAD_SIZE:
                    return {"success": False, "error": "Media exceeds the configured upload limit"}

                declared_mime = meta_data.get("mime_type")

                # Step 2: Download raw binary from returned download URL using Bearer token
                bin_res = client.get(download_url, headers=headers)
                if bin_res.status_code != 200:
                    retryable = bin_res.status_code == 429 or bin_res.status_code >= 500
                    logger.warning("[META MEDIA] Binary download failed (HTTP %d).", bin_res.status_code)
                    return {
                        "success": False,
                        "retryable": retryable,
                        "error": f"Media binary download failed with HTTP {bin_res.status_code}",
                    }

                content = bin_res.content

            # Step 3: Server-side validation of media content & magic numbers
            detected_mime, ext = validate_image_content(content, declared_mime_type=declared_mime)

            # Step 4: Calculate SHA-256 + perceptual hash for integrity and ImageGuard
            calc_sha256, calc_phash = compute_image_hashes(content)

            # Step 5: Persist via storage abstraction
            storage = get_media_storage()
            storage_ref = storage.save_image(
                content=content,
                extension=ext,
                mime_type=detected_mime,
                media_id=media_id
            )

            logger.info("[META MEDIA] Image retrieved, validated, and stored (%d bytes).", len(content))
            if _raw_bytes_out is not None:
                _raw_bytes_out.append(content)
            return {
                "success": True,
                "storage_ref": storage_ref,
                "mime_type": detected_mime,
                "sha256": calc_sha256,
                "phash": calc_phash,
                "file_size": len(content),
                "media_id": media_id
            }

        except MediaValidationError as e:
            logger.warning("[META MEDIA] Validation rejected image: %s", str(e))
            return {"success": False, "error": str(e)}
        except httpx.TimeoutException:
            logger.warning("[META MEDIA] Request timed out while retrieving image.")
            return {"success": False, "retryable": True, "error": "Connection timed out contacting Meta Graph API"}
        except httpx.RequestError as e:
            logger.warning("[META MEDIA] Request failed (%s).", type(e).__name__)
            return {"success": False, "retryable": True, "error": "Could not retrieve image from Meta"}
        except Exception as e:
            logger.error("[META MEDIA] Unexpected failure processing image (%s).", type(e).__name__)
            return {"success": False, "error": "Internal error processing media"}

    @staticmethod
    def handle_incoming_message(
        db: Session,
        sender_phone: str,
        message_type: str,
        text_body: str = "",
        media_url: str = "",
        media_id: str = "",
        latitude: float = None,
        longitude: float = None,
        location_name: Optional[str] = None,
        location_address: Optional[str] = None,
        message_id: str = None,
        flow_response: Optional[dict] = None,
        context_message_id: Optional[str] = None,
    ) -> dict:
        """
        Central message handling engine for WhatsApp.
        Implements language-first gate, Gemini conversational intelligence,
        interactive menu options, complaint workflows, and EventReport flow.
        """
        citizen = WhatsAppService.get_or_create_citizen(db, sender_phone)
        normalized_phone = WhatsAppService.normalize_phone(sender_phone)
        lang = citizen.preferred_language or "mr"
        all_texts = _build_texts()
        strings = all_texts.get(lang, all_texts["mr"])
        clean_text = (text_body or "").strip()
        media_url = (media_url or "").strip()

        # Meta WhatsApp Flow completion (interactive.nfm_reply)
        if flow_response is not None:
            return WhatsAppService.handle_event_flow_submission(
                db=db,
                citizen=citizen,
                flow_response=flow_response,
                message_id=message_id,
                lang=lang,
                strings=strings,
            )

        # Account lifecycle applies before VERIFY/LINK/legacy QR commands too.
        # Never let those pre-auth commands revive or operate a suspended/retired identity.
        short_phone = normalized_phone[2:] if normalized_phone.startswith("91") and len(normalized_phone) == 12 else normalized_phone
        candidate_phones = {normalized_phone, short_phone, f"+91{short_phone}", f"0{short_phone}"}
        # Use IAM-aware schema inspection (supports PostgreSQL IAM + SQLite test env)
        blocked_account = None
        if _is_column_in_table(db, "users", "account_status") and hasattr(User, "account_status"):
            blocked_account = db.query(User).filter(
                User.phone.in_(candidate_phones),
                getattr(User, "account_status").in_(["suspended", "retired", "deactivated"]),
            ).first()
        elif _is_column_in_table(db, "users", "is_locked") and hasattr(User, "is_locked"):
            blocked_account = db.query(User).filter(
                User.phone.in_(candidate_phones),
                or_(User.is_active.is_(False), getattr(User, "is_locked").is_(True)),
            ).first()
        else:
            blocked_account = db.query(User).filter(
                User.phone.in_(candidate_phones),
                User.is_active.is_(False),
            ).first()
        if blocked_account:
            citizen.is_authorized = False
            db.commit()
            reply = strings.get("not_linked_prompt", "This account is not available. Contact municipal support.")
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
            return {"status": "account_unavailable", "reply": reply}

        # ----------------------------------------------------------------
        # STEP 0a: Detect VERIFY <code> command — Website Registration Verification
        # Processed BEFORE auth gatekeeper so registering citizens can verify mobile.
        # ----------------------------------------------------------------
        verify_match = re.match(r'^VERIFY(?:\s+(.*))?$', clean_text, re.IGNORECASE)
        if verify_match:
            raw_code = (verify_match.group(1) or "").strip()
            from server.services.whatsapp_verification_service import WhatsAppVerificationService
            result = WhatsAppVerificationService.process_verification_message(
                db=db,
                sender_phone=sender_phone,
                raw_code=raw_code,
                preferred_language=lang
            )
            reply = result["reply"]
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
            return {
                "status": result["status"],
                "citizen": citizen.phone_number,
                "reply": reply,
                "verified": result.get("verified", False)
            }

        # ----------------------------------------------------------------
        # STEP 0: Detect LINK <code> command — processed BEFORE auth gatekeeper.
        # This allows unlinked senders to link their account.
        # ----------------------------------------------------------------
        link_match = re.match(r'^LINK(?:\s+(.*))?$', clean_text, re.IGNORECASE)
        if link_match:
            raw_code = (link_match.group(1) or "").strip()
            if not raw_code:
                reply = strings["link_invalid"]
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {"status": "link_failed", "reply": reply}

            # Import here to avoid circular dependency
            from server.services.whatsapp_link_service import WhatsAppLinkService
            linked_user = WhatsAppLinkService.redeem_link_code(db, raw_code, normalized_phone)
            if linked_user:
                # Refresh citizen from DB (user_id FK is now populated)
                db.refresh(citizen)
                reply = strings["linked_welcome"].format(
                    name=linked_user.full_name or linked_user.email or "Citizen",
                    coins=citizen.eco_coins
                ) + "\n\n" + strings["menu_options"]
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {"status": "linked", "citizen": citizen.phone_number, "reply": reply}
            else:
                reply = strings["link_invalid"]
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {"status": "link_failed", "reply": reply}

        # ----------------------------------------------------------------
        # STEP 0b: Legacy QR code authorization support (backward compatibility)
        # ----------------------------------------------------------------
        qr_match = re.search(r'(?:JOIN\s+)?(SHP[-_]W(\d+)[-_]H([A-Za-z0-9]+))', clean_text, re.IGNORECASE)
        if qr_match:
            full_code = qr_match.group(1).upper()
            ward_num = qr_match.group(2)
            citizen.household_id = full_code
            citizen.ward = f'Ward {ward_num}'
            citizen.is_authorized = True

            # QR authorization: if no language saved, go to language selection
            if not citizen.preferred_language:
                citizen.conversation_state = 'AWAITING_LANGUAGE'
                db.commit()
                lang_sel = WhatsAppService.build_language_selection_interactive()
                prompt_text = "Welcome to EcoPulse AI\n\nChoose your preferred language / कृपया भाषा निवडा"
                WhatsAppService.send_meta_whatsapp(
                    citizen.phone_number,
                    prompt_text,
                    interactive=lang_sel
                )
                return {
                    'status': 'awaiting_language',
                    'citizen': citizen.phone_number,
                    'reply': prompt_text,
                    'household_id': citizen.household_id,
                    'ward': citizen.ward,
                }
            else:
                citizen.conversation_state = 'IDLE'
                db.commit()
                reply = strings['authorized_welcome'].format(
                    name=citizen.full_name or 'Citizen',
                    coins=citizen.eco_coins,
                    rupees=citizen.eco_coins // 2
                ) + f"\n📍 प्रभाग: {citizen.ward} | घर क्र.: {citizen.household_id}\n\n" + strings["menu_options"]
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {'status': 'authorized', 'citizen': citizen.phone_number, 'reply': reply}

        lowered = clean_text.lower()

        # ----------------------------------------------------------------
        # STEP 1: Language Selection Gate — Every WhatsApp citizen must
        # select Marathi or English before receiving onboarding menus.
        # Executes BEFORE citizen authorization.
        # ----------------------------------------------------------------
        _lang_selection_cmds = {"START", "LANGUAGE", "LANG", "CHANGE LANGUAGE", "CHANGE_LANGUAGE", "भाषा बदला"}

        _has_saved_lang = bool(
            citizen.preferred_language
            and str(citizen.preferred_language).strip().lower() in {"en", "mr"}
        )
        _in_lang_state = citizen.conversation_state == "AWAITING_LANGUAGE"
        _explicit_lang_cmd = (clean_text.upper() in _lang_selection_cmds) or (lowered in {"change language", "भाषा बदला"})
        _is_conversational_msg = message_type in {"text", "interactive"}
        _in_active_workflow = citizen.conversation_state in {
            "AWAITING_PHOTO", "AWAITING_LOCATION", "AWAITING_GENERAL_COMPLAINT",
            "AWAITING_EVENT_CATEGORY", "AWAITING_EVENT_DATE", "AWAITING_EVENT_TIME",
            "AWAITING_EVENT_LOCATION", "AWAITING_EVENT_CONFIRMATION",
            "AWAITING_EVENT_ATTENDEES", "AWAITING_EVENT_DESCRIPTION", "AWAITING_EVENT_CONFIRM"
        }

        if _is_conversational_msg and not _in_active_workflow and (_in_lang_state or _explicit_lang_cmd or not _has_saved_lang):
            # Determine whether this message is a valid language choice:
            # - Interactive button IDs (LANG_EN, LANG_MR) are always accepted
            # - Plain-text words and numeric digits accepted ONLY in AWAITING_LANGUAGE
            _chose_en = (
                clean_text == "LANG_EN"
                or (_in_lang_state and (clean_text == "1" or lowered in {"english", "1", "en", "eng", "इंग्रजी"} or bool(re.search(r"\b(english|eng|en|इंग्रजी)\b", lowered))))
            ) and not _explicit_lang_cmd

            _chose_mr = (
                clean_text == "LANG_MR"
                or (_in_lang_state and (clean_text == "2" or lowered in {"marathi", "मराठी", "2", "mr"} or bool(re.search(r"\b(marathi|मराठी|mr)\b", lowered))))
            ) and not _explicit_lang_cmd

            if _chose_en or _chose_mr:
                chosen_lang = "en" if _chose_en else "mr"
                citizen.preferred_language = chosen_lang
                citizen.conversation_state = "IDLE"
                db.commit()
                lang = chosen_lang
                all_texts = _build_texts()
                strings = all_texts[chosen_lang]

                # Enforce authorization in chosen language
                is_linked_check = bool(citizen.user_id or citizen.is_authorized)
                if not is_linked_check:
                    reply = strings["not_linked_prompt"]
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                    return {"status": "not_linked", "language": chosen_lang, "reply": reply}

                welcome_txt = WhatsAppService.build_full_menu_text(citizen, db, lang=chosen_lang)
                primary_btns = WhatsAppService.build_primary_buttons_interactive(lang=chosen_lang, body_text=welcome_txt)
                WhatsAppService.send_meta_whatsapp(
                    citizen.phone_number, welcome_txt, interactive=primary_btns
                )
                return {"status": "language_selected", "language": chosen_lang, "reply": welcome_txt}

            # Not a language choice — prompt language selection and persist state
            citizen.conversation_state = "AWAITING_LANGUAGE"
            db.commit()
            is_marathi_greeting = any(w in lowered for w in ["नमस्कार", "नमस्ते", "namaskar", "namaste"])
            is_english_greeting = any(w in lowered for w in ["hello", "hi", "hey", "good morning", "start"])
            if is_marathi_greeting:
                prompt_text = WhatsAppTemplates.build_language_selection_prompt("mr")
            elif is_english_greeting:
                prompt_text = WhatsAppTemplates.build_language_selection_prompt("en")
            else:
                prompt_text = WhatsAppTemplates.build_language_selection_prompt("bilingual")

            lang_sel = WhatsAppService.build_language_selection_interactive(body_text=prompt_text)
            WhatsAppService.send_meta_whatsapp(
                citizen.phone_number,
                prompt_text,
                interactive=lang_sel
            )
            return {"status": "awaiting_language", "reply": prompt_text}

        # ----------------------------------------------------------------
        # STEP 1b: Auth gatekeeper — citizen must have user_id (linked account)
        # Enforced after language selection is verified.
        # ----------------------------------------------------------------
        is_linked = bool(citizen.user_id or citizen.is_authorized)
        if not is_linked:
            reply = strings["not_linked_prompt"]
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
            return {"status": "not_linked", "reply": reply}

        # Greeting or Main Menu request for linked citizens
        is_full_menu_cmd = (
            clean_text in {"MENU_FULL_MENU", "FULL_MENU", "OPEN_FULL_MENU"}
            or lowered in {"full menu", "open full menu", "open menu", "पूर्ण मेनू"}
        )
        GREETING_WORDS = {
            "hey", "hello", "hi", "yoo", "yo", "namaskar", "namaste",
            "नमस्कार", "नमस्ते", "menu", "start"
        }
        _clean_letters = re.sub(r'[^a-zA-Z\u0900-\u097F]', '', lowered)
        is_menu_cmd = (
            lowered in GREETING_WORDS
            or _clean_letters in GREETING_WORDS
            or any(lowered.startswith(w) for w in ["hey", "hello", "hi", "yoo", "yo", "namaskar", "namaste", "नमस्कार", "नमस्ते"])
            or clean_text in {"MENU_MAIN", "MAIN_MENU", "MENU_BACK", "BACK_TO_MENU"}
        )

        def _present_main_menu(extra_note: str = ""):
            if citizen.conversation_state != "IDLE":
                citizen.conversation_state = "IDLE"
                citizen.pending_complaint_data = None
                db.commit()

            menu_txt = WhatsAppService.build_full_menu_text(citizen, db, lang=lang)
            if extra_note:
                menu_txt = extra_note + "\n\n" + menu_txt

            primary_btns = WhatsAppService.build_primary_buttons_interactive(lang=lang, body_text=menu_txt)
            WhatsAppService.send_meta_whatsapp(
                citizen.phone_number,
                message_text=menu_txt,
                interactive=primary_btns
            )
            return {"status": "menu_presented", "reply": menu_txt}

        def _present_full_menu():
            if citizen.conversation_state != "IDLE":
                citizen.conversation_state = "IDLE"
                citizen.pending_complaint_data = None
                db.commit()

            full_menu_text = WhatsAppService.build_full_menu_text(citizen, db, lang=lang)
            full_menu_list = WhatsAppService.build_main_menu_interactive(
                lang=lang,
                greeting_text=full_menu_text,
            )
            WhatsAppService.send_meta_whatsapp(
                citizen.phone_number,
                message_text=full_menu_text,
                interactive=full_menu_list,
            )
            return {"status": "full_menu_presented", "reply": full_menu_text}

        if is_full_menu_cmd:
            return _present_full_menu()

        if is_menu_cmd:
            return _present_main_menu()

        # ----------------------------------------------------------------
        # GLOBAL CANCELLATION: Return to IDLE from any in-flight state
        # ----------------------------------------------------------------
        if clean_text.upper() in {"CANCEL", "EXIT", "QUIT", "रद्द", "रद्द करा"} or lowered in {"cancel", "exit", "quit", "रद्द", "रद्द करा"}:
            if citizen.conversation_state != "IDLE":
                citizen.conversation_state = "IDLE"
                citizen.pending_complaint_data = None
                db.commit()
                reply = "❌ प्रक्रिया रद्द करण्यात आली आहे. / Process cancelled.\n\n" + strings["menu_options"]
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {"status": "cancelled", "reply": reply}

        # ----------------------------------------------------------------
        # EVENT REPORTING STATE MACHINE
        # ----------------------------------------------------------------
        if citizen.conversation_state == "AWAITING_EVENT_CATEGORY":
            cat_name = None
            if clean_text in {"EVENT_CAT_PUBLIC", "1"} or "सार्वजनिक" in lowered or "public" in lowered:
                cat_name = "सार्वजनिक कार्यक्रम / Public Event"
            elif clean_text in {"EVENT_CAT_RELIGIOUS", "2"} or "धार्मिक" in lowered or "religious" in lowered:
                cat_name = "धार्मिक कार्यक्रम / Religious Event"
            elif clean_text in {"EVENT_CAT_WEDDING", "3"} or "लग्न" in lowered or "wedding" in lowered:
                cat_name = "लग्न समारंभ / Wedding"
            elif clean_text in {"EVENT_CAT_FESTIVAL", "4"} or "उत्सव" in lowered or "festival" in lowered:
                cat_name = "उत्सव / Festival"
            elif clean_text in {"EVENT_CAT_SCHOOL", "5"} or any(w in lowered for w in ["शाळा", "कॉलेज", "school", "college"]):
                cat_name = "कॉलेज किंवा शाळेचा कार्यक्रम / College or School Event"
            elif clean_text in {"EVENT_CAT_CLEANUP", "6"} or any(w in lowered for w in ["स्वच्छता", "clean-up", "cleanup"]):
                cat_name = "स्वच्छता अभियान / Clean-up Drive"
            elif clean_text in {"EVENT_CAT_OTHER", "7"} or "इतर" in lowered or "other" in lowered:
                cat_name = "इतर कार्यक्रम / Other Event"

            if cat_name:
                pending = json.loads(citizen.pending_complaint_data or "{}")
                pending["flow"] = "event"
                pending["category"] = cat_name
                citizen.conversation_state = "AWAITING_EVENT_DATE"
                citizen.pending_complaint_data = json.dumps(pending)
                db.commit()
                reply = strings["event_ask_date"]
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {"status": "awaiting_event_date", "reply": reply, "category": cat_name}
            else:
                reply = strings["event_category_prompt"]
                cat_list = WhatsAppService.build_event_categories_interactive(lang)
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=cat_list)
                return {"status": "awaiting_event_category", "reply": reply}

        if citizen.conversation_state == "AWAITING_EVENT_DATE":
            ok, parsed_date, err = WhatsAppService.parse_and_validate_event_date(clean_text)
            if not ok:
                reply = f"⚠️ {err}\n\n" + strings["event_ask_date"]
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {"status": "invalid_event_date", "reply": reply}

            pending = json.loads(citizen.pending_complaint_data or "{}")
            pending["event_date"] = parsed_date.strftime("%Y-%m-%d")
            pending["event_date_display"] = parsed_date.strftime("%d/%m/%Y")
            citizen.conversation_state = "AWAITING_EVENT_TIME"
            citizen.pending_complaint_data = json.dumps(pending)
            db.commit()
            reply = strings["event_ask_time"]
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
            return {"status": "awaiting_event_time", "reply": reply, "event_date": pending["event_date"]}

        if citizen.conversation_state == "AWAITING_EVENT_TIME":
            ok, parsed_time, err = WhatsAppService.parse_and_validate_event_time(clean_text)
            if not ok:
                reply = f"⚠️ {err}\n\n" + strings["event_ask_time"]
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {"status": "invalid_event_time", "reply": reply}

            pending = json.loads(citizen.pending_complaint_data or "{}")
            pending["event_time"] = parsed_time
            citizen.conversation_state = "AWAITING_EVENT_LOCATION"
            citizen.pending_complaint_data = json.dumps(pending)
            db.commit()
            reply = strings["event_ask_location"]
            WhatsAppService.send_meta_location_request(citizen.phone_number, reply)
            return {"status": "awaiting_event_location", "reply": reply, "event_time": parsed_time}

        if citizen.conversation_state == "AWAITING_EVENT_LOCATION":
            loc_captured = False
            lat_val = None
            lng_val = None
            loc_addr = None

            if message_type == "location" or (latitude is not None and longitude is not None):
                try:
                    lat_val = float(latitude)
                    lng_val = float(longitude)
                    if math.isfinite(lat_val) and math.isfinite(lng_val) and -90 <= lat_val <= 90 and -180 <= lng_val <= 180:
                        explicit_parts = [
                            str(p).strip() for p in (location_name, location_address)
                            if p and str(p).strip()
                        ]
                        if explicit_parts:
                            loc_addr = f"{', '.join(explicit_parts)} ({lat_val:.6f}, {lng_val:.6f})"
                        else:
                            loc_addr = f"Geotagged via WhatsApp ({lat_val:.6f}, {lng_val:.6f})"
                        loc_captured = True
                except (TypeError, ValueError):
                    pass

            elif clean_text.upper().startswith("ADDRESS:") or clean_text.startswith("पत्ता:"):
                manual_address = clean_text.split(":", 1)[1].strip()
                if manual_address:
                    loc_addr = manual_address
                    loc_captured = True

            if not loc_captured:
                reply = strings["event_ask_location"]
                WhatsAppService.send_meta_location_request(citizen.phone_number, reply)
                return {"status": "awaiting_event_location", "reply": reply}

            pending = json.loads(citizen.pending_complaint_data or "{}")
            pending["latitude"] = lat_val
            pending["longitude"] = lng_val
            pending["location_address"] = loc_addr
            citizen.conversation_state = "AWAITING_EVENT_CONFIRMATION"
            citizen.pending_complaint_data = json.dumps(pending)
            db.commit()

            summary_text = strings["event_summary"].format(
                category=pending.get("category", "Public Event"),
                date=pending.get("event_date_display") or pending.get("event_date"),
                time=pending.get("event_time"),
                location=loc_addr
            )
            confirm_buttons = [
                ("EVENT_CONFIRM", "✅ Confirm / खात्री"),
                ("EVENT_CANCEL", "❌ Cancel / रद्द")
            ]
            interactive = WhatsAppService.build_quick_buttons_interactive(summary_text, confirm_buttons)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, summary_text, interactive=interactive)
            return {"status": "awaiting_event_confirmation", "reply": summary_text}

        if citizen.conversation_state == "AWAITING_EVENT_CONFIRMATION":
            if clean_text in {"EVENT_CONFIRM", "1"} or lowered in {"confirm", "खात्री", "हो", "yes", "confirm event"}:
                if message_id:
                    existing_evt = db.query(EventReport).filter(EventReport.source_message_id == message_id).first()
                    if existing_evt:
                        logger.info("[WHATSAPP RETRY] Message ID '%s' already applied to EventReport #%s", message_id, existing_evt.reference_id)
                        reply = strings["event_success"].format(
                            ref_id=existing_evt.reference_id,
                            date=existing_evt.event_date.strftime("%d/%m/%Y"),
                            time=existing_evt.event_time,
                            location=existing_evt.location_address
                        )
                        WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                        return {"status": "event_created", "reference_id": existing_evt.reference_id, "reply": reply, "recovered": True}

                pending = json.loads(citizen.pending_complaint_data or "{}")
                ref_id = _generate_event_reference_id()
                raw_date = pending.get("event_date", "")
                try:
                    parsed_date = datetime.strptime(raw_date, "%Y-%m-%d").date()
                except (ValueError, TypeError):
                    parsed_date = datetime.strptime(raw_date, "%d/%m/%Y").date()
                new_evt = EventReport(
                    reference_id=ref_id,
                    source_message_id=message_id,
                    citizen_id=citizen.user_id,
                    whatsapp_citizen_id=citizen.id,
                    category=pending.get("category", "सार्वजनिक कार्यक्रम / Public Event"),
                    event_date=parsed_date,
                    event_time=pending.get("event_time", "06:00 PM"),
                    location_address=(pending.get("location_address") or "Location not provided")[:512],
                    latitude=pending.get("latitude"),
                    longitude=pending.get("longitude"),
                    status="submitted"
                )
                db.add(new_evt)
                citizen.conversation_state = "IDLE"
                citizen.pending_complaint_data = None
                db.commit()

                reply = strings["event_success"].format(
                    ref_id=ref_id,
                    date=pending.get("event_date_display") or pending.get("event_date"),
                    time=pending.get("event_time"),
                    location=pending.get("location_address")
                )
                btn = [("MENU_MAIN", "📋 मेनू / Main Menu")]
                interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                return {"status": "event_created", "reference_id": ref_id, "reply": reply}

            elif clean_text in {"EVENT_CANCEL", "2"} or lowered in {"cancel", "रद्द", "no", "नाही"}:
                citizen.conversation_state = "IDLE"
                citizen.pending_complaint_data = None
                db.commit()
                reply = strings["event_cancelled"]
                btn = [("MENU_MAIN", "📋 मेनू / Main Menu")]
                interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                return {"status": "event_cancelled", "reply": reply}

            elif clean_text in {"EVENT_EDIT", "3"} or lowered in {"edit", "बदला"}:
                pending = json.loads(citizen.pending_complaint_data or "{}")
                pending["flow"] = "event"
                citizen.conversation_state = "AWAITING_EVENT_CATEGORY"
                citizen.pending_complaint_data = json.dumps(pending)
                db.commit()
                reply = strings["event_category_prompt"]
                cat_list = WhatsAppService.build_event_categories_interactive(lang)
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=cat_list)
                return {"status": "awaiting_event_category", "reply": reply}

            else:
                pending = json.loads(citizen.pending_complaint_data or "{}")
                summary_text = strings["event_summary"].format(
                    category=pending.get("category", "Public Event"),
                    date=pending.get("event_date_display") or pending.get("event_date"),
                    time=pending.get("event_time"),
                    location=pending.get("location_address")
                )
                confirm_buttons = [
                    ("EVENT_CONFIRM", "✅ Confirm / खात्री"),
                    ("EVENT_CANCEL", "❌ Cancel / रद्द")
                ]
                interactive = WhatsAppService.build_quick_buttons_interactive(summary_text, confirm_buttons)
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, summary_text, interactive=interactive)
                return {"status": "awaiting_event_confirmation", "reply": summary_text}

        # ----------------------------------------------------------------
        # WASTE LOCATION WAITING & MANUAL ADDRESS FALLBACK
        # ----------------------------------------------------------------
        manual_waste_address = None
        if citizen.conversation_state == "AWAITING_LOCATION" and message_type == "text":
            if clean_text.upper().startswith("ADDRESS:") or clean_text.startswith("पत्ता:"):
                manual_waste_address = clean_text.split(":", 1)[1].strip()
                if not manual_waste_address:
                    reply = strings["ask_location"]
                    WhatsAppService.send_meta_location_request(citizen.phone_number, reply)
                    return {"status": "awaiting_location", "reply": reply}
            else:
                reply = strings["ask_location"]
                WhatsAppService.send_meta_location_request(citizen.phone_number, reply)
                return {"status": "awaiting_location", "reply": reply}

        # In-flight guard: text message while awaiting photo repeats prompt
        if citizen.conversation_state == "AWAITING_PHOTO" and message_type == "text":
            reply = strings["ask_photo"]
            btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
            interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
            return {"status": "awaiting_photo", "reply": reply}

        # ----------------------------------------------------------------
        # STEP 2: Multi-Step Reporting State Machine: Photo Ingestion
        # ----------------------------------------------------------------
        if message_type == "image" or "http" in media_url or media_id:
            if media_id:
                pending = json.loads(citizen.pending_complaint_data or "{}")
                if (
                    citizen.conversation_state == "AWAITING_LOCATION"
                    and pending.get("media_id") == media_id
                ):
                    reply = strings["ask_location"]
                    WhatsAppService.send_meta_location_request(citizen.phone_number, reply)
                    return {"status": "awaiting_location", "reply": reply, "image_url": pending["image_url"]}

                raw_bytes_buf: list[bytes] = []
                if getattr(config, "WASTE_CLASSIFIER_ENABLED", False):
                    media_res = WhatsAppService.fetch_and_store_meta_media(
                        media_id, _raw_bytes_out=raw_bytes_buf
                    )
                else:
                    media_res = WhatsAppService.fetch_and_store_meta_media(media_id)
                if not media_res.get("success"):
                    if media_res.get("retryable"):
                        raise RetryableWhatsAppError("Meta image retrieval temporarily failed")
                    reply = strings.get("image_error")
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                    return {"status": "media_error", "reply": reply, "error": media_res.get("error")}

                stored_ref = media_res["storage_ref"]
                sha256_hash = media_res.get("sha256")
                phash_val = media_res.get("phash")
                mime_type = media_res.get("mime_type") or "image/jpeg"
                raw_bytes = raw_bytes_buf[0] if raw_bytes_buf else media_res.get("content")
                waste_type_label = "Mixed Municipal Waste"

                # Stage A: ImageGuard early duplicate check (before external classifier).
                # Note: location is not yet provided at photo ingestion, so location-dependent
                # duplicates cannot be conclusively confirmed here (find_duplicate_complaint
                # returns 'review' without location). The authoritative duplicate check that
                # enforces category/location linking and DriverTask suppression runs at the
                # location confirmation step below under advisory locking.
                early_dup_hint = None
                if sha256_hash or phash_val:
                    early_dup = find_duplicate_complaint(
                        db,
                        image_sha256=sha256_hash,
                        image_phash=phash_val,
                        category=waste_type_label,
                    )
                    if early_dup.action == "link" and early_dup.matched_complaint is not None:
                        dup_reply = strings.get(
                            "waste_duplicate_confirmed",
                            "Duplicate complaint detected for ticket #{ticket}.",
                        ).format(ticket=early_dup.matched_complaint.tracking_number)
                        WhatsAppService.send_meta_whatsapp(citizen.phone_number, dup_reply)
                        return {
                            "status": "duplicate_confirmed",
                            "reply": dup_reply,
                            "duplicate_of_complaint_id": early_dup.matched_complaint.id,
                            "duplicate_match_type": early_dup.match_type,
                        }
                    if early_dup.action == "review" and early_dup.matched_complaint is not None:
                        # Record early candidate match without rejecting before location is known.
                        # The authoritative location-aware check still executes at STEP 3.
                        early_dup_hint = {
                            "matched_complaint_id": early_dup.matched_complaint.id,
                            "tracking_number": early_dup.matched_complaint.tracking_number,
                            "match_type": early_dup.match_type,
                            "phash_distance": early_dup.phash_distance,
                        }

                # Stage B: External waste image classifier (isolated service adapter).
                # Disabled by default until WASTE_CLASSIFIER_ENABLED=true is configured.
                classification_meta = None
                if getattr(config, "WASTE_CLASSIFIER_ENABLED", False):
                    if not raw_bytes:
                        unavail_reply = strings["waste_classifier_unavailable"]
                        citizen.conversation_state = "AWAITING_PHOTO"
                        db.commit()
                        WhatsAppService.send_meta_whatsapp(citizen.phone_number, unavail_reply)
                        return {
                            "status": "classifier_unavailable",
                            "retryable": True,
                            "reply": unavail_reply,
                            "error": "Missing raw image bytes for classification",
                        }
                    local_quality = assess_image_quality(raw_bytes)
                    if local_quality != QualityStatus.CLEAR:
                        clf_result = build_quality_resubmission_result(local_quality)
                        citizen.conversation_state = "AWAITING_PHOTO"
                        citizen.pending_complaint_data = None
                        db.commit()
                        resubmit_reply = strings["waste_poor_quality_resubmit"]
                        WhatsAppService.send_meta_whatsapp(citizen.phone_number, resubmit_reply)
                        return {
                            "status": "poor_quality_resubmit",
                            "reply": resubmit_reply,
                            "classification": clf_result.model_dump(mode="json"),
                        }
                    try:
                        clf_result = get_waste_classifier().classify(raw_bytes, mime_type)
                    except (ClassifierUnavailableError, ClassifierResponseError, ClassifierError) as exc:
                        logger.warning("[WASTE CLASSIFIER] Verification failed (%s): %s", type(exc).__name__, exc)
                        unavail_reply = strings["waste_classifier_unavailable"]
                        citizen.conversation_state = "AWAITING_PHOTO"
                        db.commit()
                        WhatsAppService.send_meta_whatsapp(citizen.phone_number, unavail_reply)
                        return {
                            "status": "classifier_unavailable",
                            "retryable": True,
                            "reply": unavail_reply,
                            "error": type(exc).__name__,
                        }

                    if clf_result.classification == ClassificationOutcome.NOT_WASTE:
                        citizen.conversation_state = "AWAITING_PHOTO"
                        citizen.pending_complaint_data = None
                        db.commit()
                        reject_reply = strings["waste_not_waste_rejected"]
                        WhatsAppService.send_meta_whatsapp(citizen.phone_number, reject_reply)
                        return {
                            "status": "not_waste_rejected",
                            "reply": reject_reply,
                            "classification": clf_result.model_dump(mode="json"),
                        }

                    if not clf_result.is_approved:
                        citizen.conversation_state = "AWAITING_PHOTO"
                        citizen.pending_complaint_data = None
                        db.commit()
                        resubmit_reply = strings["waste_poor_quality_resubmit"]
                        WhatsAppService.send_meta_whatsapp(citizen.phone_number, resubmit_reply)
                        return {
                            "status": "poor_quality_resubmit",
                            "reply": resubmit_reply,
                            "classification": clf_result.model_dump(mode="json"),
                        }

                    # Preserve canonical waste_type_label for ImageGuard category matching;
                    # store detailed classifier prediction separately in pending_complaint_data.
                    classification_meta = clf_result.model_dump(mode="json")

                pending_payload = {
                    "flow": "waste",
                    "image_url": stored_ref,
                    "media_id": media_id,
                    "mime_type": mime_type,
                    "sha256": sha256_hash,
                    "phash": phash_val,
                    "file_size": media_res.get("file_size"),
                    "waste_type": waste_type_label,
                }
                if classification_meta is not None:
                    pending_payload["waste_classification"] = classification_meta
                if early_dup_hint is not None:
                    pending_payload["early_duplicate_hint"] = early_dup_hint

                citizen.conversation_state = "AWAITING_LOCATION"
                citizen.pending_complaint_data = json.dumps(pending_payload)
                db.commit()

                # Step 1: Confirm photo received / verified
                photo_ack = (
                    strings["waste_genuine_accepted"]
                    if classification_meta is not None
                    else strings.get("photo_received_ack", "📸 Photo received! / फोटो प्राप्त झाला! ✅")
                )
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, photo_ack)

                # Step 2 & 3: Send native WhatsApp location request message
                reply = strings["ask_location"]
                WhatsAppService.send_meta_location_request(citizen.phone_number, reply)
                result_payload = {"status": "awaiting_location", "reply": reply, "image_url": stored_ref}
                if early_dup_hint is not None:
                    result_payload["early_duplicate_hint"] = early_dup_hint
                return result_payload

            elif media_url:
                stored_ref = normalize_presigned_r2_url(media_url)
                citizen.conversation_state = "AWAITING_LOCATION"
                citizen.pending_complaint_data = json.dumps({
                    "flow": "waste",
                    "image_url": stored_ref,
                    "waste_type": "Mixed Municipal Waste"
                })
                db.commit()

                photo_ack = strings.get("photo_received_ack", "📸 Photo received! / फोटो प्राप्त झाला! ✅")
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, photo_ack)

                reply = strings["ask_location"]
                WhatsAppService.send_meta_location_request(citizen.phone_number, reply)
                return {"status": "awaiting_location", "reply": reply, "image_url": stored_ref}

            else:
                reply = strings.get("image_error")
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {"status": "media_error", "reply": reply, "error": "No media identifier provided"}

        # ----------------------------------------------------------------
        # STEP 3: Multi-Step Reporting State Machine: Location Pin or Manual Address Ingestion
        # ----------------------------------------------------------------
        is_location_event = (message_type == "location" or (latitude is not None and longitude is not None))
        if is_location_event or manual_waste_address:
            if is_location_event:
                event_loc_res = WhatsAppService.handle_event_location_submission(
                    db=db,
                    citizen=citizen,
                    latitude=latitude,
                    longitude=longitude,
                    location_name=location_name,
                    location_address=location_address,
                    message_id=message_id,
                    context_message_id=context_message_id,
                    lang=lang,
                    strings=strings,
                )
                if event_loc_res is not None:
                    return event_loc_res
            # Recovery Check: If this inbound message already created a complaint, recover original confirmation
            if message_id:
                from server.models.whatsapp_session import WhatsAppProcessedMessage
                proc_msg = db.query(WhatsAppProcessedMessage).filter(
                    WhatsAppProcessedMessage.message_id == message_id
                ).first()
                if proc_msg and proc_msg.complaint_id:
                    existing_complaint = db.query(Complaint).filter(
                        Complaint.id == proc_msg.complaint_id
                    ).first()
                    if existing_complaint:
                        logger.info(
                            f"[WHATSAPP RETRY] Message ID '{message_id}' already applied to complaint "
                            f"#{existing_complaint.tracking_number} (ID: {existing_complaint.id}); recovering original confirmation."
                        )
                        reply = strings["report_success"].format(
                            ticket=existing_complaint.tracking_number,
                            location=existing_complaint.location_address or "Location not provided",
                            driver=existing_complaint.assigned_driver_name or (
                                "लवकरच नियुक्त केला जाईल" if lang == "mr" else "Pending Assignment"
                            ),
                            coins=citizen.eco_coins
                        )
                        WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                        return {
                            "status": "complaint_created",
                            "ticket": existing_complaint.tracking_number,
                            "reply": reply,
                            "recovered": True
                        }

            # If citizen is NOT awaiting waste location, do not process as waste complaint!
            if citizen.conversation_state != "AWAITING_LOCATION":
                # Check if there is pending photo or if they should be asked for a photo
                pending_raw = citizen.pending_complaint_data
                pending = json.loads(pending_raw) if pending_raw else {}
                image_url = pending.get("image_url")
                if not image_url:
                    citizen.conversation_state = "AWAITING_PHOTO"
                    db.commit()
                    reply = strings["ask_photo"]
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                    return {"status": "awaiting_photo", "reply": reply}
                else:
                    reply = "📍 सध्या कोणतेही लोकेशन अपेक्षित नाही. / No active location request.\n\n" + strings["menu_options"]
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                    return {"status": "unexpected_location", "reply": reply}

            lat_val = None
            lng_val = None
            if is_location_event:
                try:
                    lat_val = float(latitude)
                    lng_val = float(longitude)
                    valid_location = (
                        math.isfinite(lat_val)
                        and math.isfinite(lng_val)
                        and -90 <= lat_val <= 90
                        and -180 <= lng_val <= 180
                    )
                except (TypeError, ValueError):
                    valid_location = False

                if not valid_location:
                    reply = strings["invalid_location"]
                    WhatsAppService.send_meta_location_request(citizen.phone_number, reply)
                    return {"status": "invalid_location", "reply": reply}

            pending_raw = citizen.pending_complaint_data
            pending = json.loads(pending_raw) if pending_raw else {}
            image_url = pending.get("image_url")
            if image_url:
                image_url = normalize_presigned_r2_url(image_url)

            if not image_url:
                citizen.conversation_state = "AWAITING_PHOTO"
                db.commit()
                reply = strings["ask_photo"]
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
                return {"status": "awaiting_photo", "reply": reply}

            waste_type = pending.get("waste_type", "Garbage Overflow")

            citizen_user = None
            if citizen.user_id:
                citizen_user = db.query(User).filter(User.id == citizen.user_id).first()
            if not citizen_user:
                citizen_user = WhatsAppService.find_matching_citizen_user(db, citizen.phone_number)
            citizen_user_id = citizen_user.id if citizen_user else None

            complaint_ward = WhatsAppService.authoritative_linked_citizen_ward(
                citizen, citizen_user
            )
            assigned_driver = WhatsAppService.select_eligible_driver(db, complaint_ward)
            if assigned_driver:
                assigned_driver_id = assigned_driver.id
                assigned_driver_name = (
                    f"{assigned_driver.full_name} ({assigned_driver.employee_id})"
                    if assigned_driver.employee_id
                    else assigned_driver.full_name
                )
                driver_display = assigned_driver_name
            else:
                assigned_driver_id = None
                assigned_driver_name = None
                driver_display = "लवकरच नियुक्त केला जाईल" if lang == "mr" else "Pending Assignment"

            if manual_waste_address:
                location_address = manual_waste_address[:255]
            else:
                explicit_parts = [
                    str(p).strip() for p in (location_name, location_address)
                    if p and str(p).strip()
                ]
                if explicit_parts:
                    loc_desc = ", ".join(explicit_parts)
                    location_address = f"{loc_desc} ({lat_val:.4f}, {lng_val:.4f})"
                else:
                    location_address = f"Geotagged via WhatsApp ({lat_val:.4f}, {lng_val:.4f}), Dhule"
                if citizen.ward and citizen.ward not in location_address:
                    location_address = f"{citizen.ward}, {location_address}"

            new_complaint = None
            ticket_num = None
            _state_before = citizen.conversation_state
            _pending_before = citizen.pending_complaint_data
            _base_driver_display = driver_display
            img_sha256 = pending.get("sha256")
            img_phash = pending.get("phash")
            wa_orb_bytes: Optional[bytes] = None
            if getattr(config, "DUPLICATE_IMAGE_ORB_ENABLED", False) and image_url:
                try:
                    storage = get_media_storage()
                    if hasattr(storage, "get_object"):
                        fetched = storage.get_object(image_url)
                        if isinstance(fetched, (bytes, bytearray)) and 0 < len(fetched) <= config.MAX_UPLOAD_SIZE:
                            wa_orb_bytes = bytes(fetched)
                except Exception as orb_fetch_exc:
                    logger.warning(
                        "[WHATSAPP COMPLAINT] Could not fetch image bytes for ORB check (%s).",
                        type(orb_fetch_exc).__name__,
                    )
            for _attempt in range(_WA_MAX_RETRIES):
                ticket_num = _generate_whatsapp_tracking_id(complaint_ward or "0")
                driver_display = _base_driver_display
                try:
                    # Reacquire advisory lock and rerun lookup inside each transaction attempt
                    # so rollback/retry never reuses stale or expired ORM objects.
                    dup_result = find_duplicate_complaint(
                        db,
                        image_sha256=img_sha256,
                        image_phash=img_phash,
                        image_bytes=wa_orb_bytes,
                        latitude=lat_val,
                        longitude=lng_val,
                        location_address=location_address,
                        category=waste_type,
                    )
                    is_linked_duplicate = (
                        dup_result.action == "link" and dup_result.matched_complaint is not None
                    )
                    dup_of_id = dup_result.matched_complaint.id if is_linked_duplicate else None
                    dup_match_type = dup_result.match_type
                    dup_review_status = (
                        "linked_duplicate"
                        if is_linked_duplicate
                        else ("needs_review" if dup_result.action == "review" else None)
                    )
                    effective_driver_id = (
                        dup_result.matched_complaint.assigned_driver_id
                        if is_linked_duplicate
                        else assigned_driver_id
                    )
                    effective_driver_name = (
                        dup_result.matched_complaint.assigned_driver_name
                        if is_linked_duplicate
                        else assigned_driver_name
                    )
                    if is_linked_duplicate and effective_driver_name:
                        driver_display = effective_driver_name

                    household_tag = f" {citizen.household_id}" if citizen.household_id else ""
                    description = f"Reported via WhatsApp by linked citizen{household_tag} (EcoPulse AI)."
                    image_url_length = Complaint.__table__.c.image_url.type.length
                    if image_url_length is None:
                        raise RuntimeError(
                            "Complaint image_url column must have a defined maximum length."
                        )
                    stable_image_reference = normalize_complaint_image_reference(
                        image_url,
                        max_length=image_url_length,
                    )
                    new_complaint = Complaint(
                        tracking_number=ticket_num,
                        citizen_id=citizen_user_id,
                        whatsapp_citizen_id=citizen.id,
                        ward=complaint_ward or "Unassigned",
                        location_address=location_address,
                        latitude=lat_val,
                        longitude=lng_val,
                        waste_type=waste_type,
                        description=description,
                        image_url=stable_image_reference,
                        image_sha256=img_sha256,
                        image_phash=img_phash,
                        duplicate_of_complaint_id=dup_of_id,
                        duplicate_match_type=dup_match_type,
                        duplicate_review_status=dup_review_status,
                        ai_status="Pending Review",
                        status="Pending",
                        assigned_driver_id=effective_driver_id,
                        assigned_driver_name=effective_driver_name
                    )
                    db.add(new_complaint)
                    db.flush()

                    # Suppress DriverTask only for confirmed auto-linked duplicates.
                    if not is_linked_duplicate and effective_driver_id:
                        db.add(DriverTask(
                            driver_id=effective_driver_id,
                            complaint_id=new_complaint.id,
                            location_name=new_complaint.location_address,
                            status="Pending",
                            route_order=1
                        ))
                    citizen.conversation_state = "IDLE"
                    citizen.pending_complaint_data = None

                    if message_id:
                        from server.models.whatsapp_session import WhatsAppProcessedMessage
                        db.query(WhatsAppProcessedMessage).filter(
                            WhatsAppProcessedMessage.message_id == message_id
                        ).update({
                            "complaint_id": new_complaint.id
                        })

                    matched_ticket = (
                        dup_result.matched_complaint.tracking_number
                        if dup_result.matched_complaint is not None
                        else None
                    )
                    db.commit()
                    break

                except Exception as exc:
                    db.rollback()
                    citizen.conversation_state = _state_before
                    citizen.pending_complaint_data = _pending_before

                    if _is_tracking_number_collision(exc):
                        if _attempt < _WA_MAX_RETRIES - 1:
                            logger.warning(
                                "[WHATSAPP COMPLAINT] Tracking number collision on attempt %d/%d (%s); retrying.",
                                _attempt + 1,
                                _WA_MAX_RETRIES,
                                ticket_num,
                            )
                            continue
                        raise RuntimeError(
                            f"Could not generate a unique WhatsApp tracking number after {_WA_MAX_RETRIES} attempts."
                        ) from exc
                    logger.error(
                        "[WHATSAPP COMPLAINT] Failed to atomically persist complaint and task: %s", exc
                    )
                    raise

            if is_linked_duplicate and matched_ticket:
                reply = strings["waste_duplicate_linked"].format(
                    ticket=ticket_num,
                    original_ticket=matched_ticket,
                    location=location_address,
                    driver=driver_display,
                    coins=citizen.eco_coins,
                )
            elif dup_review_status == "needs_review" and matched_ticket:
                reply = strings["waste_duplicate_review"].format(
                    ticket=ticket_num,
                    original_ticket=matched_ticket,
                    location=location_address,
                    driver=driver_display,
                    coins=citizen.eco_coins,
                )
            else:
                reply = strings["report_success"].format(
                    ticket=ticket_num,
                    location=location_address,
                    driver=driver_display,
                    coins=citizen.eco_coins,
                )
            report_buttons = [
                ("MENU_MY_COMPLAINTS", "माझ्या तक्रारी" if lang == "mr" else "My Complaints"),
                ("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")
            ]
            report_interactive = WhatsAppService.build_quick_buttons_interactive(reply, report_buttons)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=report_interactive)
            return {"status": "complaint_created", "ticket": ticket_num, "reply": reply}

        # ----------------------------------------------------------------
        # STEP 4: Dashboard Menu Selection Routing (8 options & Interactive Actions)
        # ----------------------------------------------------------------
        lowered = clean_text.lower()

        # Public Event Reporting Keyword / Interactive Action
        if clean_text in {"MENU_REPORT_EVENT", "EVENT", "EVENT_REPORT"} or "event" in lowered or "कार्यक्रम" in lowered or "समारंभ" in lowered or "इव्हेंट" in lowered:
            citizen.conversation_state = "AWAITING_EVENT_CATEGORY"
            citizen.pending_complaint_data = json.dumps({"flow": "event"})
            db.commit()
            reply = strings["event_category_prompt"]
            cat_list = WhatsAppService.build_event_categories_interactive(lang)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=cat_list)
            return {"status": "awaiting_event_category", "reply": reply}

        exact_menu_match = clean_text in {
            "1", "2", "3", "4", "5", "6", "7", "8", "9",
            "MENU_REPORT_WASTE", "REPORT_WASTE",
            "MENU_GENERAL_COMPLAINT", "GENERAL_COMPLAINT",
            "MENU_VEHICLE_TRACKING",
            "MENU_COLLECTION_SCHEDULE",
            "MENU_ECO_WALLET",
            "MENU_MY_COMPLAINTS",
            "MENU_NOTICES",
            "MENU_HELP_LANG",
            "MENU_REPORT_EVENT", "EVENT", "EVENT_REPORT",
            "LANG_EN", "LANG_MR",
            "MENU_FULL_MENU", "FULL_MENU", "OPEN_FULL_MENU",
        }

        # ----------------------------------------------------------------
        # GEMINI CONVERSATIONAL INTELLIGENCE (Phase 1)
        # Evaluates natural language messages before legacy keyword substrings.
        # Bypassed completely if citizen is in an active workflow or if an
        # exact button/numeric shortcut was tapped.
        # ----------------------------------------------------------------
        if not exact_menu_match and citizen.conversation_state == "IDLE" and clean_text:
            from server.services.gemini_service import GeminiService
            ai_res = GeminiService.classify_and_respond(clean_text, preferred_language=lang)
            if ai_res and not ai_res.is_fallback and ai_res.intent:
                if ai_res.intent == "GREETING":
                    return _present_main_menu()

                if ai_res.intent in {"REPORT_WASTE", "GARBAGE_NOT_COLLECTED"}:
                    citizen.conversation_state = "AWAITING_PHOTO"
                    db.commit()
                    reply = strings["ask_photo"]
                    btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
                    interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                    return {"status": "awaiting_photo", "reply": reply, "ai_classified": True, "intent": ai_res.intent}

                if ai_res.intent == "GENERAL_COMPLAINT":
                    citizen.conversation_state = "AWAITING_GENERAL_COMPLAINT"
                    db.commit()
                    reply = strings["general_complaint_prompt"]
                    btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
                    interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                    return {"status": "awaiting_general_complaint", "reply": reply, "ai_classified": True, "intent": "GENERAL_COMPLAINT"}

                if ai_res.intent == "TRACK_COMPLAINT":
                    complaints_query = db.query(Complaint).filter(
                        or_(
                            Complaint.whatsapp_citizen_id == citizen.id,
                            Complaint.citizen_id == citizen.user_id if citizen.user_id else False
                        )
                    ).order_by(Complaint.created_at.desc()).limit(3)
                    user_complaints = complaints_query.all()

                    if not user_complaints:
                        reply = strings["no_complaints"]
                    else:
                        reply = strings["complaints_header"]
                        for c in user_complaints:
                            status_emoji = "⏳" if c.status == "Pending" else ("🚚" if c.status == "In Progress" else "✅")
                            date_str = c.created_at.strftime("%d/%m/%Y") if c.created_at else "Today"
                            reply += f"{status_emoji} *#{c.tracking_number}* ({date_str})\n"
                            reply += f"   प्रकार / Type: {c.waste_type}\n"
                            reply += f"   स्थिती / Status: *{c.status}*\n"
                            if c.assigned_driver_name:
                                reply += f"   गाडी / Vehicle: {c.assigned_driver_name}\n"
                            reply += "\n"

                    btn = [
                        ("MENU_REPORT_WASTE", "नवीन तक्रार" if lang == "mr" else "New Complaint"),
                        ("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")
                    ]
                    interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                    return {"status": "track_complaints", "reply": reply, "ai_classified": True, "intent": "TRACK_COMPLAINT"}

                if ai_res.intent == "COLLECTION_SCHEDULE":
                    reply = strings.get("collection_schedule", strings.get("schedule_unavailable"))
                    btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
                    interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                    return {"status": "collection_schedule", "reply": reply, "ai_classified": True, "intent": "COLLECTION_SCHEDULE"}

                if ai_res.intent == "TRACK_VEHICLE":
                    reply = strings["truck_unavailable"]
                    btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
                    interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                    return {"status": "vehicle_tracking", "reply": reply, "ai_classified": True, "intent": "TRACK_VEHICLE"}

                if ai_res.intent == "CHECK_WALLET":
                    rupees = citizen.eco_coins // 2
                    reply = strings["wallet_info"].format(coins=citizen.eco_coins, rupees=rupees)
                    btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
                    interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                    return {"status": "wallet_info", "reply": reply, "ai_classified": True, "intent": "CHECK_WALLET"}

                if ai_res.intent == "MUNICIPAL_NOTICES":
                    reply = strings.get("municipal_notices", strings.get("notices_unavailable"))
                    btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
                    interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                    return {"status": "municipal_notices", "reply": reply, "ai_classified": True, "intent": "MUNICIPAL_NOTICES"}

                if ai_res.intent == "REGISTER_EVENT":
                    citizen.conversation_state = "AWAITING_EVENT_CATEGORY"
                    citizen.pending_complaint_data = json.dumps({"flow": "event"})
                    db.commit()
                    reply = strings["event_category_prompt"]
                    cat_list = WhatsAppService.build_event_categories_interactive(lang)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=cat_list)
                    return {"status": "awaiting_event_category", "reply": reply, "ai_classified": True, "intent": "REGISTER_EVENT"}

                if ai_res.intent == "GRATITUDE":
                    reply = strings.get("thank_you", "Thank you! / धन्यवाद!")
                    btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
                    interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                    return {"status": "gratitude_acknowledged", "reply": reply, "ai_classified": True, "intent": "GRATITUDE"}

                if ai_res.intent == "HELP":
                    reply = strings["help_text"]
                    btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
                    interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                    return {"status": "help", "reply": reply, "ai_classified": True, "intent": "HELP"}

                if ai_res.intent == "OPEN_MENU":
                    full_menu_text = WhatsAppService.build_full_menu_text(citizen, db, lang=lang)
                    full_menu_list = WhatsAppService.build_main_menu_interactive(
                        lang=lang,
                        greeting_text=full_menu_text,
                    )
                    WhatsAppService.send_meta_whatsapp(
                        citizen.phone_number,
                        message_text=full_menu_text,
                        interactive=full_menu_list,
                    )
                    return {"status": "full_menu_presented", "reply": full_menu_text, "ai_classified": True, "intent": "OPEN_MENU"}

                if ai_res.intent == "CHANGE_LANGUAGE":
                    if ai_res.target_language in {"en", "mr"}:
                        new_lang = ai_res.target_language
                        citizen.preferred_language = new_lang
                        db.commit()
                        all_texts = _build_texts()
                        strings = all_texts[new_lang]
                        reply = strings.get("language_changed", (
                            "Language changed to English 🇬🇧\n\n"
                            if new_lang == "en"
                            else "भाषा मराठी म्हणून सेट केली आहे 🇮🇳\n\n"
                        )) + strings["help_text"]
                        btn = [("MENU_MAIN", "Main Menu" if new_lang == "en" else "मुख्य मेनू")]
                        interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                        WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                        return {"status": "help", "reply": reply, "ai_classified": True, "intent": "CHANGE_LANGUAGE", "language": new_lang}
                    else:
                        citizen.conversation_state = "AWAITING_LANGUAGE"
                        db.commit()
                        prompt_text = WhatsAppTemplates.build_language_selection_prompt(lang)
                        lang_sel = WhatsAppService.build_language_selection_interactive(body_text=prompt_text)
                        WhatsAppService.send_meta_whatsapp(citizen.phone_number, prompt_text, interactive=lang_sel)
                        return {"status": "awaiting_language", "reply": prompt_text, "ai_classified": True, "intent": "CHANGE_LANGUAGE"}

                if ai_res.intent == "MUNICIPAL_FAQ":
                    reply = (ai_res.contextual_reply or "").strip()
                    if not reply:
                        reply = strings["help_text"]
                    primary_btns = WhatsAppService.build_primary_buttons_interactive(lang=lang, body_text=reply)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=primary_btns)
                    return {"status": "faq_answered", "reply": reply, "ai_classified": True, "intent": "MUNICIPAL_FAQ"}

                if ai_res.intent == "UNCLEAR":
                    reply = (ai_res.contextual_reply or "").strip()
                    if not reply:
                        reply = (
                            "आपला संदेश स्पष्ट समजला नाही. आपण खालील पर्यायांमधून निवड करू शकता:"
                            if lang == "mr"
                            else "I couldn't quite understand your request. You can choose from the options below:"
                        )
                    primary_btns = WhatsAppService.build_primary_buttons_interactive(lang=lang, body_text=reply)
                    WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=primary_btns)
                    return {"status": "unclear_clarified", "reply": reply, "ai_classified": True, "intent": "UNCLEAR"}

        # Deterministic Gratitude
        if clean_text in {"GRATITUDE", "THANKS", "THANK_YOU"} or lowered in {"thank you", "thanks", "thank u", "धन्यवाद", "आभारी आहे", "shukriya"}:
            reply = strings.get("thank_you", "Thank you! / धन्यवाद!")
            btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
            interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
            return {"status": "gratitude_acknowledged", "reply": reply}

        # Option 1: Report Waste
        if clean_text in {"MENU_REPORT_WASTE", "1"} or "report" in lowered or "तक्रार नोंद" in lowered:
            citizen.conversation_state = "AWAITING_PHOTO"
            db.commit()
            reply = strings["ask_photo"]
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
            return {"status": "awaiting_photo", "reply": reply}

        # Option 2: General Complaint
        if clean_text in {"MENU_GENERAL_COMPLAINT", "2"} or "general" in lowered or "सामान्य" in lowered:
            citizen.conversation_state = "AWAITING_GENERAL_COMPLAINT"
            db.commit()
            reply = strings["general_complaint_prompt"]
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply)
            return {"status": "awaiting_general_complaint", "reply": reply}

        # Handle AWAITING_GENERAL_COMPLAINT state — create a general complaint from free text
        if citizen.conversation_state == "AWAITING_GENERAL_COMPLAINT" and clean_text:
            citizen_user_id = citizen.user_id
            linked_user = db.query(User).filter(User.id == citizen_user_id).first() if citizen_user_id else None
            complaint_ward = WhatsAppService.authoritative_linked_citizen_ward(citizen, linked_user)
            driver_display = "नियुक्ती प्रलंबित" if lang == "mr" else "Pending Assignment"

            _state_before = citizen.conversation_state
            for _attempt in range(_WA_MAX_RETRIES):
                ticket_num = _generate_whatsapp_tracking_id(complaint_ward or "0")
                try:
                    new_complaint = Complaint(
                        tracking_number=ticket_num,
                        citizen_id=citizen_user_id,
                        whatsapp_citizen_id=citizen.id,
                        ward=complaint_ward or "Unassigned",
                        location_address="Location not provided",
                        waste_type="General Complaint",
                        description=clean_text[:500],
                        ai_status="Pending Review",
                        ai_confidence=None,
                        status="Pending",
                        assigned_driver_id=None,
                        assigned_driver_name=None
                    )
                    db.add(new_complaint)
                    db.flush()
                    citizen.conversation_state = "IDLE"
                    db.commit()
                    break
                except Exception as exc:
                    db.rollback()
                    citizen.conversation_state = _state_before
                    if _is_tracking_number_collision(exc):
                        if _attempt < _WA_MAX_RETRIES - 1:
                            continue
                        raise RuntimeError("Could not generate unique tracking number.") from exc
                    raise

            reply = strings["general_complaint_received"].format(
                ticket=ticket_num,
                description=clean_text[:100] + ("..." if len(clean_text) > 100 else ""),
                driver=driver_display
            )
            gen_buttons = [
                ("MENU_MY_COMPLAINTS", "माझ्या तक्रारी" if lang == "mr" else "My Complaints"),
                ("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")
            ]
            gen_interactive = WhatsAppService.build_quick_buttons_interactive(reply, gen_buttons)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=gen_interactive)
            return {"status": "awaiting_general_complaint", "ticket": ticket_num, "reply": reply}

        # Option 3: Garbage Truck Tracking (stub — no live GPS available)
        if clean_text in {"MENU_VEHICLE_TRACKING", "3"} or "truck" in lowered or "vehicle" in lowered or "घंटागाडी" in lowered or "गाडी" in lowered:
            reply = strings["truck_unavailable"]
            btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
            interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
            return {"status": "truck_unavailable", "reply": reply}

        # Option 4: Event Planning (keeps MENU_COLLECTION_SCHEDULE callback ID for compatibility)
        if clean_text in {"MENU_COLLECTION_SCHEDULE", "4"} or "event planning" in lowered or "कार्यक्रम नियोजन" in lowered or "schedule" in lowered or "वेळापत्रक" in lowered:
            flow_id = (getattr(config, "WHATSAPP_EVENT_FLOW_ID", "") or "").strip()
            if not flow_id:
                reply = strings["schedule_unavailable"]
                btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
                interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
                WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
                return {"status": "schedule_unavailable", "reply": reply}

            flow_body = strings["event_flow_body"]
            flow_cta = strings["event_flow_cta"]
            flow_version = "v1" if flow_id == _LEGACY_EVENT_FLOW_ID else "v2"
            flow_token = f"evflow_{flow_version}_{citizen.id}_{secrets.token_hex(8)}"
            citizen.conversation_state = "AWAITING_EVENT_FLOW"
            citizen.pending_complaint_data = json.dumps({"flow": "event_flow", "flow_id": flow_id, "flow_token": flow_token})
            db.commit()
            WhatsAppService.send_meta_flow(
                to_phone=citizen.phone_number,
                body_text=flow_body,
                flow_id=flow_id,
                flow_cta=flow_cta,
                flow_token=flow_token,
                mode=getattr(config, "WHATSAPP_EVENT_FLOW_MODE", "published") or "published",
                flow_action=getattr(config, "WHATSAPP_EVENT_FLOW_ACTION", "navigate") or "navigate",
                screen=(getattr(config, "WHATSAPP_EVENT_FLOW_SCREEN", "") or None),
                fallback_text=flow_body,
            )
            return {
                "status": "event_flow_sent",
                "flow_id": flow_id,
                "flow_token": flow_token,
                "reply": flow_body,
            }

        # Option 5: Eco Wallet
        if clean_text in {"MENU_ECO_WALLET", "5"} or "wallet" in lowered or "coin" in lowered or "वॉलेट" in lowered:
            rupees = citizen.eco_coins // 2
            reply = strings["wallet_info"].format(coins=citizen.eco_coins, rupees=rupees)
            btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
            interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
            return {"status": "wallet_info", "reply": reply}

        # Option 6: My Complaints
        if clean_text in {"MENU_MY_COMPLAINTS", "6"} or "track" in lowered or "स्थिती" in lowered or "my complaint" in lowered or "माझ्या तक्रारी" in clean_text:
            identity_filters = [Complaint.whatsapp_citizen_id == citizen.id]
            if citizen.user_id:
                identity_filters.append(Complaint.citizen_id == citizen.user_id)
            complaints = db.query(Complaint).filter(
                or_(*identity_filters)
            ).order_by(Complaint.id.desc()).limit(5).all()
            if not complaints:
                reply = strings["no_complaints"]
            else:
                lines = [strings["complaints_header"]]
                for c in complaints:
                    status_icon = "⏳" if c.status == "Pending" else ("🚚" if c.status == "In Progress" else "✅")
                    lines.append(
                        f"{status_icon} *#{c.tracking_number}*\n"
                        f"प्रकार: {c.waste_type}\nस्थिती: *{c.status}*\n"
                        f"चालक: {c.assigned_driver_name or ('नियुक्त केला जात आहे' if lang == 'mr' else 'Pending')}\n"
                    )
                reply = "\n".join(lines)
            complaint_buttons = [
                ("MENU_REPORT_WASTE", "कचरा तक्रार" if lang == "mr" else "Report Waste"),
                ("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")
            ]
            interactive = WhatsAppService.build_quick_buttons_interactive(reply, complaint_buttons)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
            return {"status": "track_complaints", "reply": reply}

        # Option 7: Municipal Notices (renumbered — old option 7 was Leaderboard, now completely removed)
        if clean_text in {"MENU_NOTICES", "7"} or "notice" in lowered or "सूचना" in lowered:
            reply = strings["notices_unavailable"]
            btn = [("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")]
            interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
            return {"status": "notices_unavailable", "reply": reply}

        # Direct Language Switch Buttons or Words
        if clean_text == "LANG_EN" or (clean_text not in {"8", "9"} and lowered == "english"):
            new_lang = "en"
            citizen.preferred_language = new_lang
            db.commit()
            all_texts = _build_texts()
            strings = all_texts["en"]
            reply = "Language changed to English 🇬🇧\n\n" + strings["help_text"]
            btn = [("MENU_MAIN", "Main Menu")]
            interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
            return {"status": "help", "reply": reply}

        if clean_text == "LANG_MR" or (clean_text not in {"8", "9"} and lowered in {"marathi", "मराठी"}):
            new_lang = "mr"
            citizen.preferred_language = new_lang
            db.commit()
            all_texts = _build_texts()
            strings = all_texts["mr"]
            reply = "भाषा मराठी म्हणून सेट केली आहे 🇮🇳\n\n" + strings["help_text"]
            btn = [("MENU_MAIN", "मुख्य मेनू")]
            interactive = WhatsAppService.build_quick_buttons_interactive(reply, btn)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
            return {"status": "help", "reply": reply}

        # Option 8: Help & Change Language (renumbered; legacy option 9 also preserved for compatibility)
        if clean_text in {"MENU_HELP_LANG", "8", "9"} or "help" in lowered or "मदत" in lowered or "भाषा" in lowered:
            reply = strings["help_text"]
            help_buttons = [
                ("LANG_EN", "English"),
                ("LANG_MR", "मराठी"),
                ("MENU_MAIN", "मुख्य मेनू" if lang == "mr" else "Main Menu")
            ]
            interactive = WhatsAppService.build_quick_buttons_interactive(reply, help_buttons)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=interactive)
            return {"status": "help", "reply": reply}

        # Public Event Reporting Keyword Entry Point
        if clean_text in {"MENU_REPORT_EVENT", "EVENT", "EVENT_REPORT"} or "event" in lowered or "कार्यक्रम" in lowered or "समारंभ" in lowered or "इव्हेंट" in lowered:
            citizen.conversation_state = "AWAITING_EVENT_CATEGORY"
            citizen.pending_complaint_data = json.dumps({"flow": "event"})
            db.commit()
            reply = strings["event_category_prompt"]
            cat_list = WhatsAppService.build_event_categories_interactive(lang)
            WhatsAppService.send_meta_whatsapp(citizen.phone_number, reply, interactive=cat_list)
            return {"status": "awaiting_event_category", "reply": reply}

        # Unrecognized message fallback: present menu with helpful feedback
        extra = "⚠️ Unrecognized option / पर्याय उपलब्ध नाही."
        return _present_main_menu(extra_note=extra)
