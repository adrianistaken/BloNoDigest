"""
Django settings for the Bloomington-Normal Local Events Digest MVP.

Everything deploy-specific comes from environment variables (see .env.example).
Local development works out of the box: SQLite, console email backend, DEBUG on.
"""

import os
from pathlib import Path

import dj_database_url
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Local secrets/config from a gitignored .env file; real env vars still win.
load_dotenv(BASE_DIR / ".env")

SECRET_KEY = os.environ.get(
    "SECRET_KEY", "dev-only-insecure-key-change-me-in-production"
)

DEBUG = os.environ.get("DEBUG", "true").lower() in ("1", "true", "yes")

ALLOWED_HOSTS = [
    h.strip() for h in os.environ.get("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()
]

CSRF_TRUSTED_ORIGINS = [
    o.strip() for o in os.environ.get("CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()
]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "curator",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "curator.context_processors.dashboard_chrome",
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"

DATABASES = {
    "default": dj_database_url.config(
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}",
        conn_max_age=600,
    )
}

# Keep local development frictionless while retaining normal password safety in
# production. With DEBUG=true, short/common passwords are accepted for the local
# admin account; deployed environments still use Django's full validator set.
AUTH_PASSWORD_VALIDATORS = [] if DEBUG else [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = "America/Chicago"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "/django-admin/login/"

if not DEBUG:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    # Platform healthchecks hit the container over plain HTTP with their own
    # host header; don't redirect or reject them.
    SECURE_REDIRECT_EXEMPT = [r"^health/$"]
    ALLOWED_HOSTS.append("healthcheck.railway.app")
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 60 * 60 * 24 * 30
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True

# --- Email ---------------------------------------------------------------
# A Resend key ("re_...") uses their HTTPS API — faster than SMTP and immune
# to cloud hosts throttling outbound mail ports. EMAIL_HOST enables generic
# SMTP for other providers. Dev default prints emails to the console.
EMAIL_PROVIDER_API_KEY = os.environ.get("EMAIL_PROVIDER_API_KEY", "")
if EMAIL_PROVIDER_API_KEY.startswith("re_"):
    EMAIL_BACKEND = "curator.email_backend.ResendAPIBackend"
elif os.environ.get("EMAIL_HOST"):
    EMAIL_BACKEND = "django.core.mail.backends.smtp.EmailBackend"
    EMAIL_HOST = os.environ["EMAIL_HOST"]
    EMAIL_PORT = int(os.environ.get("EMAIL_PORT", "587"))
    EMAIL_HOST_USER = os.environ.get("EMAIL_HOST_USER", "")
    EMAIL_HOST_PASSWORD = EMAIL_PROVIDER_API_KEY
    EMAIL_USE_TLS = os.environ.get("EMAIL_USE_TLS", "true").lower() in ("1", "true", "yes")
    EMAIL_TIMEOUT = 15  # a hung mail server must never hold a request hostage
else:
    EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"

# Confirmation emails send in a background thread so signup responds instantly
# (tests override this to keep sends synchronous and assertable).
EMAIL_SEND_ASYNC = True

EMAIL_FROM_ADDRESS = os.environ.get(
    "EMAIL_FROM_ADDRESS", "BloNo Digest <digest@example.com>"
)
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "admin@example.com")
# CAN-SPAM: physical postal address shown in the digest footer
EMAIL_POSTAL_ADDRESS = os.environ.get("EMAIL_POSTAL_ADDRESS", "")

# --- Curator app ----------------------------------------------------------
DEFAULT_REGION_SLUG = os.environ.get("DEFAULT_REGION_SLUG", "bloomington-normal")
TICKETMASTER_API_KEY = os.environ.get("TICKETMASTER_API_KEY", "")
SITE_BASE_URL = os.environ.get("SITE_BASE_URL", "http://localhost:8000")
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "").strip()
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY", "").strip()

# AI-assisted event editing. The key stays on the server; the browser only calls
# the staff-protected dashboard endpoint. Override the instructions with the
# exact custom-GPT prompt without requiring a deploy-time code change.
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_EVENT_SHORTEN_MODEL = os.environ.get("OPENAI_EVENT_SHORTEN_MODEL", "").strip()
# Existing deployments may have pinned a GPT-5 mini model from the previous defaults.
if OPENAI_EVENT_SHORTEN_MODEL in ("", "gpt-5-mini", "gpt-5-mini-2025-08-07"):
    OPENAI_EVENT_SHORTEN_MODEL = "gpt-6.1-terra"
_openai_prompt_setting = os.environ.get(
    "OPENAI_EVENT_SHORTEN_INSTRUCTIONS_FILE",
    "config/prompts/event_description_shortener.md",
)
OPENAI_EVENT_SHORTEN_INSTRUCTIONS_FILE = Path(_openai_prompt_setting)
if not OPENAI_EVENT_SHORTEN_INSTRUCTIONS_FILE.is_absolute():
    OPENAI_EVENT_SHORTEN_INSTRUCTIONS_FILE = BASE_DIR / OPENAI_EVENT_SHORTEN_INSTRUCTIONS_FILE

OPENAI_EVENT_SHORTEN_INSTRUCTIONS = os.environ.get(
    "OPENAI_EVENT_SHORTEN_INSTRUCTIONS", ""
).strip()
if not OPENAI_EVENT_SHORTEN_INSTRUCTIONS:
    try:
        OPENAI_EVENT_SHORTEN_INSTRUCTIONS = (
            OPENAI_EVENT_SHORTEN_INSTRUCTIONS_FILE.read_text(encoding="utf-8").strip()
        )
    except OSError:
        OPENAI_EVENT_SHORTEN_INSTRUCTIONS = (
            "Write a warm, inviting, natural BloNo Digest event description. "
            "Aim for 40–70 words and 2–4 sentences for most events, adapting to the source. "
            "Open with what makes the event appealing and help readers imagine attending. "
            "Keep distinctive details and practical requirements, using only facts from "
            "the source. For films, keep the incident that starts the story and the "
            "character's goal or problem."
        )
OPENAI_TIMEOUT_SECONDS = int(os.environ.get("OPENAI_TIMEOUT_SECONDS", "30"))

# Outbound fetches from connectors (spec §27: timeouts, limited redirects).
INGEST_USER_AGENT = os.environ.get(
    "INGEST_USER_AGENT",
    "BN-Events-Digest/0.1 (local events digest; contact: " + ADMIN_EMAIL + ")",
)
INGEST_TIMEOUT_SECONDS = 20
INGEST_MAX_REDIRECTS = 5

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "simple": {"format": "{levelname} {asctime} {name} {message}", "style": "{"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "simple"},
    },
    "loggers": {
        "curator": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
    "root": {"handlers": ["console"], "level": "WARNING"},
}
