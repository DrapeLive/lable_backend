"""Local connector interface rehearsal with a verified disposable database."""

from json import loads
from os import environ
from pathlib import Path
from unittest.mock import patch

import decouple
from django.http import JsonResponse

ROOT = Path(environ["STOCKFLOW_MANUAL_ROOT"]).resolve()
DATABASE = "test_stockflow_phase3d_9b_manual13b0"

# Resolve the shared application settings from fixture values and code defaults.
with (
    patch.dict(environ, {
        "SECRET_KEY": (ROOT / "django-key.txt").read_text(encoding="ascii"),
        "DEBUG": "False", "ALLOWED_HOSTS": "127.0.0.1", "CORS_ALLOWED_ORIGINS": "",
        "DB_NAME": DATABASE, "DB_USER": "phase0_runner", "DB_PASSWORD": "",
        "DB_HOST": "127.0.0.1", "DB_PORT": "64332",
        "CELERY_BROKER_URL": "memory://", "CHANNEL_REDIS_URL": "memory://",
    }, clear=True),
    patch.object(decouple, "config", decouple.Config(decouple.RepositoryEmpty())),
):
    from .test_settings_sqlite import *  # noqa: F403

DATABASES = {"default": {
    "ENGINE": "django.db.backends.postgresql", "NAME": DATABASE,
    "HOST": "127.0.0.1", "PORT": "64332", "USER": "phase0_runner", "PASSWORD": "",
    "OPTIONS": {"connect_timeout": 3},
}}
MIGRATION_MODULES = {}
ALLOWED_HOSTS = ["127.0.0.1"]
USE_X_FORWARDED_HOST = False
SECURE_PROXY_SSL_HEADER = None
MEDIA_ROOT = ROOT / "media"
STATIC_ROOT = ROOT / "staticfiles"
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
FIREBASE_CREDENTIALS = None
PUBLIC_VAPID_KEY = PRIVATE_VAPID_KEY = ""
CELERY_BEAT_SCHEDULE = {}
CELERY_RESULT_BACKEND = "cache+memory://"
SYNC_REALTIME_ENABLED = False
TALLY_SCHEDULE_INTERVALS = {}
TALLY_TEST_COMPANY_IDENTIFIERS = frozenset()
TALLY_OUTBOUND_WRITES_ENABLED = False
TALLY_INVOICE_WRITES_ENABLED = False
TALLY_LEDGER_WRITES_ENABLED = False
TALLY_TEST_IMPORT_ENABLED = False
TALLY_OPTIONAL_VOUCHER_ENABLED = False
TALLY_SYNTHETIC_MASTER_ENABLED = False
TALLY_SYNTHETIC_ACCOUNTING_ENABLED = False
TALLY_SYNTHETIC_LIFECYCLE_ENABLED = True
TALLY_SYNTHETIC_FLEET_ENABLED = True


def manual_test_endpoints(get_response):
    allowed_reads = {
        "/health/", "/api/tally/connector/context/", "/api/tally/connector/workspace/",
    }

    def middleware(request):
        if request.method == "GET" and request.path in allowed_reads:
            return get_response(request)
        if request.method == "POST" and request.path == "/api/tally/connector/fleet/":
            try:
                payload = loads(request.body)
            except (ValueError, UnicodeError):
                payload = None
            if isinstance(payload, dict) and payload.get("action") in ("enroll", "status"):
                return get_response(request)
        return JsonResponse({"detail": "Provider work is held in the manual testing environment."}, status=403)

    return middleware


MIDDLEWARE = ["config.settings_tally_manual.manual_test_endpoints", *MIDDLEWARE]
