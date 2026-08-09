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

# Needed the moment this sits behind a real domain + reverse proxy (Render, etc.) --
# without it, real POST requests (login, bidding, listing submission) get rejected
# with a CSRF failure that never shows up locally, since dev never goes through a
# proxy. Empty by default so local dev (which never needs it) isn't affected.
CSRF_TRUSTED_ORIGINS = [o.strip() for o in os.environ.get("DJANGO_CSRF_TRUSTED_ORIGINS", "").split(",") if o.strip()]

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
# PAYMENT MODE -- the switch between "seller shares a UPI ID, buyer pays them
# directly, off-platform" (direct_upi, the default -- ships without needing
# Razorpay Route at all) and the full escrow flow built in Phase 2 (escrow --
# see the payments app), gated on Route actually being approved on the Razorpay
# account. Flipping this is a one-line env var change, not a redeploy of
# different code -- see listings.services.listing_service.close_listing_if_due,
# the one place this branches.
# =====================================================
PAYMENT_MODE = os.environ.get("PAYMENT_MODE", "direct_upi")

# =====================================================
# CLOUDFLARE TURNSTILE (anti-bot, MVP requirement)
# =====================================================
TURNSTILE_SITE_KEY = os.environ.get("TURNSTILE_SITE_KEY", "")
TURNSTILE_SECRET_KEY = os.environ.get("TURNSTILE_SECRET_KEY", "")

# =====================================================
# WHATSAPP (OTP delivery via Meta's WhatsApp Cloud API directly -- not a
# BSP reseller. Blank until the Meta Business/WhatsApp Business Platform
# registration mentioned when this was wired is actually done -- see
# core.services.whatsapp_client's own docstring. Read from env, never
# hardcoded, same reasoning as every other third-party credential here.
# =====================================================
WHATSAPP_ACCESS_TOKEN = os.environ.get("WHATSAPP_ACCESS_TOKEN", "")
WHATSAPP_PHONE_NUMBER_ID = os.environ.get("WHATSAPP_PHONE_NUMBER_ID", "")
WHATSAPP_OTP_TEMPLATE_NAME = os.environ.get("WHATSAPP_OTP_TEMPLATE_NAME", "otp_login")
# UTILITY-category templates (transactional, tied to a specific auction --
# not AUTHENTICATION like the OTP one above, and not MARKETING either).
WHATSAPP_WIN_TEMPLATE_NAME = os.environ.get("WHATSAPP_WIN_TEMPLATE_NAME", "auction_won")
WHATSAPP_SALE_TEMPLATE_NAME = os.environ.get("WHATSAPP_SALE_TEMPLATE_NAME", "auction_sold")

# =====================================================
# OTP DELIVERY CHANNEL -- "whatsapp" (default, real channel) or "email"
# (temporary stand-in via Resend, for testers, while the Meta WhatsApp
# Business Platform registration above is still pending). Only the OTP
# send path is affected -- win/sale notifications stay on WhatsApp
# regardless, this switch has no opinion on those. Flip back to "whatsapp"
# by just unsetting/removing this env var once real WhatsApp sending works;
# no code change either direction. See core.services.resend_client.
# =====================================================
OTP_DELIVERY_CHANNEL = os.environ.get("OTP_DELIVERY_CHANNEL", "whatsapp")
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
RESEND_FROM_EMAIL = os.environ.get("RESEND_FROM_EMAIL", "")

# =====================================================
# RAZORPAY (Phase 2 -- payments/escrow, not wired into any app yet, just
# the account identity being made available). Read from env, never
# hardcoded -- this is what makes "MVP/closed testing runs through
# Rajath's own already-KYC'ed account, cut over to the client's account
# before public launch" a config change, not a code change. Same for the
# eventual switch from Test Mode keys (rzp_test_...) to Live Mode ones.
# =====================================================
RAZORPAY_KEY_ID = os.environ.get("RAZORPAY_KEY_ID", "")
RAZORPAY_KEY_SECRET = os.environ.get("RAZORPAY_KEY_SECRET", "")
RAZORPAY_WEBHOOK_SECRET = os.environ.get("RAZORPAY_WEBHOOK_SECRET", "")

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
    "auditlog",
    "payments",
]

AUTH_USER_MODEL = "accounts.User"

