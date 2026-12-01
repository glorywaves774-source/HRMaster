"""Configuration classes. All secrets come from environment variables (see .env.example)."""
import os
from datetime import timedelta


def _database_url(default: str) -> str:
    url = os.environ.get("DATABASE_URL", default)
    # Render/Heroku style URLs -> SQLAlchemy psycopg3 driver
    if url.startswith("postgres://"):
        url = "postgresql+psycopg://" + url[len("postgres://"):]
    elif url.startswith("postgresql://"):
        url = "postgresql+psycopg://" + url[len("postgresql://"):]
    return url


class BaseConfig:
    APP_NAME = "HRMaster+"
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-only-insecure-key-change-me")
    SQLALCHEMY_DATABASE_URI = _database_url("sqlite:///hrmaster-dev.db")  # relative to instance/
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}

    # Sessions & cookies
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = False
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_DURATION = timedelta(days=14)
    PERMANENT_SESSION_LIFETIME = timedelta(hours=8)

    # CSRF
    WTF_CSRF_ENABLED = True
    WTF_CSRF_TIME_LIMIT = 60 * 60 * 8

    # Uploads
    LOGO_MAX_BYTES = 1 * 1024 * 1024
    DOCUMENT_MAX_BYTES = 10 * 1024 * 1024
    PHOTO_MAX_BYTES = 3 * 1024 * 1024
    MAX_CONTENT_LENGTH = 12 * 1024 * 1024
    STORAGE_BACKEND = os.environ.get("STORAGE_BACKEND", "database")  # "database" | "s3"
    S3_BUCKET = os.environ.get("S3_BUCKET")
    S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL")  # e.g. Cloudflare R2 / Backblaze B2 endpoint
    S3_REGION = os.environ.get("S3_REGION", "auto")
    S3_ACCESS_KEY_ID = os.environ.get("S3_ACCESS_KEY_ID")
    S3_SECRET_ACCESS_KEY = os.environ.get("S3_SECRET_ACCESS_KEY")

    # Field-level encryption (Ghana Card, SSNIT, TIN, bank account, salary)
    FIELD_ENCRYPTION_KEYS = os.environ.get("FIELD_ENCRYPTION_KEYS", "")
    BLIND_INDEX_KEY = os.environ.get("BLIND_INDEX_KEY", "")

    # Account security
    LOGIN_MAX_ATTEMPTS = int(os.environ.get("LOGIN_MAX_ATTEMPTS", 5))
    LOGIN_LOCKOUT_MINUTES = int(os.environ.get("LOGIN_LOCKOUT_MINUTES", 15))
    PASSWORD_MIN_LENGTH = 10
    INVITATION_TTL_DAYS = 7

    # SaaS
    TRIAL_DAYS = int(os.environ.get("TRIAL_DAYS", 14))
    ALLOW_SELF_SIGNUP = os.environ.get("ALLOW_SELF_SIGNUP", "true").lower() == "true"
    SALES_EMAIL = os.environ.get("SALES_EMAIL", "")
    # Stage 15: AI HR assistant. "anthropic" needs ANTHROPIC_API_KEY; "none" keeps the assistant in
    # passages-only mode (search without generated answers).
    AI_PROVIDER = os.environ.get("AI_PROVIDER") or ("anthropic" if os.environ.get("ANTHROPIC_API_KEY") else "none")
    AI_MODEL = os.environ.get("AI_MODEL", "claude-haiku-5-5")
    AI_MAX_OUTPUT_TOKENS = int(os.environ.get("AI_MAX_OUTPUT_TOKENS", "900"))
    AI_TIMEOUT_SECONDS = float(os.environ.get("AI_TIMEOUT_SECONDS", "30"))

    # Stage 17: notifications delivery. See app/services/channels.py for the backends.
    APP_BASE_URL = os.environ.get("APP_BASE_URL", "").rstrip("/")  # absolute links in e-mails sent by cron
    EMAIL_BACKEND = os.environ.get("EMAIL_BACKEND") or (
        "resend" if os.environ.get("RESEND_API_KEY") else "smtp" if os.environ.get("SMTP_HOST") else "console")
    EMAIL_FROM = os.environ.get("EMAIL_FROM", "")
    EMAIL_FROM_NAME = os.environ.get("EMAIL_FROM_NAME", "HRMaster+")
    RESEND_API_KEY = os.environ.get("RESEND_API_KEY")
    SMTP_HOST = os.environ.get("SMTP_HOST")
    SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
    SMTP_USERNAME = os.environ.get("SMTP_USERNAME")
    SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD")
    SMS_BACKEND = os.environ.get("SMS_BACKEND") or (
        "hubtel" if os.environ.get("HUBTEL_CLIENT_ID") else "arkesel" if os.environ.get("ARKESEL_API_KEY") else "none")
    SMS_SENDER_ID = os.environ.get("SMS_SENDER_ID", "HRMaster")
    HUBTEL_CLIENT_ID = os.environ.get("HUBTEL_CLIENT_ID")
    HUBTEL_CLIENT_SECRET = os.environ.get("HUBTEL_CLIENT_SECRET")
    ARKESEL_API_KEY = os.environ.get("ARKESEL_API_KEY")
    CHANNEL_TIMEOUT_SECONDS = float(os.environ.get("CHANNEL_TIMEOUT_SECONDS", "15"))
    PASSWORD_RESET_MINUTES = 60

    # Stage 19: web push (VAPID). Generate keys with `flask pwa vapid-keys`.
    VAPID_PUBLIC_KEY = os.environ.get("VAPID_PUBLIC_KEY")
    VAPID_PRIVATE_KEY = os.environ.get("VAPID_PRIVATE_KEY")
    VAPID_SUBJECT = os.environ.get("VAPID_SUBJECT", "mailto:support@hrmaster.app")
    PUSH_BACKEND = os.environ.get("PUSH_BACKEND", "webpush")
    # Stage 20: public API and webhooks
    API_RATE_LIMIT_PER_MINUTE = int(os.environ.get("API_RATE_LIMIT_PER_MINUTE", "120"))
    WEBHOOK_BACKEND = os.environ.get("WEBHOOK_BACKEND", "http")          # http | memory (tests)
    WEBHOOK_ALLOW_HTTP = os.environ.get("WEBHOOK_ALLOW_HTTP", "0") == "1"   # development only
    WEBHOOK_ALLOW_PRIVATE = os.environ.get("WEBHOOK_ALLOW_PRIVATE", "0") == "1"  # development only

    # Stage 18: billing. Prices exclude VAT; see app/services/billing.py.
    ENV_NAME = "base"
    PAYSTACK_SECRET_KEY = os.environ.get("PAYSTACK_SECRET_KEY")
    PAYSTACK_PUBLIC_KEY = os.environ.get("PAYSTACK_PUBLIC_KEY")
    PAYMENTS_PROVIDER = os.environ.get("PAYMENTS_PROVIDER") or ("paystack" if os.environ.get("PAYSTACK_SECRET_KEY")
                                                                else "fake")
    ALLOW_FAKE_PAYMENTS = os.environ.get("ALLOW_FAKE_PAYMENTS", "").lower() in ("1", "true", "yes")
    BILLING_VAT_REGISTERED = os.environ.get("BILLING_VAT_REGISTERED", "true").lower() in ("1", "true", "yes")
    BILLING_SELLER_NAME = os.environ.get("BILLING_SELLER_NAME", "HRMaster+ Ltd")
    BILLING_SELLER_ADDRESS = os.environ.get("BILLING_SELLER_ADDRESS", "Accra, Ghana")
    BILLING_SELLER_TIN = os.environ.get("BILLING_SELLER_TIN", "")
    BILLING_SELLER_EMAIL = os.environ.get("BILLING_SELLER_EMAIL", "billing@hrmaster.app")
    BILLING_GRACE_DAYS = int(os.environ.get("BILLING_GRACE_DAYS", "7"))
    BILLING_INVOICE_DUE_DAYS = 7

    SECURITY_HEADERS = True
    HSTS = False
    TRUST_PROXY = False


