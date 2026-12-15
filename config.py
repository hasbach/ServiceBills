import os
from datetime import timedelta


class Config:
    # Fail fast if unset: the secret must never be hardcoded or defaulted in production.
    JWT_SECRET_KEY = os.environ["JWT_SECRET_KEY"]
    JWT_ACCESS_TOKEN_EXPIRES = timedelta(hours=8)
    # Prefer a full DATABASE_URL (e.g. Postgres in prod); fall back to a local SQLite file.
    # Managed hosts (Render/Railway/Heroku) emit "postgres://" — normalize to the
    # "postgresql+psycopg2://" form SQLAlchemy 2.x requires.
    _db_url = os.environ.get("DATABASE_URL", f"sqlite:///{os.environ.get('DATABASE_PATH', 'database.db')}")
    if _db_url.startswith("postgres://"):
        _db_url = _db_url.replace("postgres://", "postgresql+psycopg2://", 1)
    elif _db_url.startswith("postgresql://"):
        _db_url = _db_url.replace("postgresql://", "postgresql+psycopg2://", 1)
    SQLALCHEMY_DATABASE_URI = _db_url
    if "postgres" in _db_url:
        # Self-hosted Postgres (max_connections=100) with WEB_CONCURRENCY=4:
        # 12 per worker = 48 per container, so the old and new containers
        # that overlap during a Coolify deploy still fit (96) under the limit.
        SQLALCHEMY_ENGINE_OPTIONS = {
            "pool_size": 8,
            "max_overflow": 4,
            "pool_timeout": 30,
            "pool_pre_ping": True,
        }
    # Comma-separated allowlist; defaults to the local React dev server.
    CORS_ORIGINS = os.environ.get("CORS_ORIGINS", "http://localhost:3000").split(",")

    # --- Phase 2: operational visibility ---
    # Optional: unset means error tracking is simply off (no hard requirement,
    # unlike JWT_SECRET_KEY/FERNET_KEY, since this doesn't guard sensitive data).
    SENTRY_DSN = os.environ.get("SENTRY_DSN")
    SENTRY_ENVIRONMENT = os.environ.get("SENTRY_ENVIRONMENT", "production")

    # --- Phase 3: secrets encryption + object storage ---
    # Fernet key for encrypting per-tenant WhatsApp credentials (required in prod).
    FERNET_KEY = os.environ.get("FERNET_KEY")
    # Uploads: "local" (dev, disk) or "s3" (prod). For Cloudflare R2 set S3_ENDPOINT_URL.
    STORAGE_BACKEND = os.environ.get("STORAGE_BACKEND", "local")
    STORAGE_BUCKET = os.environ.get("STORAGE_BUCKET")
    STORAGE_PREFIX = os.environ.get("STORAGE_PREFIX", "uploads")
    AWS_REGION = os.environ.get("AWS_REGION")
    S3_ENDPOINT_URL = os.environ.get("S3_ENDPOINT_URL")  # Cloudflare R2 / MinIO endpoint

    # --- Phase 4: billing, signup emails, app links ---
    # On Render, RENDER_EXTERNAL_URL is injected automatically, so APP_BASE_URL
    # (used in verification/reset/billing links) resolves with no manual setup.
    APP_BASE_URL = os.environ.get("APP_BASE_URL") or os.environ.get("RENDER_EXTERNAL_URL") or "http://localhost:3000"
    STRIPE_SECRET_KEY = os.environ.get("STRIPE_SECRET_KEY")
    STRIPE_WEBHOOK_SECRET = os.environ.get("STRIPE_WEBHOOK_SECRET")
    # Whish (Lebanon payment gateway) -- see
    # docs/superpowers/specs/2026-08-26-whish-self-serve-billing-design.md.
    # Not yet issued as of 2026-08-26; whish_enabled in /api/billing/config
    # stays False (hiding the self-serve button) until both are set.
    WHISH_CHANNEL = os.environ.get("WHISH_CHANNEL")
    WHISH_SECRET = os.environ.get("WHISH_SECRET")
    # Platform Meta app (WhatsApp Tech Provider) for automatic tenant WhatsApp
    # connection via Embedded Signup -- see specs/001-whatsapp-auto-connect/.
    # Automatic connect stays hidden until APP_ID, APP_SECRET and ES_CONFIG_ID
    # are all set; manual per-tenant credentials never use these.
    META_APP_ID = os.environ.get("META_APP_ID")
    META_APP_SECRET = os.environ.get("META_APP_SECRET")
    META_ES_CONFIG_ID = os.environ.get("META_ES_CONFIG_ID")
    META_ES_COEX_CONFIG_ID = os.environ.get("META_ES_COEX_CONFIG_ID") or os.environ.get("META_ES_CONFIG_ID")
    # Kill switch in case coexistence turns out unavailable for +961 numbers.
    META_COEXISTENCE_ENABLED = os.environ.get("META_COEXISTENCE_ENABLED", "true").strip().lower() not in ("false", "0", "no", "off")
    META_WEBHOOK_VERIFY_TOKEN = os.environ.get("META_WEBHOOK_VERIFY_TOKEN")
    META_GRAPH_VERSION = os.environ.get("META_GRAPH_VERSION", "v24.0")
    # Optional rollout list (comma-separated tenant ids or slugs): only these
    # tenants see automatic connect, e.g. while the app awaits App Review.
    META_AUTO_CONNECT_TENANTS = os.environ.get("META_AUTO_CONNECT_TENANTS", "")
    # Email: "console" (dev/CI, records in-memory), "smtp", or "sendgrid" (recommended
    # in prod -- rides over HTTPS, unlike raw SMTP ports many hosts block outbound).
    MAIL_BACKEND = os.environ.get("MAIL_BACKEND", "console")
    SMTP_HOST = os.environ.get("SMTP_HOST")
    SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
    SMTP_USER = os.environ.get("SMTP_USER")
    SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD")
    SENDGRID_API_KEY = os.environ.get("SENDGRID_API_KEY")
    MAIL_FROM = os.environ.get("MAIL_FROM", "noreply@servicesbills.net")

    # --- On-prem releases (SaaS side) ---
    RELEASE_PUBLISH_SECRET = os.environ.get("RELEASE_PUBLISH_SECRET")
    INSTALLER_URL = os.environ.get("INSTALLER_URL")

    # --- Customer Service AI Agent ---
    CS_AGENT_SECRET = os.environ.get("CS_AGENT_SECRET", "")
    # No platform-wide ElevenLabs or Gemini credentials: each tenant saves its
    # own key / agent id in AI Voice Agent settings (CSAgentSettings, encrypted),
    # and nothing falls back to a global value.

    # --- Deployment mode / on-prem ---
    DEPLOYMENT_MODE = os.environ.get("DEPLOYMENT_MODE", "saas").strip().lower()
    MACHINE_ID = os.environ.get("MACHINE_ID")
    LICENSE_SERVER_URL = os.environ.get("LICENSE_SERVER_URL", "https://servicebills.salloumservices.com").rstrip("/")
    LICENSE_SIGNING_KEY = os.environ.get("LICENSE_SIGNING_KEY")
    APP_VERSION = os.environ.get("APP_VERSION", "dev")
    APP_RELEASE_DATE = os.environ.get("APP_RELEASE_DATE") or None
