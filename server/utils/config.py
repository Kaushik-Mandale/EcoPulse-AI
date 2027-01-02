import os
from urllib.parse import urlparse

from dotenv import load_dotenv

load_dotenv()


def normalize_environment(value: str | None) -> str:
    return (value or "").strip().lower()


# Environments that may mutate the database schema during application startup.
_MUTATION_ALLOWED_ENVS: frozenset[str] = frozenset(
    {"development", "dev", "local", "test", "testing"}
)

# All recognized environments. Any value outside this set is unknown/misconfigured.
_RECOGNIZED_ENVS: frozenset[str] = frozenset(
    {"development", "dev", "local", "test", "testing", "staging", "production"}
)


def get_environment() -> str:
    """Return the normalized, validated application environment.

    Deterministic conflict validation and fail-closed policy:
    - If only ENV is set, validate ENV.
    - If only ENVIRONMENT is set, validate ENVIRONMENT.
    - If neither is set (or both empty), raise RuntimeError.
    - If both are set and disagree after normalization, raise RuntimeError.
    - If both are set and agree after normalization, accept the value.
    - Unknown/unrecognized values always raise RuntimeError.
    """
    raw_env = os.getenv("ENV")
    raw_environment = os.getenv("ENVIRONMENT")

    norm_env = normalize_environment(raw_env)
    norm_environment = normalize_environment(raw_environment)

    if not norm_env and not norm_environment:
        raise RuntimeError(
            "CONFIGURATION ERROR: Neither ENV nor ENVIRONMENT is set. "
            f"Set ENV to one of: {', '.join(sorted(_RECOGNIZED_ENVS))}."
        )

    if norm_env and norm_environment and norm_env != norm_environment:
        raise RuntimeError(
            f"CONFIGURATION CONFLICT: ENV={raw_env!r} and ENVIRONMENT={raw_environment!r} disagree. "
            "Set both to matching values or configure only ENV."
        )

    chosen_raw = raw_env if norm_env else raw_environment
    chosen_norm = norm_env if norm_env else norm_environment

    if chosen_norm not in _RECOGNIZED_ENVS:
        raise RuntimeError(
            f"CONFIGURATION ERROR: ENV={chosen_raw!r} is not a recognized environment. "
            f"Allowed values: {sorted(_RECOGNIZED_ENVS)}. "
            "An unknown environment is never treated as development."
        )
    return chosen_norm


def is_production_environment(value: str | None = None) -> bool:
    if value is not None:
        return normalize_environment(value) == "production"
    try:
        return get_environment() == "production"
    except RuntimeError:
        return False


def is_local_or_test_environment(value: str | None = None) -> bool:
    if value is not None:
        return normalize_environment(value) in _MUTATION_ALLOWED_ENVS
    try:
        return get_environment() in _MUTATION_ALLOWED_ENVS
    except RuntimeError:
        return False


def is_insecure_secret(value: str | None) -> bool:
    normalized = (value or "").strip().lower()
    if not normalized:
        return True
    insecure_values = {
        "secret",
        "changeme",
        "password",
        "default",
        "development",
        "test",
        "replace_with_long_random_secret_key",
        "ecopulse-dev-secret-key-not-for-production",
    }
    return normalized in insecure_values or len((value or "").strip()) < 32


def is_valid_http_origin(value: str) -> bool:
    candidate = (value or "").strip()
    if not candidate:
        return False
    try:
        parsed = urlparse(candidate)
    except ValueError:
        return False
    if parsed.scheme not in {"http", "https"}:
        return False
    if not parsed.netloc:
        return False
    return True


