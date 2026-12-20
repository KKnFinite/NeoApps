import os
from pathlib import Path

from dotenv import load_dotenv


BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


DEFAULT_DEVELOPMENT_SECRET_KEY = "dev-change-me"
MIN_PRODUCTION_SECRET_KEY_LENGTH = 32


def env_flag(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default

    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return int(default)


def runtime_environment():
    """Use deployment-owned configuration, never the request Host or scheme.

    Render sets RENDER=true automatically. Its service environment does not
    necessarily define the optional Flask/NeoApps environment names.
    """
    if env_flag("RENDER"):
        return "production"
    return os.getenv("NEOAPPS_ENV", os.getenv("FLASK_ENV", "")).strip().lower()


def resolve_database_uri():
    database_url = os.getenv("DATABASE_URL")
    if database_url:
        return database_url

    return f"sqlite:///{BASE_DIR / 'instance' / 'neoapps.sqlite'}"


class Config:
    # Explicit commissioning only. A fresh host serves canonical reads until
    # its private snapshot directory is also activated by the operator.
    NEOERMAC_COORDINATED_PILOT = env_flag("NEOERMAC_COORDINATED_PILOT", False)
    NEOAPPS_SINGLE_HOST_BACKGROUND = env_flag("NEOAPPS_SINGLE_HOST_BACKGROUND", False)
    NEOERMAC_ARCHIVE_DATABASE_URL = os.getenv("NEOERMAC_ARCHIVE_DATABASE_URL")
    NEOERMAC_ARCHIVE_DATABASE_ROLE = os.getenv("NEOERMAC_ARCHIVE_DATABASE_ROLE")
    NEOSTAFFING_RAIDEN_SYNC_ENABLED = env_flag("NEOSTAFFING_RAIDEN_SYNC_ENABLED", False)
    NEOSTAFFING_HISTORY_ENABLED = env_flag("NEOSTAFFING_HISTORY_ENABLED", False)
    NEOSTAFFING_HISTORY_PURGE_ENABLED = env_flag("NEOSTAFFING_HISTORY_PURGE_ENABLED", False)
    NEOSUBZERO_RAMP_ATTENDANCE_ENABLED = env_flag("NEOSUBZERO_RAMP_ATTENDANCE_ENABLED", False)
    NEOSUBZERO_UNLOAD_LOAD_ATTENDANCE_ENABLED = env_flag("NEOSUBZERO_UNLOAD_LOAD_ATTENDANCE_ENABLED", False)
    # Bounded current evidence only; historical analysis/training stays LOCAL.
    FROST_AUTO_COLLECTION = env_flag('FROST_AUTO_COLLECTION', True)
    NEOAPPS_SHARED_METAR_ENABLED = True
    FROST_AUTO_HRRR = env_flag('FROST_AUTO_HRRR', True)
    # Inject a private durable adapter in deployment configuration; no DB/disk fallback.
    EMPLOYEE_RECORD_SIGNATURE_STORAGE = None
    SECRET_KEY = os.getenv("SECRET_KEY")
    NEOAPPS_ENV = runtime_environment()
    STATIC_ASSET_VERSION = os.getenv("STATIC_ASSET_VERSION", "20260928-neoscorpion-seamless-refresh")
    DEBUG = os.getenv("FLASK_DEBUG", "0").lower() in {"1", "true", "yes", "on"}
    DEFAULT_GATEWAY_CODE = os.getenv("DEFAULT_GATEWAY_CODE", "RFD").upper()
    DEFAULT_GATEWAY_NAME = os.getenv("DEFAULT_GATEWAY_NAME", "NeoGateway")
    DEFAULT_GATEWAY_TIMEZONE = os.getenv("DEFAULT_GATEWAY_TIMEZONE", "America/Chicago")
    DEFAULT_GATEWAY_LOGO = os.getenv(
        "DEFAULT_GATEWAY_LOGO",
        "images/icons/neogateway/inapp/neogateway-inapp-128.png",
    )
    LIVE_SCREEN_REFRESH_INTERVAL_MS = max(
        5000,
        env_int("LIVE_SCREEN_REFRESH_INTERVAL_MS", 5000),
    )
    LIVE_REFRESH_SERVER_MIN_INTERVAL_SECONDS = max(
        5,
        env_int("LIVE_REFRESH_SERVER_MIN_INTERVAL_SECONDS", 5),
    )
    # Disabled by default. When explicitly enabled, workers emit rate-limited
    # RSS/high-water observations around selected high-value operations.
    NEOAPPS_MEMORY_DIAGNOSTICS_ENABLED = env_flag(
        "NEOAPPS_MEMORY_DIAGNOSTICS_ENABLED",
        False,
    )
    NEOAPPS_MEMORY_DIAGNOSTICS_SAMPLE_SECONDS = max(
        0,
        int(os.getenv("NEOAPPS_MEMORY_DIAGNOSTICS_SAMPLE_SECONDS", "300")),
    )
    BREVO_API_KEY = os.getenv("BREVO_API_KEY")
    MAIL_FROM_NAME = os.getenv("MAIL_FROM_NAME", "NeoApps Portal")
    MAIL_FROM_EMAIL = os.getenv(
        "MAIL_FROM_EMAIL",
        "no-reply@neogateway.khriskessler.com",
    )
    APP_BASE_URL = os.getenv("APP_BASE_URL", "http://127.0.0.1:5000")
    EMAIL_VERIFICATION_TOKEN_HOURS = int(
        os.getenv("EMAIL_VERIFICATION_TOKEN_HOURS", "168")
    )
    PASSWORD_RESET_TOKEN_HOURS = int(os.getenv("PASSWORD_RESET_TOKEN_HOURS", "1"))
    EMERGENCY_PASSWORD_EXPIRATION_HOURS = int(
        os.getenv("EMERGENCY_PASSWORD_EXPIRATION_HOURS", "24")
    )
    SECURITY_HEADERS_CSP_ENABLED = env_flag("SECURITY_HEADERS_CSP_ENABLED", True)
    SECURITY_HEADERS_CSP_ALLOW_NON_PRODUCTION = env_flag(
        "SECURITY_HEADERS_CSP_ALLOW_NON_PRODUCTION",
        False,
    )
    SECURITY_HEADERS_HSTS_ENABLED = env_flag("SECURITY_HEADERS_HSTS_ENABLED", True)
    SECURITY_HEADERS_HSTS_ALLOW_NON_PRODUCTION = env_flag(
        "SECURITY_HEADERS_HSTS_ALLOW_NON_PRODUCTION",
        False,
    )
    SECURITY_HEADERS_HSTS_MAX_AGE = int(
        os.getenv("SECURITY_HEADERS_HSTS_MAX_AGE", "31536000")
    )
    CSRF_ENABLED = env_flag("CSRF_ENABLED", True)
    CSRF_TOKEN_TTL_SECONDS = int(os.getenv("CSRF_TOKEN_TTL_SECONDS", "7200"))
    # Existing test fixtures opt in where they need to assert CSRF behavior.
    CSRF_PROTECT_TESTING = env_flag("CSRF_PROTECT_TESTING", False)
    AUTH_RATE_LIMIT_ENABLED = env_flag("AUTH_RATE_LIMIT_ENABLED", True)
    AUTH_RATE_LIMIT_STORAGE = os.getenv(
        "AUTH_RATE_LIMIT_STORAGE", "database"
    ).strip().lower()
    AUTH_TRUST_PROXY_HEADERS = env_flag("AUTH_TRUST_PROXY_HEADERS", False)
    AUTH_TRUSTED_PROXY_IPS = tuple(
        value.strip()
        for value in os.getenv("AUTH_TRUSTED_PROXY_IPS", "").split(",")
        if value.strip()
    )
    AUTH_LOGIN_WINDOW_SECONDS = int(os.getenv("AUTH_LOGIN_WINDOW_SECONDS", "900"))
    AUTH_LOGIN_IP_MAX_FAILURES = int(os.getenv("AUTH_LOGIN_IP_MAX_FAILURES", "10"))
    AUTH_LOGIN_IDENTIFIER_MAX_FAILURES = int(
        os.getenv("AUTH_LOGIN_IDENTIFIER_MAX_FAILURES", "5")
    )
    AUTH_LOGIN_BASE_COOLDOWN_SECONDS = int(
        os.getenv("AUTH_LOGIN_BASE_COOLDOWN_SECONDS", "30")
    )
    AUTH_LOGIN_MAX_COOLDOWN_SECONDS = int(
        os.getenv("AUTH_LOGIN_MAX_COOLDOWN_SECONDS", "900")
    )
    AUTH_PASSWORD_RESET_WINDOW_SECONDS = int(
        os.getenv("AUTH_PASSWORD_RESET_WINDOW_SECONDS", "3600")
    )
    AUTH_PASSWORD_RESET_IP_MAX_ATTEMPTS = int(
        os.getenv("AUTH_PASSWORD_RESET_IP_MAX_ATTEMPTS", "5")
    )
    AUTH_PASSWORD_RESET_IDENTIFIER_MAX_ATTEMPTS = int(
        os.getenv("AUTH_PASSWORD_RESET_IDENTIFIER_MAX_ATTEMPTS", "3")
    )
    AUTH_PASSWORD_RESET_BASE_COOLDOWN_SECONDS = int(
        os.getenv("AUTH_PASSWORD_RESET_BASE_COOLDOWN_SECONDS", "300")
    )
    AUTH_PASSWORD_RESET_MAX_COOLDOWN_SECONDS = int(
        os.getenv("AUTH_PASSWORD_RESET_MAX_COOLDOWN_SECONDS", "3600")
    )
    # Shared workplace NATs need a substantially larger allowance than one
    # registration email. Fixed windows bound cooldown without extending it
    # on rejected submissions; all attempts count before password hashing.
    AUTH_REGISTRATION_WINDOW_SECONDS = int(os.getenv("AUTH_REGISTRATION_WINDOW_SECONDS", "3600"))
    AUTH_REGISTRATION_IP_MAX_ATTEMPTS = int(os.getenv("AUTH_REGISTRATION_IP_MAX_ATTEMPTS", "120"))
    AUTH_REGISTRATION_IDENTIFIER_MAX_ATTEMPTS = int(os.getenv("AUTH_REGISTRATION_IDENTIFIER_MAX_ATTEMPTS", "5"))
    SQLALCHEMY_DATABASE_URI = resolve_database_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    # Production startup retries transient connection loss during schema/bootstrap
    # work. Tests default to one attempt unless a focused test opts into retries.
    DATABASE_STARTUP_RETRY_ATTEMPTS = int(
        os.getenv("DATABASE_STARTUP_RETRY_ATTEMPTS", "5")
    )
    DATABASE_STARTUP_RETRY_ATTEMPTS_TESTING = int(
        os.getenv("DATABASE_STARTUP_RETRY_ATTEMPTS_TESTING", "1")
    )
    DATABASE_STARTUP_RETRY_INITIAL_DELAY_SECONDS = float(
        os.getenv("DATABASE_STARTUP_RETRY_INITIAL_DELAY_SECONDS", "1")
    )
    DATABASE_STARTUP_RETRY_MAX_DELAY_SECONDS = float(
        os.getenv("DATABASE_STARTUP_RETRY_MAX_DELAY_SECONDS", "8")
    )
    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = env_flag("SESSION_COOKIE_SECURE", bool(os.getenv("DATABASE_URL")))
    REMEMBER_COOKIE_HTTPONLY = True
    REMEMBER_COOKIE_SAMESITE = "Lax"
    REMEMBER_COOKIE_SECURE = SESSION_COOKIE_SECURE
    AUTO_BOOTSTRAP_DATABASE = env_flag("AUTO_BOOTSTRAP_DATABASE")
    GOOGLE_MOTHERBRAIN_IMPORT_ENABLED = env_flag(
        "GOOGLE_MOTHERBRAIN_IMPORT_ENABLED",
        False,
    )
    GOOGLE_MOTHERBRAIN_IMPORT_TOKEN = os.getenv("GOOGLE_MOTHERBRAIN_IMPORT_TOKEN")
    GOOGLE_MOTHERBRAIN_READER_ENABLED = env_flag(
        "GOOGLE_MOTHERBRAIN_READER_ENABLED",
        False,
    )
    GOOGLE_MOTHERBRAIN_SERVICE_ACCOUNT_JSON = os.getenv(
        "GOOGLE_MOTHERBRAIN_SERVICE_ACCOUNT_JSON"
    )
    GOOGLE_SERVICE_ACCOUNT_JSON = os.getenv("GOOGLE_SERVICE_ACCOUNT_JSON")
    GOOGLE_SHEETS_REQUEST_TIMEOUT_SECONDS = os.getenv("GOOGLE_SHEETS_REQUEST_TIMEOUT_SECONDS", "5")
    GOOGLE_MOTHERBRAIN_SPREADSHEET_ID = os.getenv(
        "GOOGLE_MOTHERBRAIN_SPREADSHEET_ID",
        "10Il5VRW-O3-T9RhrVPvvDphUh03vD-heMbqJwxxmyDg",
    )
    GOOGLE_MOTHERBRAIN_MAX_REQUEST_BYTES = int(
        os.getenv("GOOGLE_MOTHERBRAIN_MAX_REQUEST_BYTES", "524288")
    )


class DevelopmentConfig(Config):
    """Explicit local-development configuration used by the local launch helpers."""

    NEOAPPS_ENV = "development"


def configure_runtime_database_options(config):
    """Validate pooled PostgreSQL connections on demand, never while idle.

    Resolve after app-specific config so SQLite tests do not inherit PostgreSQL
    connect arguments. Preserve deployment-bootstrap's explicit engine options.
    """
    uri = str(config.get("SQLALCHEMY_DATABASE_URI", "")).lower()
    if not uri.startswith(("postgresql:", "postgresql+", "postgres:", "postgres+")):
        return
    options = dict(config.get("SQLALCHEMY_ENGINE_OPTIONS") or {})
    connect_args = dict(options.get("connect_args") or {})
    options.setdefault("pool_pre_ping", True)
    options.setdefault("hide_parameters", True)
    connect_args.setdefault("connect_timeout", 5)
    options["connect_args"] = connect_args
    config["SQLALCHEMY_ENGINE_OPTIONS"] = options


def configure_secret_key(config):
    """Require a non-default signing key unless this is an explicit dev/test app."""
    secret_key = config.get("SECRET_KEY")
    if _allows_development_secret_key(config):
        if not isinstance(secret_key, str) or not secret_key.strip():
            config["SECRET_KEY"] = DEFAULT_DEVELOPMENT_SECRET_KEY
        return

    normalized_secret = secret_key.strip() if isinstance(secret_key, str) else ""
    insecure_values = {
        "change-me",
        DEFAULT_DEVELOPMENT_SECRET_KEY,
        "default",
        "password",
        "secret",
    }
    if (
        len(normalized_secret) < MIN_PRODUCTION_SECRET_KEY_LENGTH
        or normalized_secret.casefold() in insecure_values
        or len(set(normalized_secret)) == 1
    ):
        raise RuntimeError(
            "SECRET_KEY configuration error: set a unique SECRET_KEY of at least "
            f"{MIN_PRODUCTION_SECRET_KEY_LENGTH} characters before starting NeoApps."
        )


def _allows_development_secret_key(config):
    environment = str(config.get("NEOAPPS_ENV") or "").strip().lower()
    if environment in {"development", "dev", "testing", "test"}:
        return True
    if config.get("TESTING"):
        return True
    return bool(config.get("DEBUG")) and environment != "production"
