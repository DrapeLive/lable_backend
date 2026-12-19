"""Run exact test method with full diagnostics."""
import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings_local_test')

import django
django.setup()

# Clear classification log
open('/tmp/class_log.txt', 'w').close()

# Monkey-patch customer_ledger_classification to log
from apps.tally import services
orig_cls = services.customer_ledger_classification

def patched_cls(ledger):
    with open('/tmp/class_log.txt', 'a') as f:
        f.write(f"CALL pk={ledger.pk} name={ledger.name!r} "
                f"group_path={ledger.group_path!r} len={len(ledger.group_path)}\n")
    return orig_cls(ledger)

services.customer_ledger_classification = patched_cls

# Run the actual test
from django.test.utils import get_runner
from django.conf import settings

TestRunner = get_runner(settings)
runner = TestRunner(verbosity=2, keepdb=True)
failures = runner.run_tests(['apps.tally.test_sync_audit.SyncAuditTests.test_rate_tax_fixture_and_verified_masters'])

# Show results
with open('/tmp/class_log.txt', 'r') as f:
    lines = f.readlines()
    print(f"\n=== TOTAL CALLS: {len(lines)} ===")
    # Show first 5 and last 5
    for line in lines[:5]:
        print(line.rstrip())
    if len(lines) > 10:
        print("...")
    for line in lines[-5:]:
        print(line.rstrip())

import sys
sys.exit(1 if failures else 0)
