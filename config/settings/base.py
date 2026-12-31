from __future__ import annotations

import os
from pathlib import Path
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[2]
load_dotenv(BASE_DIR / ".env")


def env_bool(name: str, default: bool = False) -> bool:
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def env_int(name: str, default: int) -> int:
    try:
        return int(os.getenv(name, str(default)))
    except (TypeError, ValueError):
        return default


def env_list(name: str, default: str) -> list[str]:
    return [part.strip() for part in os.getenv(name, default).split(",") if part.strip()]

SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "development-only-change-me")
DEBUG = env_bool("DJANGO_DEBUG", False)
ALLOWED_HOSTS = env_list("DJANGO_ALLOWED_HOSTS", "127.0.0.1,localhost")
CSRF_TRUSTED_ORIGINS = env_list("DJANGO_CSRF_TRUSTED_ORIGINS", "")

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "apps.ingestion.apps.IngestionConfig",
    "apps.processing.apps.ProcessingConfig",
    "apps.documents.apps.DocumentsConfig",
    "apps.recognition.apps.RecognitionConfig",
    "apps.review.apps.ReviewConfig",
    "apps.audit.apps.AuditConfig",
    "apps.quality.apps.QualityConfig",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.locale.LocaleMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
]

ROOT_URLCONF = "config.urls"
TEMPLATES = [{
    "BACKEND": "django.template.backends.django.DjangoTemplates",
    "DIRS": [BASE_DIR / "templates"],
    "APP_DIRS": True,
    "OPTIONS": {"context_processors": [
        "django.template.context_processors.debug",
        "django.template.context_processors.request",
        "django.contrib.auth.context_processors.auth",
        "django.contrib.messages.context_processors.messages",
    ]},
}]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DB_ENGINE = os.getenv("DB_ENGINE", "sqlite").strip().lower()
if DB_ENGINE in {"postgres", "postgresql", "django.db.backends.postgresql"}:
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.getenv("DB_NAME", "smartarchive"),
        "USER": os.getenv("DB_USER", "smartarchive"),
        "PASSWORD": os.getenv("DB_PASSWORD", ""),
        "HOST": os.getenv("DB_HOST", "127.0.0.1"),
        "PORT": os.getenv("DB_PORT", "15432"),
        "CONN_MAX_AGE": 60,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {"connect_timeout": 10},
    }}
else:
    DATABASES = {"default": {
        "ENGINE": "django.db.backends.sqlite3",
        "NAME": BASE_DIR / "db.sqlite3",
        "OPTIONS": {"timeout": 30},
    }}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "ar"
TIME_ZONE = "Asia/Riyadh"
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
STORAGES = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
}
PRIVATE_MEDIA_ROOT = Path(os.getenv("PRIVATE_MEDIA_ROOT", str(BASE_DIR / "private_media")))
if not PRIVATE_MEDIA_ROOT.is_absolute():
    PRIVATE_MEDIA_ROOT = BASE_DIR / PRIVATE_MEDIA_ROOT
MEDIA_ROOT = PRIVATE_MEDIA_ROOT
MEDIA_URL = "/private-media/"  # No public URL route is registered for this path.

DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "login"
LOGIN_REDIRECT_URL = "dashboard"
LOGOUT_REDIRECT_URL = "login"

FILE_UPLOAD_MAX_MEMORY_SIZE = 10 * 1024 * 1024
DATA_UPLOAD_MAX_MEMORY_SIZE = 20 * 1024 * 1024
MAX_UPLOAD_SIZE_MB = env_int("MAX_UPLOAD_SIZE_MB", 512)
MAX_BATCH_FILES = env_int("MAX_BATCH_FILES", 25)
MAX_BATCH_SIZE_MB = env_int("MAX_BATCH_SIZE_MB", 2048)

SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
X_FRAME_OPTIONS = "SAMEORIGIN"
SECURE_CONTENT_TYPE_NOSNIFF = True
SECURE_REFERRER_POLICY = "same-origin"

REDIS_URL = os.getenv("REDIS_URL", "redis://127.0.0.1:6379/0")
CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = REDIS_URL
CELERY_TASK_ALWAYS_EAGER = env_bool("CELERY_TASK_ALWAYS_EAGER", False)
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = 60 * 60
CELERY_TASK_SOFT_TIME_LIMIT = 55 * 60

