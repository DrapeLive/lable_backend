"""Offline SQL inspection for the tally sync finalize/fail path.

Compiles the exact querysets used by finalize_sync()/fail_sync()/views with a
PostgreSQL compiler (no database connection required) so the generated SQL --
especially JOIN types and the FOR UPDATE clause -- can be reviewed.

Run from the backend directory:

    venv/Scripts/python.exe manual_verification/inspect_finalize_sql.py
"""

import os
import sys

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, BASE_DIR)
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.test_settings_sqlite")

import django  # noqa: E402
from django.conf import settings  # noqa: E402

django.setup()

from django.db import connection as sqlite_connection  # noqa: E402
from django.db.backends.postgresql.base import DatabaseWrapper  # noqa: E402

from apps.tally import services  # noqa: E402
from apps.tally.models import (  # noqa: E402
    TallyOutstandingSnapshot,
    TallySyncRun,
)

PG_SETTINGS = {
    "ENGINE": "django.db.backends.postgresql",
    "NAME": "inspect",
    "USER": "inspect",
    "PASSWORD": "",
    "HOST": "",
    "PORT": "",
    "TIME_ZONE": settings.USE_TZ and "UTC" or None,
    "ATOMIC_REQUESTS": False,
    "AUTOCOMMIT": True,
    "CONN_MAX_AGE": 0,
    "CONN_HEALTH_CHECKS": False,
    "OPTIONS": {},
    "TEST": {"CHARSET": None, "COLLATION": None, "NAME": None, "MIRROR": None},
}
pg = DatabaseWrapper(PG_SETTINGS, alias="pg_inspect")
# Never open a real connection: the compiler only asks for autocommit state.
pg.get_autocommit = lambda: False


def compile_qs(qs, note):
    compiler = qs.query.get_compiler(connection=pg)
    sql, params = compiler.as_sql()
    print(f"--- {note}")
    print(sql)
    print()


# 1. finalize_sync(): run row lock
compile_qs(
    TallySyncRun.objects.select_for_update()
    .select_related("connection", "company")
    .filter(pk=1),
    "finalize_sync run lock",
)

# 2. finalize_sync(): snapshot row lock
compile_qs(
    TallyOutstandingSnapshot.objects.select_for_update().filter(sync_run_id=1),
    "finalize_sync snapshot lock (filter sync_run)",
)

# 3. fail_sync(): run row lock with select_related('snapshot')
compile_qs(
    TallySyncRun.objects.select_for_update().select_related("snapshot").filter(pk=1),
    "fail_sync run lock (select_related snapshot)",
)

# 4. _connector_run() lookup used by SyncFinalizeView before locking
compile_qs(
    TallySyncRun.objects.select_related("snapshot", "connection").filter(sync_id=1),
    "SyncFinalizeView _connector_run lookup",
)

# 5. finalize_sync(): supersede previous runs (filter spanning reverse OneToOne)
compile_qs(
    TallySyncRun.objects.filter(snapshot__id__in=[1]),
    "finalize_sync supersede filter (joined select; update() uses this as subquery)",
)

# 6. AgentRegistrationView agent lock (for comparison)
from apps.tally.models import TallyAgent  # noqa: E402

compile_qs(
    TallyAgent.objects.select_for_update().select_related("connection").filter(pk=1),
    "AgentRegistrationView agent lock",
)

print(f"sqlite dialect check (sanity): {sqlite_connection.vendor}")
