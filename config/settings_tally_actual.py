"""Dedicated loopback Docker service for isolated Tally qualification."""

from json import loads
from os import environ
from pathlib import Path

from django.core.exceptions import ImproperlyConfigured

from .settings import *  # noqa: F403

TALLY_ACTUAL_MASTER_BASELINE = loads(Path(environ["STOCKFLOW_13B1_SCOPE_FILE"]).read_text(encoding="utf-8"))
TALLY_ACTUAL_DOCKER_QUALIFICATION = True
if not TALLY_ACTUAL_MASTER_BASELINE["database"].startswith("stockflow_13b1_"):
    raise ImproperlyConfigured("Choose the marked, isolated qualification database.")
if DATABASES["default"]["NAME"] != TALLY_ACTUAL_MASTER_BASELINE["database"]:
    raise ImproperlyConfigured("DB_NAME does not match the approved qualification database.")

ALLOWED_HOSTS = ["127.0.0.1"]
TALLY_ACTUAL_HTTPS_HOST = environ.get("STOCKFLOW_13B1_HTTPS_HOST", "")
if TALLY_ACTUAL_HTTPS_HOST:
    if (TALLY_ACTUAL_HTTPS_HOST != "backendtest.xlapparals.in"
            or TALLY_ACTUAL_MASTER_BASELINE.get("profile") not in (
                "TALLY_XML_CUSTOMERS_V1", "TALLY_XML_CUSTOMER_CATALOG_V1", "TALLY_XML_INVOICE_SETUP_V1",
            )
            or not TALLY_ACTUAL_MASTER_BASELINE.get("https_login")):
        raise ImproperlyConfigured("HTTPS qualification requires an approved customer or catalog test scope.")
    ALLOWED_HOSTS.append(TALLY_ACTUAL_HTTPS_HOST)
USE_X_FORWARDED_HOST = False
SECURE_PROXY_SSL_HEADER = None
SECURE_SSL_REDIRECT = False
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"
CELERY_BEAT_SCHEDULE = {}
CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
CACHES = {alias: {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": alias}
          for alias in ("default", "realtime")}
EMAIL_BACKEND = "django.core.mail.backends.locmem.EmailBackend"
FIREBASE_CREDENTIALS = None
PUBLIC_VAPID_KEY = PRIVATE_VAPID_KEY = ""
SYNC_REALTIME_ENABLED = False
TALLY_OUTBOUND_WRITES_ENABLED = False
TALLY_INVOICE_WRITES_ENABLED = False
TALLY_LEDGER_WRITES_ENABLED = False
TALLY_TEST_IMPORT_ENABLED = False
TALLY_OPTIONAL_VOUCHER_ENABLED = False
TALLY_SYNTHETIC_MASTER_ENABLED = False
TALLY_SYNTHETIC_ACCOUNTING_ENABLED = False
TALLY_SCHEDULE_INTERVALS = {}

MIDDLEWARE = ["apps.tally.qualification_http.local_qualification_only", *MIDDLEWARE]
