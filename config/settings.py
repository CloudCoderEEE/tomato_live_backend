import os
from pathlib import Path
from urllib.parse import urlparse

from corsheaders.defaults import default_headers
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


def _env_bool(key: str, default: bool = False) -> bool:
    val = os.environ.get(key)
    if val is None or val == "":
        return default
    return val.lower() in ("true", "1", "yes")


def _env_int(key: str, default: int) -> int:
    val = os.environ.get(key)
    if val is None or val == "":
        return default
    try:
        return int(val)
    except ValueError:
        return default


def _env_float(key: str, default: float) -> float:
    val = os.environ.get(key)
    if val is None or val == "":
        return default
    try:
        return float(val)
    except ValueError:
        return default


def _env_radii(key: str, default: list[float]) -> list[float]:
    val = os.environ.get(key, "").strip()
    if not val:
        return default
    radii: list[float] = []
    for part in val.split(","):
        try:
            r = float(part.strip())
            if r > 0:
                radii.append(r)
        except ValueError:
            continue
    return radii or default


SECRET_KEY = os.environ.get("DJANGO_SECRET_KEY", "")
if not SECRET_KEY:
    # Ephemeral runtime key ONLY for local/build commands (never a committed static secret).
    import secrets

    SECRET_KEY = secrets.token_urlsafe(48)

DEBUG = _env_bool("DJANGO_DEBUG", False)
ALLOWED_HOSTS = [h.strip() for h in os.environ.get("ALLOWED_HOSTS", "*").split(",") if h.strip()]

# CRITICAL: Prevent 301/500 redirects on POST requests without trailing slashes
APPEND_SLASH = False

INSTALLED_APPS = [
    "django.contrib.contenttypes",
    "django.contrib.auth",
    "django.contrib.staticfiles",
    "corsheaders",
    "accounts",
    "orders",
    "payments",
    "locations",
    "dispatch",
    "tracking",
    "support",
    "eval_hooks",
]

MIDDLEWARE = [
    "corsheaders.middleware.CorsMiddleware",
    "django.middleware.security.SecurityMiddleware",
    "django.middleware.common.CommonMiddleware",
    "core.rate_limit.RedisRateLimitMiddleware",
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
            ],
        },
    },
]

WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

AUTH_USER_MODEL = "accounts.User"


def _build_database_config() -> dict:
    db_url = os.environ.get("DATABASE_URL", "").strip()
    if db_url:
        parsed = urlparse(db_url)
        if parsed.scheme.startswith("postgres"):
            return {
                "ENGINE": "django.db.backends.postgresql",
                "NAME": parsed.path.lstrip("/") or "tomato_live",
                "USER": parsed.username or "",
                "PASSWORD": parsed.password or "",
                "HOST": parsed.hostname or "localhost",
                "PORT": str(parsed.port or 5432),
                "CONN_MAX_AGE": 0,
                "CONN_HEALTH_CHECKS": True,
                "OPTIONS": {
                    "pool": {
                        "min_size": _env_int("DB_POOL_MIN_SIZE", 2),
                        "max_size": _env_int("DB_POOL_MAX_SIZE", 20),
                        "timeout": _env_int("DB_POOL_TIMEOUT", 15),
                    }
                },
            }
        if parsed.scheme == "sqlite":
            return {
                "ENGINE": "django.db.backends.sqlite3",
                "NAME": parsed.path.lstrip("/") or str(BASE_DIR / "db.sqlite3"),
            }
    return {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": os.environ.get("POSTGRES_DB", "tomato_live"),
        "USER": os.environ.get("POSTGRES_USER", "tomato"),
        "PASSWORD": os.environ.get("POSTGRES_PASSWORD", ""),
        "HOST": os.environ.get("POSTGRES_HOST", "localhost"),
        "PORT": os.environ.get("POSTGRES_PORT", "5432"),
        "CONN_MAX_AGE": 0,
        "CONN_HEALTH_CHECKS": True,
        "OPTIONS": {
            "pool": {
                "min_size": _env_int("DB_POOL_MIN_SIZE", 2),
                "max_size": _env_int("DB_POOL_MAX_SIZE", 20),
                "timeout": _env_int("DB_POOL_TIMEOUT", 15),
            }
        },
    }


DATABASES = {"default": _build_database_config()}

AUTH_PASSWORD_VALIDATORS = []

LANGUAGE_CODE = "en-us"
TIME_ZONE = "UTC"
USE_I18N = False
USE_TZ = True

STATIC_URL = "static/"
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

# Auth is a bearer token, never a cookie, so any origin is fine without credentials
CORS_ALLOW_ALL_ORIGINS = True
CORS_ALLOW_HEADERS = (*default_headers, "idempotency-key", "last-event-id")
CORS_EXPOSE_HEADERS = [
    "X-Idempotent-Replay",
    "X-RateLimit-Limit",
    "X-RateLimit-Remaining",
    "Retry-After",
]

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "formatters": {"line": {"format": "%(asctime)s %(levelname)s %(name)s %(message)s"}},
    "handlers": {"console": {"class": "logging.StreamHandler", "formatter": "line"}},
    "root": {"handlers": ["console"], "level": os.environ.get("LOG_LEVEL", "INFO")},
    "loggers": {
        "httpx": {"level": "WARNING"},
        # Ordinary 4xx responses are not worth a log line each
        "django.request": {"level": "ERROR"},
    },
}

