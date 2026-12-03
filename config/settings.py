import os
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
DATA_DIR.mkdir(exist_ok=True)
DEBUG = os.getenv("DJANGO_DEBUG", "1") == "1"
CATALOG_PUBLIC_CACHE_SECONDS = min(
    60, max(0, int(os.getenv("CATALOG_PUBLIC_CACHE_SECONDS", "0" if DEBUG else "30")))
)
CATALOG_PREWARM_HOME = os.getenv("CATALOG_PREWARM_HOME", "0" if DEBUG else "1") == "1"
CATALOG_DEMO_ENABLED = DEBUG and os.getenv("CATALOG_DEMO_ENABLED", "0") == "1"
CATALOG_CLOTHING_ENABLED = DEBUG
CATALOG_NETWORK_ENABLED = os.getenv("CATALOG_NETWORK_ENABLED", "0") == "1"
CATALOG_CAMERA_ENABLED = os.getenv("CATALOG_CAMERA_ENABLED", "0") == "1"
CATALOG_WATCH_MIN_PRICE_TOMAN = max(0, int(os.getenv("CATALOG_WATCH_MIN_PRICE_TOMAN", "10000000")))
CATALOG_PHONE_MIN_PRICE_TOMAN = max(0, int(os.getenv("CATALOG_PHONE_MIN_PRICE_TOMAN", "10000000")))
CATALOG_AUDIO_MIN_PRICE_TOMAN = max(0, int(os.getenv("CATALOG_AUDIO_MIN_PRICE_TOMAN", "1000000")))
CATALOG_CONSOLE_MIN_PRICE_TOMAN = max(
    0, int(os.getenv("CATALOG_CONSOLE_MIN_PRICE_TOMAN", "20000000"))
)
CATALOG_HIDE_UNPRICED = os.getenv("CATALOG_HIDE_UNPRICED", "0" if DEBUG else "1") == "1"
CATALOG_ADMISSION_ENABLED = os.getenv("CATALOG_ADMISSION_ENABLED", "1") == "1"
CATALOG_PRUNE_HIDDEN_ENABLED = os.getenv("CATALOG_PRUNE_HIDDEN_ENABLED", "0") == "1"
CATALOG_NON_APPLE_REGISTRY_DEFAULT = (
    os.getenv("CATALOG_NON_APPLE_REGISTRY_DEFAULT", "0" if DEBUG else "1") == "1"
)
CRAWL_TRAFFIC_DAILY_MIB = int(os.getenv("CRAWL_TRAFFIC_DAILY_MIB", "-1" if DEBUG else "0"))
CRAWL_TRAFFIC_MONTHLY_MIB = int(os.getenv("CRAWL_TRAFFIC_MONTHLY_MIB", "-1" if DEBUG else "5120"))
CRAWL_EXISTING_ONLY = os.getenv("CRAWL_EXISTING_ONLY", "0") == "1"
CRAWL_NIGHT_ONLY = os.getenv("CRAWL_NIGHT_ONLY", "1") == "1"
CRAWL_EXISTING_BATCH_SIZE = min(500, max(1, int(os.getenv("CRAWL_EXISTING_BATCH_SIZE", "50"))))
CRAWL_IMAGE_REFRESH_DAYS = int(os.getenv("CRAWL_IMAGE_REFRESH_DAYS", "1" if DEBUG else "0"))
CRAWL_IMAGE_DOWNLOAD_ENABLED = (
    os.getenv("CRAWL_IMAGE_DOWNLOAD_ENABLED", "1" if DEBUG else "0") == "1"
)
if not DEBUG and min(CRAWL_TRAFFIC_DAILY_MIB, CRAWL_TRAFFIC_MONTHLY_MIB) < 0:
    raise RuntimeError("Production crawling requires finite traffic limits")
if CRAWL_IMAGE_REFRESH_DAYS < 0:
    raise RuntimeError("CRAWL_IMAGE_REFRESH_DAYS cannot be negative")
