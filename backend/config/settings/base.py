"""所有环境共享的 Django 设置。"""

from __future__ import annotations

import os
from pathlib import Path

from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parents[2]
load_dotenv(BASE_DIR.parent / ".env")


def env(name: str, default: str = "") -> str:
    return os.getenv(name, default)


def env_bool(name: str, default: bool = False) -> bool:
    return env(name, str(default)).lower() in {"1", "true", "yes", "on"}


SECRET_KEY = env("SECRET_KEY", "unsafe-development-only-key")
DEBUG = env_bool("DEBUG", False)
ALLOWED_HOSTS = [item.strip() for item in env("ALLOWED_HOSTS", "localhost,127.0.0.1").split(",") if item.strip()]
# SSRF exception for an administrator-approved split-horizon DNS mapping.
# A hostname alone never grants access to arbitrary private IP addresses.
SSRF_ALLOWED_HOSTS = [
    item.strip().lower() for item in env("SSRF_ALLOWED_HOSTS", "club.honor.com").split(",") if item.strip()
]
SSRF_ALLOWED_PRIVATE_IPS = [item.strip() for item in env("SSRF_ALLOWED_PRIVATE_IPS", "").split(",") if item.strip()]

INSTALLED_APPS = [
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "corsheaders",
    "rest_framework",
    "rest_framework.authtoken",
    "django_filters",
    "drf_spectacular",
    "django_celery_beat",
    "apps.common",
    "apps.accounts",
    "apps.products",
    "apps.sources",
    "apps.collection",
    "apps.reviews",
    "apps.analysis",
    "apps.reports",
    "apps.assistant",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "corsheaders.middleware.CorsMiddleware",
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
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    }
]
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": env("POSTGRES_DB", "phone_voice_insight"),
        "USER": env("POSTGRES_USER", "pvi"),
        "PASSWORD": env("POSTGRES_PASSWORD", ""),
        "HOST": env("POSTGRES_HOST", "localhost"),
        "PORT": env("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 60,
        "OPTIONS": {"connect_timeout": int(env("POSTGRES_CONNECT_TIMEOUT", "5"))},
    }
}

AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

LANGUAGE_CODE = "zh-hans"
TIME_ZONE = env("TIME_ZONE", "Asia/Shanghai")
USE_I18N = True
USE_TZ = True

STATIC_URL = "/static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": [
        "rest_framework.authentication.TokenAuthentication",
    ],
    "DEFAULT_PERMISSION_CLASSES": [
        "apps.accounts.permissions.RoleBasedAccessPermission",
    ],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_PAGINATION_CLASS": "apps.common.pagination.StandardResultsSetPagination",
    "DEFAULT_FILTER_BACKENDS": [
        "django_filters.rest_framework.DjangoFilterBackend",
        "rest_framework.filters.SearchFilter",
        "rest_framework.filters.OrderingFilter",
    ],
    "EXCEPTION_HANDLER": "apps.common.exceptions.api_exception_handler",
    "PAGE_SIZE": 20,
    "DEFAULT_THROTTLE_RATES": {"assistant_chat": "10/min"},
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Phone Voice Insight API",
    "DESCRIPTION": "手机用户口碑洞察平台后端 API",
    "VERSION": "0.1.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "ENUM_NAME_OVERRIDES": {
        "AnalysisStatusEnum": "apps.analysis.models.AnalysisStatus.choices",
        "CollectionStatusEnum": "apps.collection.models.CollectionStatus.choices",
        "ReviewStatusEnum": "apps.reviews.models.ReviewStatus.choices",
    },
}

CORS_ALLOWED_ORIGINS = [
    item.strip() for item in env("CORS_ALLOWED_ORIGINS", "http://localhost:5173").split(",") if item.strip()
]

REDIS_HOST = env("REDIS_HOST", "localhost")
REDIS_PORT = int(env("REDIS_PORT", "6379"))
REDIS_DB = int(env("REDIS_DB", "0"))
REDIS_URL = env("REDIS_URL", f"redis://{REDIS_HOST}:{REDIS_PORT}/{REDIS_DB}")
CACHES = {
    "default": {
        "BACKEND": "django.core.cache.backends.redis.RedisCache",
        "LOCATION": REDIS_URL,
    }
}
CELERY_BROKER_URL = env("CELERY_BROKER_URL", REDIS_URL)
CELERY_RESULT_BACKEND = env("CELERY_RESULT_BACKEND", f"redis://{REDIS_HOST}:{REDIS_PORT}/1")
CELERY_TASK_TRACK_STARTED = True
CELERY_TASK_TIME_LIMIT = int(env("CELERY_TASK_TIME_LIMIT", "7200"))
CELERY_BEAT_SCHEDULER = "django_celery_beat.schedulers:DatabaseScheduler"

