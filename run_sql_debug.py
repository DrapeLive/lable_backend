"""Run exact test with SQL logging."""
import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings_local_test')

import django
django.setup()

# Clear log
open('/tmp/sql_log.txt', 'w').close()

from django.db import connection
old_execute = connection.cursor().execute

def logged_execute(sql, params=None):
    if 'tally_tallyledger' in sql.lower() or 'INSERT' in sql.upper():
        with open('/tmp/sql_log.txt', 'a') as f:
            f.write(f"SQL: {sql}\nPARAMS: {params}\n\n")
    return old_execute(sql, params)

connection.cursor().execute = logged_execute

from django.test.utils import get_runner
from django.conf import settings

TestRunner = get_runner(settings)
runner = TestRunner(verbosity=2, keepdb=True)
failures = runner.run_tests(['apps.tally.test_sync_audit.SyncAuditTests.test_rate_tax_fixture_and_verified_masters'])

print("\n=== SQL LOG ===")
with open('/tmp/sql_log.txt', 'r') as f:
    content = f.read()
    # Show first 100 lines
    lines = content.split('\n')[:50]
    for line in lines:
        print(line)

import sys
sys.exit(1 if failures else 0)