SECRET_KEY = os.getenv("DJANGO_SECRET_KEY", "development-only-change-before-deployment")
if not DEBUG and SECRET_KEY == "development-only-change-before-deployment":
    raise RuntimeError("DJANGO_SECRET_KEY must be set for production")
ALLOWED_HOSTS = os.getenv("DJANGO_ALLOWED_HOSTS", "localhost,127.0.0.1,testserver").split(",")
INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "catalog",
    "ingestion",
    "matching",
    "web",
]
MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "django.middleware.gzip.GZipMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "web.middleware.catalog_visibility_middleware",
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
                "web.context_processors.navigation",
            ]
        },
    }
]
WSGI_APPLICATION = "config.wsgi.application"
if os.getenv("POSTGRES_HOST"):
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.postgresql",
            "NAME": os.getenv("POSTGRES_DB", "digital_market"),
            "USER": os.getenv("POSTGRES_USER", "digital_market"),
            "PASSWORD": os.environ["POSTGRES_PASSWORD"],
            "HOST": os.environ["POSTGRES_HOST"],
            "PORT": os.getenv("POSTGRES_PORT", "5432"),
            "CONN_MAX_AGE": 60,
            "CONN_HEALTH_CHECKS": True,
        }
    }
else:
    DATABASES = {
        "default": {
            "ENGINE": "django.db.backends.sqlite3",
            "NAME": DATA_DIR / "db.sqlite3",
            # Acquire the write reservation when entering atomic(), rather than
            # deadlocking two deferred read-then-write crawl/review transactions.
            "OPTIONS": {"timeout": 30, "transaction_mode": "IMMEDIATE"},
        }
    }
LANGUAGE_CODE = "fa"
TIME_ZONE = "Asia/Tehran"
USE_I18N = True
USE_TZ = True
STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
STATICFILES_DIRS = [BASE_DIR / "static"]
if not DEBUG:
    STORAGES = {
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "whitenoise.storage.CompressedManifestStaticFilesStorage"},
    }
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"
LOGIN_URL = "/accounts/login/"
LOGIN_REDIRECT_URL = "/accounts/"
LOGOUT_REDIRECT_URL = "/"
AUTHENTICATION_BACKENDS = [
    "django.contrib.auth.backends.ModelBackend",
    "web.auth_backends.SmsSessionBackend",
]
SMS_LOGIN_ENABLED = os.getenv("SMS_LOGIN_ENABLED", "0") == "1"
SMS_LOGIN_DAILY_LIMIT = int(os.getenv("SMS_LOGIN_DAILY_LIMIT", "200"))
KAVENEGAR_API_KEY = os.getenv("KAVENEGAR_API_KEY", "").strip()
KAVENEGAR_OTP_TEMPLATE = os.getenv("KAVENEGAR_OTP_TEMPLATE", "").strip()
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]
SESSION_COOKIE_HTTPONLY = True
CSRF_COOKIE_HTTPONLY = True
if not DEBUG:
    SESSION_COOKIE_SECURE = True
    CSRF_COOKIE_SECURE = True
    SECURE_SSL_REDIRECT = os.getenv("DJANGO_SSL_REDIRECT", "1") == "1"
    SECURE_HSTS_SECONDS = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD = True
CELERY_BROKER_URL = os.getenv("CELERY_BROKER_URL", "redis://127.0.0.1:6379/0")
CELERY_RESULT_BACKEND = os.getenv("CELERY_RESULT_BACKEND", "redis://127.0.0.1:6379/1")
CELERY_TASK_ALWAYS_EAGER = os.getenv("CELERY_TASK_ALWAYS_EAGER", "1") == "1"
CELERY_BEAT_SCHEDULE = {
    "crawl-due-sources": {"task": "ingestion.tasks.crawl_due_sources", "schedule": 300.0},
    "discover-phone-merchants": {
        "task": "ingestion.tasks.discover_phone_merchants",
        "schedule": 21600.0,
    },
}
if CATALOG_PRUNE_HIDDEN_ENABLED:
    CELERY_BEAT_SCHEDULE["prune-hidden-catalog"] = {
        "task": "ingestion.tasks.prune_hidden_catalog_task",
        "schedule": 3600.0,
    }