class DevelopmentConfig(BaseConfig):
    DEBUG = True
    ENV_NAME = "development"


class TestingConfig(BaseConfig):
    TESTING = True
    SECRET_KEY = "test-secret-key"
    SQLALCHEMY_DATABASE_URI = _database_url(os.environ.get("TEST_DATABASE_URL", "sqlite://"))
    SQLALCHEMY_ENGINE_OPTIONS = {}
    WTF_CSRF_ENABLED = False  # dedicated tests re-enable CSRF
    FIELD_ENCRYPTION_KEYS = "I0jIL8JR6bGat-rxPCdwbfk1DLBAjw5QoIfO2TSQJNM="  # test-only key
    BLIND_INDEX_KEY = "test-blind-index-key"
    STORAGE_BACKEND = "database"
    LOGIN_LOCKOUT_MINUTES = 15
    AI_PROVIDER = "fake"  # deterministic; tests never call a real AI service
    EMAIL_BACKEND = "memory"  # tests never send real e-mail or SMS
    SMS_BACKEND = "memory"
    EMAIL_FROM = "hr@hrmaster.test"
    APP_BASE_URL = "https://hrmaster.test"
    ENV_NAME = "testing"
    PUSH_BACKEND = "memory"
    WEBHOOK_BACKEND = "memory"
    VAPID_PUBLIC_KEY = "BPtestPublicKeyForTestsOnly"
    VAPID_PRIVATE_KEY = "test-private-key"
    PAYMENTS_PROVIDER = "fake"
    PAYSTACK_SECRET_KEY = "sk_test_hrmaster"  # used only to sign/verify webhook bodies in tests


class ProductionConfig(BaseConfig):
    ENV_NAME = "production"
    SESSION_COOKIE_SECURE = True
    REMEMBER_COOKIE_SECURE = True
    PREFERRED_URL_SCHEME = "https"
    HSTS = True
    TRUST_PROXY = True

    @classmethod
    def validate(cls):
        missing = [k for k in ("SECRET_KEY", "DATABASE_URL", "FIELD_ENCRYPTION_KEYS", "BLIND_INDEX_KEY")
                   if not os.environ.get(k)]
        if missing:
            raise RuntimeError(f"Missing required environment variables: {', '.join(missing)}")
        if len(os.environ["SECRET_KEY"]) < 32:
            raise RuntimeError("SECRET_KEY must be at least 32 characters in production.")
        if os.environ.get("STORAGE_BACKEND", "database") == "s3":
            s3_missing = [k for k in ("S3_BUCKET", "S3_ACCESS_KEY_ID", "S3_SECRET_ACCESS_KEY") if not os.environ.get(k)]
            if s3_missing:
                raise RuntimeError(f"STORAGE_BACKEND=s3 requires: {', '.join(s3_missing)}")


CONFIGS = {
    "development": DevelopmentConfig,
    "testing": TestingConfig,
    "production": ProductionConfig,
}