# There's no username/password login view in this project -- phone+OTP is
# the only way in (see accounts/views.py). Without this, @login_required's
# default redirect target (/accounts/login/) points at a page that doesn't
# exist here.
LOGIN_URL = "accounts:request_otp"

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "core.middleware.ProfileCompletionMiddleware",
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
                "core.context_processors.turnstile",
                "core.context_processors.pending_review_count",
                "core.context_processors.open_reports_count",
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
        # Tied to DJANGO_SECURE (a real production-like deployment), NOT to
        # "is DATABASE_URL set at all" -- a local Postgres install (for
        # development) has no SSL configured and DATABASE_URL still needs
        # to be set to use it, forcing SSL there just breaks the connection.
        # A real remote Postgres (Render, etc.) should carry its own
        # ?sslmode=require in the URL itself if the provider needs it.
        ssl_require=_SECURE,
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
# CACHE -- LocMemCache is per-process. Fine for one dev server, but NOT
# shared across multiple gunicorn workers in production, which affects
# more than just the thing this was originally added for:
#
# - listings.services.presence_service's "N people viewing this" counter
#   undercounts across workers (the original reason this comment exists).
# - django_ratelimit (OTP request/verify, listing submission) and both DRF
#   throttle classes on the bid endpoint (bidding/throttles.py -- bid_user
#   AND bid_ip) use this SAME cache by default. Per-process caching means
#   a "20/min per user" limit quietly becomes ~20*N-workers/min once this
#   runs with more than one worker -- every rate limit in this project is
#   this cache's problem, not just the viewer count.
#
# Swap this for a real shared cache (Redis) before ANY of those need to be
# trustworthy at production scale -- explicit here so a rate-limit or
# viewer-count bug in prod has an obvious first place to look, instead of
# someone staring at throttle/ratelimit code that looks correct in
# isolation and wondering why it isn't holding.
# =====================================================

CACHES = {
    "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
}

# =====================================================
# STATIC & MEDIA
# =====================================================

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]  # theme.css lives here -- the one swappable styling layer

# CompressedManifestStaticFilesStorage requires a pre-built manifest (from
# `manage.py collectstatic`, run as part of the production build, same as
# Rasova/Silvora's render.yaml) -- every {% static %} tag fails with
# "Missing staticfiles manifest entry" if that manifest doesn't exist yet,
# which is always true in local dev and in the test runner. Use the plain
# (non-manifest) storage in DEBUG so runserver and `manage.py test` both
# work without needing collectstatic first; switch to the compressed,
# cache-busting manifest version only in production.
STORAGES = {
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.StaticFilesStorage" if DEBUG
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        ),
    },
}

MEDIA_URL = "/media/"
MEDIA_ROOT = BASE_DIR / "media"  # only actually used when the R2 fallback below is inactive (local dev).

# Cloudflare R2 (S3-API-compatible) for ListingPhoto/Dispute-evidence uploads,
# whenever R2 credentials are configured -- same pattern already proven in
# the Rasova reference project (zero egress, served through R2 directly).
# Falls back to plain local disk otherwise, so local dev is untouched. This
# isn't optional polish: most hosts (including the one this project deploys
# to, see render.yaml) wipe local disk on every redeploy, and real testers
# will be uploading real listing photos.
_r2_configured = all(os.environ.get(k) for k in ("R2_ACCOUNT_ID", "R2_ACCESS_KEY_ID", "R2_SECRET_ACCESS_KEY", "R2_BUCKET_NAME"))
if _r2_configured:
    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": os.environ["R2_BUCKET_NAME"],
            "access_key": os.environ["R2_ACCESS_KEY_ID"],
            "secret_key": os.environ["R2_SECRET_ACCESS_KEY"],
            "endpoint_url": f"https://{os.environ['R2_ACCOUNT_ID']}.r2.cloudflarestorage.com",
            # A custom domain fronting the bucket (e.g. media.example.com) --
            # optional, falls back to R2's own endpoint URL if unset.
            "custom_domain": os.environ.get("R2_PUBLIC_DOMAIN") or None,
            "querystring_auth": False,
            "default_acl": None,
            "region_name": "auto",
        },
    }
else:
    STORAGES["default"] = {"BACKEND": "django.core.files.storage.FileSystemStorage"}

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
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "simple"},
        # Persists every hotwheels_auction.* log record to the database
        # (auditlog.models.LogEntry) alongside printing it to console --
        # console output disappears on restart, this survives and is
        # browsable in admin. Deliberately NOT attached to "django.request"
        # or root -- only this project's own app-level loggers, so this
        # never risks looping on Django's own internal logging.
        "database": {"class": "auditlog.logging_handler.DatabaseLogHandler"},
    },
    "root": {"handlers": ["console"], "level": "WARNING"},
    "loggers": {
        "django.request": {"handlers": ["console"], "level": "ERROR", "propagate": False},
        "hotwheels_auction": {"handlers": ["console", "database"], "level": "INFO", "propagate": False},
    },
}