if CRAWL_EXISTING_ONLY:
    CELERY_BEAT_SCHEDULE.pop("discover-phone-merchants", None)
LLM_API_KEY = os.getenv("LLM_API_KEY", "")
LLM_PROVIDER = os.getenv("LLM_PROVIDER", "auto")
LLM_BASE_URL = os.getenv(
    "LLM_BASE_URL",
    "http://127.0.0.1:11434"
    if LLM_PROVIDER in ("ollama", "llama_cpp")
    else "https://api.openai.com/v1",
)
LLM_MODEL = os.getenv("LLM_MODEL", "")
LLM_RESPONSE_FORMAT = os.getenv("LLM_RESPONSE_FORMAT", "json_object")
LLM_TIMEOUT = 20
LLM_LOCAL_TIMEOUT = os.getenv("LLM_LOCAL_TIMEOUT", "180")
# Bounded catalog evidence diagnostics. Search uses its own latency/cache policy.
CATALOG_LLM_DAILY_REQUEST_LIMIT = int(os.getenv("CATALOG_LLM_DAILY_REQUEST_LIMIT", "10"))
CATALOG_LLM_BATCH_SIZE = int(os.getenv("CATALOG_LLM_BATCH_SIZE", "2"))
CATALOG_LLM_MAX_BATCH_CHARS = int(os.getenv("CATALOG_LLM_MAX_BATCH_CHARS", "16000"))
CATALOG_LLM_REQUESTS_PER_RUN = int(os.getenv("CATALOG_LLM_REQUESTS_PER_RUN", "3"))
CATALOG_LLM_RATE_LIMIT_COOLDOWN = int(os.getenv("CATALOG_LLM_RATE_LIMIT_COOLDOWN", "600"))
SEARCH_LLM_ENABLED = os.getenv("SEARCH_LLM_ENABLED", "0") == "1"
SEARCH_LLM_ALLOW_REMOTE = os.getenv("SEARCH_LLM_ALLOW_REMOTE", "0") == "1"
SEARCH_LLM_MODEL = os.getenv("SEARCH_LLM_MODEL", "")
SEARCH_LLM_ALLOW_PAID = os.getenv("SEARCH_LLM_ALLOW_PAID", "0") == "1"
SEARCH_LLM_PAID_DAILY_LIMIT = min(
    1000, max(0, int(os.getenv("SEARCH_LLM_PAID_DAILY_LIMIT", "100")))
)
SEARCH_LLM_TIMEOUT = float(os.getenv("SEARCH_LLM_TIMEOUT", "1"))
SEARCH_LLM_RELAY_ENABLED = os.getenv("SEARCH_LLM_RELAY_ENABLED", "0") == "1"
SEARCH_VISUAL_ENABLED = os.getenv("SEARCH_VISUAL_ENABLED", "0") == "1"
SEARCH_VISUAL_MODEL_VERSION = os.getenv("SEARCH_VISUAL_MODEL_VERSION", "clip-b32-multilingual-v1")
SEARCH_VISUAL_TEXT_MODEL = os.getenv("SEARCH_VISUAL_TEXT_MODEL", "")
SEARCH_VISUAL_IMAGE_MODEL = os.getenv("SEARCH_VISUAL_IMAGE_MODEL", "")
SEARCH_VISUAL_MIN_SIMILARITY = float(os.getenv("SEARCH_VISUAL_MIN_SIMILARITY", "0.22"))
# Legacy settings are retained as inert values for old deployment files.
# Only an explicit diagnostic command may call a model for catalog evidence.
LLM_AUTO_MATCH_ENABLED = False
LLM_ANALYZE_ALL_PRODUCTS = False
MODEL_PATH = DATA_DIR / "matching_model.joblib"
PRICE_MAX_AGE_HOURS = int(os.getenv("PRICE_MAX_AGE_HOURS", "48"))
LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "handlers": {"console": {"class": "logging.StreamHandler"}},
    "root": {"handlers": ["console"], "level": "INFO"},
}