AI_PROVIDER = env("AI_PROVIDER", "openai_compatible")
AI_BASE_URL = env("AI_BASE_URL", "")
AI_API_KEY = env("AI_API_KEY", "")
AI_MODEL = env("AI_MODEL", "")
AI_THINKING_MODE = env("AI_THINKING_MODE", "")
AI_TIMEOUT_SECONDS = int(env("AI_TIMEOUT_SECONDS", "60"))
AI_MAX_RETRIES = int(env("AI_MAX_RETRIES", "2"))
AI_CONCURRENCY = min(max(int(env("AI_CONCURRENCY", "2")), 1), 2)
AI_TEMPERATURE = float(env("AI_TEMPERATURE", "0"))
AI_MAX_OUTPUT_TOKENS = int(env("AI_MAX_OUTPUT_TOKENS", "1500"))
AI_ALLOW_FAKE_PROVIDER = env_bool("AI_ALLOW_FAKE_PROVIDER", False)
# Public image CDN suffixes permitted for one-time structured vision input.
AI_VISION_IMAGE_HOSTS = [
    host.strip().lower() for host in env("AI_VISION_IMAGE_HOSTS", "honor.com,hihonor.com").split(",") if host.strip()
]
HONOR_SHARED_COLLECTION_AUTHORIZED = env_bool("HONOR_SHARED_COLLECTION_AUTHORIZED", False)
AI_CREDENTIAL_ENCRYPTION_KEY = env("AI_CREDENTIAL_ENCRYPTION_KEY") or SECRET_KEY
AI_AUTOMATION_ENABLED = env_bool("AI_AUTOMATION_ENABLED", True)
AI_AUTOMATION_BATCH_SIZE = min(max(int(env("AI_AUTOMATION_BATCH_SIZE", "10")), 1), 50)
AI_AUTOMATION_MAX_ATTEMPTS = min(max(int(env("AI_AUTOMATION_MAX_ATTEMPTS", "2")), 1), 3)
AI_AUTOMATION_DAILY_TOKEN_BUDGET = max(int(env("AI_AUTOMATION_DAILY_TOKEN_BUDGET", "100000")), 0)
# UNLIMITED removes the daily token ceiling only; retries, timeouts and rate limits remain active.
# Keep LIMITED as the safe default, especially for paid cloud providers.
AI_AUTOMATION_TOKEN_LIMIT_MODE = env("AI_AUTOMATION_TOKEN_LIMIT_MODE", "LIMITED").strip().upper()
if AI_AUTOMATION_TOKEN_LIMIT_MODE not in {"LIMITED", "UNLIMITED"}:
    raise ValueError("AI_AUTOMATION_TOKEN_LIMIT_MODE must be LIMITED or UNLIMITED")
AI_AUTOMATION_REQUESTS_PER_MINUTE = min(max(int(env("AI_AUTOMATION_REQUESTS_PER_MINUTE", "6")), 1), 60)
AI_LIVE_ACCEPTANCE_ENABLED = env_bool("AI_LIVE_ACCEPTANCE_ENABLED", False)
AI_LIVE_ACCEPTANCE_MAX_ITEMS = min(max(int(env("AI_LIVE_ACCEPTANCE_MAX_ITEMS", "10")), 1), 10)
ASSISTANT_OPEN_TO_ALL = env_bool("ASSISTANT_OPEN_TO_ALL", True)
ASSISTANT_AI_PRIVATE_HOST_ALLOWLIST = [
    item.strip().lower() for item in env("ASSISTANT_AI_PRIVATE_HOST_ALLOWLIST", "").split(",") if item.strip()
]
ASSISTANT_MAX_MESSAGES_PER_CONVERSATION = min(max(int(env("ASSISTANT_MAX_MESSAGES_PER_CONVERSATION", "200")), 20), 1000)
ASSISTANT_MAX_EXECUTION_SECONDS = min(max(int(env("ASSISTANT_MAX_EXECUTION_SECONDS", "180")), 30), 300)
RAG_INDEXING_ENABLED = env_bool("RAG_INDEXING_ENABLED", True)
RAG_EMBEDDING_PROVIDER = env("RAG_EMBEDDING_PROVIDER", "disabled").strip().lower()
RAG_EMBEDDING_BASE_URL = env("RAG_EMBEDDING_BASE_URL", "").strip()
RAG_EMBEDDING_API_KEY = env("RAG_EMBEDDING_API_KEY", "")
RAG_EMBEDDING_MODEL = env("RAG_EMBEDDING_MODEL", "BAAI/bge-m3").strip()
RAG_EMBEDDING_DIMENSIONS = 1024
RAG_EMBEDDING_TIMEOUT_SECONDS = min(max(int(env("RAG_EMBEDDING_TIMEOUT_SECONDS", "30")), 5), 120)
RAG_RETRIEVAL_LIMIT = min(max(int(env("RAG_RETRIEVAL_LIMIT", "20")), 1), 50)
DASHBOARD_WATCH_MIN_COUNT = max(int(env("DASHBOARD_WATCH_MIN_COUNT", "5")), 1)
DASHBOARD_WATCH_GROWTH_PERCENT = max(int(env("DASHBOARD_WATCH_GROWTH_PERCENT", "50")), 0)
DASHBOARD_COMPARISON_MIN_SAMPLE = max(int(env("DASHBOARD_COMPARISON_MIN_SAMPLE", "30")), 1)
DASHBOARD_REFRESH_SECONDS = max(int(env("DASHBOARD_REFRESH_SECONDS", "300")), 30)

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {
        "standard": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"},
    },
    "handlers": {
        "console": {"class": "logging.StreamHandler", "formatter": "standard"},
    },
    "root": {"handlers": ["console"], "level": env("LOG_LEVEL", "INFO")},
}
