"""R1.2X disposable cluster only; never use the business database configuration."""
from .settings_local_test import *  # noqa

MIGRATION_MODULES = {}
DATABASES = {"default": {
    "ENGINE": "django.db.backends.postgresql", "HOST": "127.0.0.1",
    "PORT": "55439", "NAME": "r12x_offline", "USER": "postgres", "PASSWORD": "",
    "TEST": {"NAME": "test_r12x_offline"},
}}
TALLY_OUTBOUND_WRITES_ENABLED = False
TALLY_INVOICE_WRITES_ENABLED = False
TALLY_LEDGER_WRITES_ENABLED = False
TALLY_TEST_IMPORT_ENABLED = False
TALLY_OPTIONAL_VOUCHER_ENABLED = False
CELERY_BROKER_URL = "memory://"
CELERY_RESULT_BACKEND = "cache+memory://"