# Redis & Celery
REDIS_URL = os.environ.get("REDIS_URL", "redis://localhost:6379/0")
CELERY_BROKER_URL = os.environ.get("CELERY_BROKER_URL", REDIS_URL)
CELERY_RESULT_BACKEND = os.environ.get("CELERY_RESULT_BACKEND", REDIS_URL)
CELERY_ACCEPT_CONTENT = ["json"]
CELERY_TASK_SERIALIZER = "json"
CELERY_RESULT_SERIALIZER = "json"
CELERY_TIMEZONE = "UTC"
# Nothing reads task results; storing them would only cost Redis memory and connections
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_ACKS_LATE = True
CELERY_WORKER_PREFETCH_MULTIPLIER = 1

GEO_CLEANUP_INTERVAL_SECONDS = _env_int("GEO_CLEANUP_INTERVAL_SECONDS", 30)
DISPATCH_SWEEP_INTERVAL_SECONDS = _env_int("DISPATCH_SWEEP_INTERVAL_SECONDS", 10)
WORKER_HEARTBEAT_INTERVAL_SECONDS = 15

CELERY_BEAT_SCHEDULE = {
    "cleanup-expired-riders-geo": {
        "task": "locations.tasks.cleanup_expired_riders",
        "schedule": float(GEO_CLEANUP_INTERVAL_SECONDS),
        "options": {"expires": GEO_CLEANUP_INTERVAL_SECONDS},
    },
    "sweep-dispatch": {
        "task": "dispatch.tasks.sweep_dispatch",
        "schedule": float(DISPATCH_SWEEP_INTERVAL_SECONDS),
        "options": {"expires": DISPATCH_SWEEP_INTERVAL_SECONDS},
    },
    "worker-heartbeat": {
        "task": "locations.tasks.worker_heartbeat",
        "schedule": float(WORKER_HEARTBEAT_INTERVAL_SECONDS),
        "options": {"expires": WORKER_HEARTBEAT_INTERVAL_SECONDS},
    },
}

# JWT Configuration (loaded strictly from environment; never hardcoded)
JWT_SECRET = os.environ.get("JWT_SECRET", "") or SECRET_KEY
JWT_ALGORITHM = os.environ.get("JWT_ALGORITHM", "HS256")
JWT_EXPIRES_HOURS = _env_int("JWT_EXPIRES_HOURS", 24)

# Payments Webhook Signing
PAYMENT_WEBHOOK_SECRET = os.environ.get("PAYMENT_WEBHOOK_SECRET", "")
PAYMENT_WEBHOOK_TOLERANCE_SECONDS = _env_int("PAYMENT_WEBHOOK_TOLERANCE_SECONDS", 300)

# Dispatch & ETA Tuning
OFFER_TIMEOUT_SECONDS = _env_int("OFFER_TIMEOUT_SECONDS", 30)
RIDER_ONLINE_TTL_SECONDS = _env_int("RIDER_ONLINE_TTL_SECONDS", 60)
DISPATCH_RADII_KM = _env_radii("DISPATCH_RADII_KM", [3.0, 6.0, 12.0])
DISPATCH_MAX_ATTEMPTS = _env_int("DISPATCH_MAX_ATTEMPTS", 20)
DISPATCH_RETRY_DELAY_SECONDS = _env_int("DISPATCH_RETRY_DELAY_SECONDS", 3)
# After this long without a rider the order needs a person, not more offers
DISPATCH_MAX_WAIT_SECONDS = _env_int("DISPATCH_MAX_WAIT_SECONDS", 600)
REJECT_COOLDOWN_SECONDS = _env_int("REJECT_COOLDOWN_SECONDS", 120)
AVG_CITY_SPEED_KMH = _env_float("AVG_CITY_SPEED_KMH", 22.0)
ROAD_FACTOR = _env_float("ROAD_FACTOR", 1.35)

# Bonus: Batching & Surge
ENABLE_BATCHING = _env_bool("ENABLE_BATCHING", True)
BATCH_MAX_RESTAURANT_DISTANCE_KM = _env_float("BATCH_MAX_RESTAURANT_DISTANCE_KM", 1.0)
BATCH_MAX_DETOUR_KM = _env_float("BATCH_MAX_DETOUR_KM", 2.0)
SURGE_RADIUS_KM = _env_float("SURGE_RADIUS_KM", 5.0)

# Bonus: Redis Sliding-Window Rate Limiting
RATE_LIMIT_ENABLED = _env_bool("RATE_LIMIT_ENABLED", True)
RATE_LIMIT_DEFAULT_PER_MIN = _env_int("RATE_LIMIT_DEFAULT_PER_MIN", 5000)
RATE_LIMIT_RIDER_LOCATION_PER_MIN = _env_int("RATE_LIMIT_RIDER_LOCATION_PER_MIN", 10000)
RATE_LIMIT_EVAL_PER_MIN = _env_int("RATE_LIMIT_EVAL_PER_MIN", 1000)
RATE_LIMIT_AUTH_PER_MIN = _env_int("RATE_LIMIT_AUTH_PER_MIN", 60)

# Grounded AI Support
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "")
GEMINI_MODEL = os.environ.get("GEMINI_MODEL", "gemini-flash-lite-latest")
OPENAI_API_KEY = os.environ.get("OPENAI_API_KEY", "")
OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
