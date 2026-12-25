"""Django settings for terminator."""
from __future__ import annotations

import os
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent

_raw_data_dir = os.environ.get("DATA_DIR", "").strip()
if _raw_data_dir:
    load_dotenv(Path(_raw_data_dir) / ".env", override=False)
load_dotenv(BASE_DIR / ".env", override=False)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes", "on"}


def _env_list(name: str, default: str = "") -> list[str]:
    raw = os.environ.get(name, default)
    return [item.strip() for item in raw.split(",") if item.strip()]


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return int(raw)


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return float(raw)


def _read_app_version() -> str:
    env_version = os.environ.get("APP_VERSION", "").strip()
    if env_version:
        return env_version
    version_file = BASE_DIR / "VERSION"
    if version_file.is_file():
        file_version = version_file.read_text(encoding="utf-8").strip()
        if file_version:
            return file_version
    return "dev"


APP_VERSION = _read_app_version()

DEBUG = _env_bool("DEBUG", default=False)

SECRET_KEY = os.environ.get("SECRET_KEY", "").strip()
if not SECRET_KEY or SECRET_KEY == "CHANGE_ME":
    if DEBUG:
        SECRET_KEY = "dev-insecure-secret-key-change-me"
    else:
        raise ImproperlyConfigured(
            "SECRET_KEY must be set to a secure random value when DEBUG=false."
        )

COOKIE_ENCRYPTION_KEY = os.environ.get("COOKIE_ENCRYPTION_KEY", "").strip()

DATA_DIR = Path(os.environ.get("DATA_DIR", str(BASE_DIR / "data")))
MEDIA_ROOT = DATA_DIR / "media"
MEDIA_URL = "/media/"

# Ensure persistent directories exist for SQLite (+ WAL files) and future media uploads.
DATA_DIR.mkdir(parents=True, exist_ok=True)
MEDIA_ROOT.mkdir(parents=True, exist_ok=True)

ALLOWED_HOSTS = _env_list("ALLOWED_HOSTS", "localhost,127.0.0.1")
CSRF_TRUSTED_ORIGINS = _env_list("CSRF_TRUSTED_ORIGINS", "http://localhost:8000")

USE_HTTPS_COOKIES = _env_bool("USE_HTTPS_COOKIES", default=False)
SESSION_COOKIE_SECURE = USE_HTTPS_COOKIES
CSRF_COOKIE_SECURE = USE_HTTPS_COOKIES
SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = "Lax"
CSRF_COOKIE_SAMESITE = "Lax"

if _env_bool("TRUST_PROXY_SSL_HEADER", default=False):
    SECURE_PROXY_SSL_HEADER = ("HTTP_X_FORWARDED_PROTO", "https")
    USE_X_FORWARDED_HOST = True

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "syncer.apps.SyncerConfig",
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

ROOT_URLCONF = "terminator_project.urls"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
                "syncer.context_processors.app_version",
            ],
        },
    },
]

WSGI_APPLICATION = "terminator_project.wsgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": DATA_DIR / "db.sqlite3",
        "OPTIONS": {
            "timeout": 20,
        },
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "en-us"
TIME_ZONE = os.environ.get("TIME_ZONE", "Europe/Berlin")
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STORAGES = {
    "default": {
        "BACKEND": "django.core.files.storage.FileSystemStorage",
    },
    "staticfiles": {
        "BACKEND": (
            "django.contrib.staticfiles.storage.StaticFilesStorage"
            if DEBUG
            else "whitenoise.storage.CompressedManifestStaticFilesStorage"
        ),
    },
}

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

LOGIN_URL = "/login/"
LOGIN_REDIRECT_URL = "/"
LOGOUT_REDIRECT_URL = "/login/"

# ---------------------------------------------------------------------------
# Google Calendar & Sync Configuration
# ---------------------------------------------------------------------------
GCAL_ICS_URL = os.environ.get("GCAL_ICS_URL", "").strip()
GCAL_TIMEOUT_SECONDS = _env_int("GCAL_TIMEOUT_SECONDS", 20)
GCAL_POLL_INTERVAL_MINUTES = _env_int("GCAL_POLL_INTERVAL_MINUTES", 15)

SYNC_PAST_DAYS = _env_int("SYNC_PAST_DAYS", 0)
SYNC_FUTURE_DAYS = _env_int("SYNC_FUTURE_DAYS", 365)
SYNC_REQUEST_DELAY_SECONDS = _env_float("SYNC_REQUEST_DELAY_SECONDS", 0.5)
HTTP_TIMEOUT_SECONDS = _env_int("HTTP_TIMEOUT_SECONDS", 30)

# ---------------------------------------------------------------------------
# Target 1: Django CMS (www.feuerwehr-karlshuld.de)
# ---------------------------------------------------------------------------
TARGET_DJANGO_CMS_ENABLED = _env_bool("TARGET_DJANGO_CMS_ENABLED", default=True)
TARGET_DJANGO_CMS_BASE_URL = os.environ.get(
    "TARGET_DJANGO_CMS_BASE_URL", "https://www.feuerwehr-karlshuld.de"
).rstrip("/")

# ---------------------------------------------------------------------------
# Target 2: JSON HTTP API (www.heimat-info.de)
# ---------------------------------------------------------------------------
TARGET_JSON_API_ENABLED = _env_bool("TARGET_JSON_API_ENABLED", default=True)
TARGET_JSON_API_BASE_URL = os.environ.get(
    "TARGET_JSON_API_BASE_URL", "https://heimatinfo-api-platform.azurewebsites.net"
).rstrip("/")
TARGET_JSON_API_REFRESH_PATH = os.environ.get(
    "TARGET_JSON_API_REFRESH_PATH",
    "/appuserauthentication/refresh-tokens/{refresh_token}/refresh",
).strip()
TARGET_JSON_API_ORIGIN = os.environ.get(
    "TARGET_JSON_API_ORIGIN", "https://www.heimat-info.de"
).rstrip("/")
TARGET_JSON_API_CALLER_VERSION = os.environ.get(
    "TARGET_JSON_API_CALLER_VERSION", "2.19.0"
).strip()
TARGET_JSON_API_ORGANIZATION_ID = os.environ.get(
    "TARGET_JSON_API_ORGANIZATION_ID", ""
).strip()
TARGET_JSON_API_JUGEND_ORGANIZATION_ID = os.environ.get(
    "TARGET_JSON_API_JUGEND_ORGANIZATION_ID", ""
).strip()
TARGET_JSON_API_DISABLE_PUSH = _env_bool("TARGET_JSON_API_DISABLE_PUSH", default=True)
TARGET_JSON_API_SEND_TO_NEWSPAPER = _env_bool(
    "TARGET_JSON_API_SEND_TO_NEWSPAPER", default=False
)

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------
LOG_LEVEL = os.environ.get("LOG_LEVEL", "INFO").upper()
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {
            "format": "%(asctime)s %(levelname)s %(name)s: %(message)s",
        },
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "formatter": "standard",
        },
    },
    "root": {
        "handlers": ["console"],
        "level": LOG_LEVEL,
    },
    "loggers": {
        # Prevent httpx from logging full URLs/headers at INFO level
        "httpx": {"level": "WARNING"},
        "httpcore": {"level": "WARNING"},
    },
}