class Config:
    def __init__(self):
        self.reload()

    def reload(self):
        self.PROJECT_NAME: str = os.getenv("PROJECT_NAME", "EcoPulse AI")
        self.VERSION: str = os.getenv("VERSION", os.getenv("PROJECT_VERSION", "1.0.0"))
        # Use get_environment() for fail-closed validation.  If ENV is unset
        # (e.g. during unit-test module import before the test fixture sets it)
        # we fall back to an empty string so that schema_mutation_allowed() returns
        # False and production guards are always triggered correctly.
        try:
            self.ENV: str = get_environment()
        except RuntimeError:
            # Unset or unknown ENV: expose the raw normalized value so callers
            # can inspect it, but do NOT default it to "development".
            self.ENV = normalize_environment(os.getenv("ENV") or os.getenv("ENVIRONMENT") or "")
        self.SECRET_KEY: str = (os.getenv("SECRET_KEY", "") or "").strip()
        self.PORT: int = int(os.getenv("PORT", 8000))
        self.WHATSAPP_PROVIDER: str = os.getenv("WHATSAPP_PROVIDER", "meta").strip().lower()
        self.WHATSAPP_TOKEN: str = (os.getenv("WHATSAPP_TOKEN", "") or "").strip()
        self.WHATSAPP_PHONE_NUMBER_ID: str = (os.getenv("WHATSAPP_PHONE_NUMBER_ID", "") or "").strip()
        self.WHATSAPP_VERIFY_TOKEN: str = (os.getenv("WHATSAPP_VERIFY_TOKEN") or "").strip()
        if not self.WHATSAPP_VERIFY_TOKEN and not is_production_environment(self.ENV):
            self.WHATSAPP_VERIFY_TOKEN = "dev-whatsapp-verify-token"
        self.WHATSAPP_BUSINESS_PHONE: str = os.getenv("WHATSAPP_BUSINESS_PHONE", "")
        self.WHATSAPP_GRAPH_API_VERSION: str = os.getenv("WHATSAPP_GRAPH_API_VERSION", "v20.0")
        self.META_APP_SECRET: str = (os.getenv("META_APP_SECRET", "") or "").strip()
        self.MAX_UPLOAD_SIZE: int = int(os.getenv("MAX_UPLOAD_SIZE", 10 * 1024 * 1024))
        self.DUPLICATE_IMAGE_WINDOW_DAYS: int = int(os.getenv("DUPLICATE_IMAGE_WINDOW_DAYS", "30"))
        self.DUPLICATE_IMAGE_PHASH_THRESHOLD: int = int(os.getenv("DUPLICATE_IMAGE_PHASH_THRESHOLD", "10"))
        self.DUPLICATE_IMAGE_DISTANCE_METERS: float = float(os.getenv("DUPLICATE_IMAGE_DISTANCE_METERS", "250"))
        self.DUPLICATE_IMAGE_ORB_ENABLED: bool = (
            os.getenv("DUPLICATE_IMAGE_ORB_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
        )
        try:
            self.DUPLICATE_IMAGE_ORB_MIN_MATCHES: int = max(
                4, int(os.getenv("DUPLICATE_IMAGE_ORB_MIN_MATCHES", "25"))
            )
        except (ValueError, TypeError):
            self.DUPLICATE_IMAGE_ORB_MIN_MATCHES = 25
        try:
            self.DUPLICATE_IMAGE_ORB_MIN_INLIERS: int = max(
                4, int(os.getenv("DUPLICATE_IMAGE_ORB_MIN_INLIERS", "15"))
            )
        except (ValueError, TypeError):
            self.DUPLICATE_IMAGE_ORB_MIN_INLIERS = 15
        try:
            self.DUPLICATE_IMAGE_ORB_MAX_CANDIDATES: int = min(
                50, max(1, int(os.getenv("DUPLICATE_IMAGE_ORB_MAX_CANDIDATES", "10")))
            )
        except (ValueError, TypeError):
            self.DUPLICATE_IMAGE_ORB_MAX_CANDIDATES = 10
        self.WHATSAPP_EVENT_FLOW_ID: str = os.getenv("WHATSAPP_EVENT_FLOW_ID", "1766727588136722").strip()
        self.WHATSAPP_EVENT_FLOW_MODE: str = os.getenv("WHATSAPP_EVENT_FLOW_MODE", "published").strip().lower()
        self.WHATSAPP_EVENT_FLOW_ACTION: str = os.getenv("WHATSAPP_EVENT_FLOW_ACTION", "navigate").strip().lower()
        self.WHATSAPP_EVENT_FLOW_SCREEN: str = os.getenv("WHATSAPP_EVENT_FLOW_SCREEN", "").strip()
        self.MEDIA_STORAGE_BACKEND: str = os.getenv("MEDIA_STORAGE_BACKEND", "").strip().lower()
        self.R2_ACCOUNT_ID: str = (os.getenv("R2_ACCOUNT_ID", "") or "").strip()
        self.R2_ENDPOINT_URL: str = (os.getenv("R2_ENDPOINT_URL", "") or "").strip()
        self.R2_BUCKET_NAME: str = (os.getenv("R2_BUCKET_NAME", "") or "").strip()
        self.R2_ACCESS_KEY_ID: str = (os.getenv("R2_ACCESS_KEY_ID", "") or "").strip()
        self.R2_SECRET_ACCESS_KEY: str = (os.getenv("R2_SECRET_ACCESS_KEY", "") or "").strip()
        # Twilio credentials kept for existing WhatsApp bot (whatsapp_service.py)
        self.TWILIO_ACCOUNT_SID: str = (os.getenv("TWILIO_ACCOUNT_SID", "") or "").strip()
        self.TWILIO_AUTH_TOKEN: str = (os.getenv("TWILIO_AUTH_TOKEN", "") or "").strip()
        self.TWILIO_WHATSAPP_NUMBER: str = os.getenv("TWILIO_WHATSAPP_NUMBER", "whatsapp:+14155238886")
        self.TWILIO_WEBHOOK_URL: str = (os.getenv("TWILIO_WEBHOOK_URL", "") or "").strip()

        # Meta WhatsApp Cloud API OTP delivery configuration
        # META_WHATSAPP_ACCESS_TOKEN and META_WHATSAPP_PHONE_NUMBER_ID alias the existing
        # WHATSAPP_TOKEN / WHATSAPP_PHONE_NUMBER_ID bot credentials if not separately set.
        self.META_WHATSAPP_ACCESS_TOKEN: str = (
            os.getenv("META_WHATSAPP_ACCESS_TOKEN", "") or
            os.getenv("WHATSAPP_TOKEN", "") or ""
        ).strip()
        self.META_WHATSAPP_PHONE_NUMBER_ID: str = (
            os.getenv("META_WHATSAPP_PHONE_NUMBER_ID", "") or
            os.getenv("WHATSAPP_PHONE_NUMBER_ID", "") or ""
        ).strip()
        self.META_OTP_TEMPLATE_NAME: str = os.getenv("META_OTP_TEMPLATE_NAME", "ecopulse_otp").strip()
        self.META_OTP_TEMPLATE_LANGUAGE: str = os.getenv("META_OTP_TEMPLATE_LANGUAGE", "en").strip()
        self.META_GRAPH_API_VERSION: str = (
            os.getenv("META_GRAPH_API_VERSION", "") or
            os.getenv("WHATSAPP_GRAPH_API_VERSION", "v22.0") or "v22.0"
        ).strip()
        self.META_OTP_TEMPLATE_CATEGORY: str = os.getenv("META_OTP_TEMPLATE_CATEGORY", "AUTHENTICATION").strip().upper()
        self.META_OTP_TEMPLATE_HAS_BUTTON: bool = (
            os.getenv("META_OTP_TEMPLATE_HAS_BUTTON", "true").strip().lower() == "true"
        )
        self.META_OTP_TEMPLATE_HAS_BUTTON_EXPLICIT: bool = "META_OTP_TEMPLATE_HAS_BUTTON" in os.environ
        self.META_OTP_TEMPLATE_HAS_URL_BUTTON: bool = (
            os.getenv("META_OTP_TEMPLATE_HAS_URL_BUTTON", "true").strip().lower() == "true"
        )
        # For OTP delivery: production must use meta_whatsapp; non-production
        # (dev/test) defaults to "development" (mock); unknown/unset ENV defaults
        # to "development" so the mock provider is never accidentally activated in
        # production (production guard in validate_production_settings enforces this).
        _env_is_mutation_allowed = self.ENV in _MUTATION_ALLOWED_ENVS
        self.OTP_DELIVERY_PROVIDER: str = os.getenv(
            "OTP_DELIVERY_PROVIDER",
            "meta_whatsapp" if self.ENV == "production" else (
                "development" if _env_is_mutation_allowed else "disabled"
            )
        ).strip().lower()

        # SMS Gateway & Mobile OTP configuration (Indian DLT-compliant gateway)
        self.SMS_PROVIDER: str = os.getenv(
            "SMS_PROVIDER",
            "msg91" if self.ENV == "production" else ("mock" if _env_is_mutation_allowed else "disabled")
        ).strip().lower()
        self.SMS_API_KEY: str = (os.getenv("SMS_API_KEY", "") or "").strip()
        self.SMS_SENDER_ID: str = (os.getenv("SMS_SENDER_ID", "ECPULS") or "ECPULS").strip()
        self.SMS_TEMPLATE_ID: str = (os.getenv("SMS_TEMPLATE_ID", "") or "").strip()
        self.SMS_OTP_EXPIRY_SECONDS: int = int(os.getenv("SMS_OTP_EXPIRY_SECONDS", "300"))
        self.SMS_RESEND_COOLDOWN_SECONDS: int = int(os.getenv("SMS_RESEND_COOLDOWN_SECONDS", "60"))

        # Municipality branding & configuration
        self.MUNICIPALITY_NAME: str = os.getenv("MUNICIPALITY_NAME", "Dhule Municipal Waste Management")
        self.MUNICIPALITY_NAME_MR: str = os.getenv("MUNICIPALITY_NAME_MR", "धुळे महानगरपालिका स्वच्छता व्यवस्थापन")
        self.FRONTEND_URL: str = os.getenv("FRONTEND_URL", "https://ecopulse-ai-frontend.onrender.com/").rstrip("/") + "/"
        self.TRACKING_PREFIX: str = os.getenv("TRACKING_PREFIX", "DHL-")

        # Gemini Conversational Intelligence (Phase 1)
        self.GEMINI_API_KEY: str = (os.getenv("GEMINI_API_KEY", "") or "").strip()
        self.GEMINI_MODEL: str = (os.getenv("GEMINI_MODEL", "gemini-2.5-flash") or "gemini-2.5-flash").strip()
        try:
            self.GEMINI_TIMEOUT_SECONDS: float = float(os.getenv("GEMINI_TIMEOUT_SECONDS", "4.0"))
        except (ValueError, TypeError):
            self.GEMINI_TIMEOUT_SECONDS = 4.0

        # External Waste Image Classifier (Stage B — separate from ImageGuard Stage A)
        self.WASTE_CLASSIFIER_ENABLED: bool = (
            os.getenv("WASTE_CLASSIFIER_ENABLED", "false").strip().lower() in {"1", "true", "yes", "on"}
        )
        self.WASTE_CLASSIFIER_URL: str = (os.getenv("WASTE_CLASSIFIER_URL", "") or "").strip().rstrip("/")
        self.WASTE_CLASSIFIER_API_TOKEN: str = (os.getenv("WASTE_CLASSIFIER_API_TOKEN", "") or "").strip()
        try:
            self.WASTE_CLASSIFIER_TIMEOUT_SECONDS: float = float(
                os.getenv("WASTE_CLASSIFIER_TIMEOUT_SECONDS", "15.0")
            )
        except (ValueError, TypeError):
            self.WASTE_CLASSIFIER_TIMEOUT_SECONDS = 15.0
        try:
            self.WASTE_CLASSIFIER_MAX_IMAGE_BYTES: int = int(
                os.getenv("WASTE_CLASSIFIER_MAX_IMAGE_BYTES", str(10 * 1024 * 1024))
            )
        except (ValueError, TypeError):
            self.WASTE_CLASSIFIER_MAX_IMAGE_BYTES = 10 * 1024 * 1024
        try:
            self.WASTE_CLASSIFIER_MIN_CONFIDENCE: float = float(
                os.getenv("WASTE_CLASSIFIER_MIN_CONFIDENCE", "0.60")
            )
        except (ValueError, TypeError):
            self.WASTE_CLASSIFIER_MIN_CONFIDENCE = 0.60
        try:
            self.WASTE_CLASSIFIER_BLUR_THRESHOLD: float = max(
                0.0, float(os.getenv("WASTE_CLASSIFIER_BLUR_THRESHOLD", "60.0"))
            )
        except (ValueError, TypeError):
            self.WASTE_CLASSIFIER_BLUR_THRESHOLD = 60.0
        try:
            self.WASTE_CLASSIFIER_MIN_RESOLUTION: int = max(
                32, int(os.getenv("WASTE_CLASSIFIER_MIN_RESOLUTION", "160"))
            )
        except (ValueError, TypeError):
            self.WASTE_CLASSIFIER_MIN_RESOLUTION = 160
        try:
            self.WASTE_CLASSIFIER_MIN_BRIGHTNESS: float = max(
                0.0, min(255.0, float(os.getenv("WASTE_CLASSIFIER_MIN_BRIGHTNESS", "35.0")))
            )
        except (ValueError, TypeError):
            self.WASTE_CLASSIFIER_MIN_BRIGHTNESS = 35.0
        try:
            self.WASTE_CLASSIFIER_MAX_BRIGHTNESS: float = max(
                0.0, min(255.0, float(os.getenv("WASTE_CLASSIFIER_MAX_BRIGHTNESS", "240.0")))
            )
        except (ValueError, TypeError):
            self.WASTE_CLASSIFIER_MAX_BRIGHTNESS = 240.0

    @property
    def CORS_ORIGINS(self) -> list[str]:
        raw = os.getenv("CORS_ORIGINS", os.getenv("BACKEND_CORS_ORIGINS", "")).strip()
        parsed: list[str] = []
        if raw:
            parsed = [orig.strip().rstrip("/") for orig in raw.split(",") if orig.strip()]
        if not parsed:
            env = normalize_environment(os.getenv("ENV", os.getenv("ENVIRONMENT", self.ENV)))
            if env == "production":
                return []
            parsed = [
                "http://localhost:5173",
                "http://127.0.0.1:5173",
                "http://localhost:3000",
                "https://ecopulse-ai-frontend.onrender.com",
            ]
        invalid = [origin for origin in parsed if not is_valid_http_origin(origin)]
        if invalid:
            raise ValueError(f"Invalid CORS origin configured: {invalid[0]}")
        return parsed

    def validate_production_settings(self) -> None:
        self.reload()
        env_name = normalize_environment(os.getenv("ENV", os.getenv("ENVIRONMENT", self.ENV)))
        if env_name != "production":
            return

        secret_key = (os.getenv("SECRET_KEY", self.SECRET_KEY) or "").strip()
        if is_insecure_secret(secret_key):
            raise RuntimeError("CRITICAL CONFIGURATION ERROR: SECRET_KEY must be set to a strong, non-empty value in production environment.")

        cors_origins = self.CORS_ORIGINS
        if not cors_origins:
            raise RuntimeError("CRITICAL CONFIGURATION ERROR: CORS_ORIGINS (or BACKEND_CORS_ORIGINS) must be set to a non-empty list of allowed origins in production environment.")

        if any("localhost" in origin.lower() or "127.0.0.1" in origin.lower() for origin in cors_origins):
            raise RuntimeError("CRITICAL CONFIGURATION ERROR: localhost development origins are not permitted in production CORS configuration.")

        storage_backend = (
            os.getenv("MEDIA_STORAGE_BACKEND") or self.MEDIA_STORAGE_BACKEND
        ).strip().lower()
        if storage_backend != "r2":
            raise RuntimeError(
                "CRITICAL CONFIGURATION ERROR: MEDIA_STORAGE_BACKEND must be 'r2'."
            )
        missing_r2 = [
            name for name, value in {
                "R2_ACCOUNT_ID": os.getenv("R2_ACCOUNT_ID") or self.R2_ACCOUNT_ID,
                "R2_BUCKET_NAME": os.getenv("R2_BUCKET_NAME") or self.R2_BUCKET_NAME,
                "R2_ACCESS_KEY_ID": os.getenv("R2_ACCESS_KEY_ID") or self.R2_ACCESS_KEY_ID,
                "R2_SECRET_ACCESS_KEY": os.getenv("R2_SECRET_ACCESS_KEY") or self.R2_SECRET_ACCESS_KEY,
            }.items() if not value
        ]
        if missing_r2:
            raise RuntimeError(
                "CRITICAL CONFIGURATION ERROR: Cloudflare R2 storage settings are incomplete: "
                + ", ".join(missing_r2)
            )
        if (os.getenv("R2_PUBLIC_URL") or os.getenv("R2_CUSTOM_DOMAIN") or "").strip():
            raise RuntimeError(
                "CRITICAL CONFIGURATION ERROR: R2_PUBLIC_URL and R2_CUSTOM_DOMAIN must remain unset for private media."
            )

        mfa_encryption_key = (os.getenv("MFA_ENCRYPTION_KEY") or "").strip()
        try:
            from cryptography.fernet import Fernet
            Fernet(mfa_encryption_key.encode("ascii"))
        except (ValueError, UnicodeEncodeError):
            raise RuntimeError(
                "CRITICAL CONFIGURATION ERROR: MFA_ENCRYPTION_KEY must be a valid Fernet key in production."
            ) from None

        provider = (os.getenv("WHATSAPP_PROVIDER") or "").strip().lower()
        if provider == "meta":
            missing = [
                name for name, value in {
                    "WHATSAPP_VERIFY_TOKEN": (os.getenv("WHATSAPP_VERIFY_TOKEN") or self.WHATSAPP_VERIFY_TOKEN or "").strip(),
                    "META_APP_SECRET": (os.getenv("META_APP_SECRET") or self.META_APP_SECRET or "").strip(),
                    "WHATSAPP_TOKEN": (os.getenv("WHATSAPP_TOKEN") or self.WHATSAPP_TOKEN or "").strip(),
                    "WHATSAPP_PHONE_NUMBER_ID": (os.getenv("WHATSAPP_PHONE_NUMBER_ID") or self.WHATSAPP_PHONE_NUMBER_ID or "").strip(),
                }.items() if not value
            ]
            if missing:
                raise RuntimeError(
                    "CRITICAL CONFIGURATION ERROR: Meta WhatsApp production settings are incomplete: "
                    + ", ".join(missing)
                )

        if provider == "twilio":
            twilio_account_sid = (os.getenv("TWILIO_ACCOUNT_SID") or self.TWILIO_ACCOUNT_SID or "").strip()
            twilio_auth_token = (os.getenv("TWILIO_AUTH_TOKEN") or self.TWILIO_AUTH_TOKEN or "").strip()
            twilio_webhook_url = (os.getenv("TWILIO_WEBHOOK_URL") or self.TWILIO_WEBHOOK_URL or "").strip()
            if not twilio_account_sid or not twilio_auth_token or not twilio_webhook_url:
                raise RuntimeError("CRITICAL CONFIGURATION ERROR: Twilio production settings require TWILIO_ACCOUNT_SID, TWILIO_AUTH_TOKEN and TWILIO_WEBHOOK_URL.")

        # Validate Meta OTP delivery in production
        otp_provider = (os.getenv("OTP_DELIVERY_PROVIDER") or "").strip().lower()
        if otp_provider == "meta_whatsapp":
            missing_otp = []
            if not self.META_WHATSAPP_ACCESS_TOKEN:
                missing_otp.append("META_WHATSAPP_ACCESS_TOKEN (or WHATSAPP_TOKEN)")
            if not self.META_WHATSAPP_PHONE_NUMBER_ID:
                missing_otp.append("META_WHATSAPP_PHONE_NUMBER_ID (or WHATSAPP_PHONE_NUMBER_ID)")
            if missing_otp:
                raise RuntimeError(
                    "CRITICAL CONFIGURATION ERROR: Meta WhatsApp OTP delivery settings are incomplete: "
                    + ", ".join(missing_otp)
                )



config = Config()