SEPARATOR_BARCODE = os.getenv("SEPARATOR_BARCODE", "").strip()
SEPARATOR_PAGE_POLICY = os.getenv("SEPARATOR_PAGE_POLICY", "exclude").strip().lower()
BARCODE_SCAN_DPI = env_int("BARCODE_SCAN_DPI", 120)
BARCODE_RETRY_DPI = env_int("BARCODE_RETRY_DPI", 190)
BARCODE_FINAL_DPI = env_int("BARCODE_FINAL_DPI", 260)
BARCODE_RESCUE_DPI = env_int("BARCODE_RESCUE_DPI", 220)
BARCODE_CACHE_ENABLED = env_bool("BARCODE_CACHE_ENABLED", True)
BARCODE_CACHE_VERSION = 6
# Barcode pages are independent; keep the Windows default conservative.
BARCODE_SCAN_WORKERS = max(1, min(4, env_int("BARCODE_SCAN_WORKERS", 2), os.cpu_count() or 2))
BARCODE_SCAN_PARALLEL_MIN_PAGES = max(1, env_int("BARCODE_SCAN_PARALLEL_MIN_PAGES", 24))
PDF_SPLIT_FAST_SAVE = env_bool("PDF_SPLIT_FAST_SAVE", True)
OCR_LANGUAGES = os.getenv("OCR_LANGUAGES", "ara+eng")
OCR_DPI_STEPS = [int(v) for v in env_list("OCR_DPI_STEPS", "120,170,260")]
OCR_PSM_MODES = [int(v) for v in env_list("OCR_PSM_MODES", "6,3")]
OCR_TIMEOUT_SECONDS = env_int("OCR_TIMEOUT_SECONDS", 35)
OCR_MAX_PIXELS = env_int("OCR_MAX_PIXELS", 9_000_000)
OCR_AUTO_APPROVAL_MIN_RUNS = env_int("OCR_AUTO_APPROVAL_MIN_RUNS", 2)
OCR_LABEL_FOCUS_ENABLED = env_bool("OCR_LABEL_FOCUS_ENABLED", True)
# Read only the invoice serial when the sequence of the upload confirms it.
# Every other document still gets the full recognition.
FAST_SERIAL_ENABLED = env_bool("FAST_SERIAL_ENABLED", True)
OCR_CACHE_ENABLED = env_bool("OCR_CACHE_ENABLED", True)
OCR_CACHE_VERSION = 5
OCR_CACHE_TTL_DAYS = max(1, env_int("OCR_CACHE_TTL_DAYS", 90))
# Parallelize OCR across documents inside one upload; each worker opens its own PDF handle.
OCR_DOCUMENT_WORKERS = max(1, min(6, env_int("OCR_DOCUMENT_WORKERS", 2), os.cpu_count() or 2))
OCR_EXECUTION_MODE = os.getenv("OCR_EXECUTION_MODE", "process").strip().lower()
OCR_MIN_WORD_CONFIDENCE = env_int("OCR_MIN_WORD_CONFIDENCE", 80)
OCR_MIN_SUPPORT_CONFIDENCE = env_int("OCR_MIN_SUPPORT_CONFIDENCE", 50)
QUALITY_VERIFY_PDF_PAGE_COUNT = env_bool("QUALITY_VERIFY_PDF_PAGE_COUNT", True)
PDF_MAX_PIXELS = env_int("PDF_MAX_PIXELS", 9_000_000)
PROCESSING_PROGRESS_EVERY = env_int("PROCESSING_PROGRESS_EVERY", 20)
TESSERACT_CMD = os.getenv("TESSERACT_CMD", "").strip()
if os.name == "nt" and not TESSERACT_CMD:
    installed = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tesseract-OCR" / "tesseract.exe"
    if installed.is_file():
        TESSERACT_CMD = str(installed)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"standard": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "standard"},
        "file": {
            "class": "logging.handlers.RotatingFileHandler",
            "filename": str(BASE_DIR / "logs" / "smartarchive.log"),
            "maxBytes": 10 * 1024 * 1024,
            "backupCount": 5,
            "formatter": "standard",
        },
    },
    "root": {"handlers": ["console", "file"], "level": os.getenv("LOG_LEVEL", "INFO")},
}

(BASE_DIR / "logs").mkdir(parents=True, exist_ok=True)
PRIVATE_MEDIA_ROOT.mkdir(parents=True, exist_ok=True)
