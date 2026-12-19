"""Throwaway settings for realtime-sync end-to-end checks.

Targets a disposable Postgres/Redis pair (see docs/realtime-sync-e2e.md) on
non-default ports so it can never reach the local dev or production database.
"""

from .settings import *  # noqa

DEBUG = True
SECURE_SSL_REDIRECT = False
SESSION_COOKIE_SECURE = False
CSRF_COOKIE_SECURE = False
SECURE_HSTS_SECONDS = 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = False
SECURE_HSTS_PRELOAD = False
SECURE_PROXY_SSL_HEADER = None
USE_X_FORWARDED_HOST = False

ALLOWED_HOSTS = [*ALLOWED_HOSTS, "localhost", "127.0.0.1", "testserver"]

DATABASES = {
    "default": {
        "ENGINE": "django.db.backends.postgresql",
        "NAME": "stockflow_e2e",
        "USER": "postgres",
        "PASSWORD": "postgres",
        "HOST": "127.0.0.1",
        "PORT": "5433",
    }
}

# Real Redis, dedicated vhost, so the fan-out is exercised over the wire.
CHANNEL_LAYERS = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {"hosts": ["redis://127.0.0.1:6379/9"]},
    }
}
CACHES["realtime"] = {**CACHES["realtime"], "LOCATION": "redis://127.0.0.1:6379/9"}
CELERY_BROKER_URL = "redis://127.0.0.1:6379/9"

SYNC_REALTIME_ENABLED = True
# Longer than any e2e run so heartbeat frames cannot interleave with assertions.
SYNC_HEARTBEAT_SECONDS = 3600
