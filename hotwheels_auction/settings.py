"""
Django settings for the Hot Wheels auction platform (MVP).

No Razorpay/payments settings here yet -- deliberately deferred to Phase 2,
see DJANGO_APPS_AND_MODELS_PLAN.md at the repo root.
"""
import os
import secrets
from pathlib import Path

import dj_database_url
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

# Load a local .env if present. Real environment variables still take
# precedence (load_dotenv does not override existing os.environ), matching
# the Rasova/Silvora convention.
load_dotenv(BASE_DIR / ".env")

# =====================================================
# SECURITY / ENV CONFIG
# =====================================================

_secret = os.environ.get("DJANGO_SECRET_KEY")
DEBUG = os.environ.get("DJANGO_DEBUG", "True") == "True"
if not _secret and not DEBUG:
    raise ValueError("DJANGO_SECRET_KEY environment variable is not set in production.")
# No hardcoded fallback string committed to the repo -- a fixed value would
# let anyone who's read the source forge session/CSRF tokens if DEBUG is
# ever accidentally left True in a real deployment. For local dev without
# the env var set, generate a fresh random key per process instead.
SECRET_KEY = _secret or secrets.token_urlsafe(64)

ALLOWED_HOSTS = [h.strip() for h in os.environ.get("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if h.strip()]

_SECURE = os.environ.get("DJANGO_SECURE", "False") == "True"
if _SECURE:
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    SECURE_SSL_REDIRECT = True
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_CONTENT_TYPE_NOSNIFF = True

# =====================================================
# CLOUDFLARE TURNSTILE (anti-bot, MVP requirement)
# =====================================================
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "")
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY", "")

# =====================================================
# APPS
# =====================================================

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",

    "rest_framework",

    "core",
    "accounts",
    "listings",
    "bidding",
    "moderation",
    # "payments" is Phase 2 -- not installed yet, deliberately, see the plan doc.
]

AUTH_USER_MODEL = "accounts.User"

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

ROOT_URLCONF = "hotwheels_auction.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [BASE_DIR / "templates"],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.debug",
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

WSGI_APPLICATION = "hotwheels_auction.wsgi.application"

# =====================================================
# DATABASE
# =====================================================

DATABASES = {
    "default": dj_database_url.config(
        default=f"sqlite:///{BASE_DIR / 'db.sqlite3'}",
        conn_max_age=600,
        ssl_require=os.environ.get("DATABASE_URL") is not None,
    )
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator", "OPTIONS": {"min_length": 8}},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

# =====================================================
# I18N / TZ -- India-focused product
# =====================================================

LANGUAGE_CODE = "en-us"
TIME_ZONE = "Asia/Kolkata"
USE_I18N = True
USE_TZ = True

# =====================================================
# STATIC & MEDIA
# =====================================================

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_STORAGE = "whitenoise.storage.CompressedManifestStaticFilesStorage"

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"  # ListingPhoto uploads. Move to R2/S3 before real launch, local disk is fine for MVP dev.

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# =====================================================
# DRF -- rate limiting on the bid endpoint specifically
# =====================================================
# The bid endpoint stacks TWO independent throttle scopes at once (DRF
# enforces every throttle class listed, request fails if ANY is exceeded):
# per-user AND per-IP. Everywhere else (OTP request, listing submission)
# uses django_ratelimit decorators instead -- a deliberate split, not an
# inconsistency, see bidding/throttles.py and DJANGO_APPS_AND_MODELS_PLAN.md.

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.SessionAuthentication",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "bid_user": "20/min",
        "bid_ip": "30/min",
    },
}

# =====================================================
# OTP
# =====================================================
OTP_LENGTH = 6
OTP_VALIDITY_MINUTES = 10
OTP_MAX_ATTEMPTS = 5

# =====================================================
# LOGGING -- surface errors to stderr even with DEBUG=False
# =====================================================

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"simple": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "simple"}},
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
        "hotwheels_auction": {"handlers": ["console"], "level": "INFO", "propagate": False},
    },
}
