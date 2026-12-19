"""Write a diagnostic version of customer_ledger_classification that logs to /tmp."""
import os
LOG = '/tmp/classification_log.txt'

os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings_local_test')

import django
django.setup()

# Clear log
open(LOG, 'w').close()

def patched_customer_ledger_classification(ledger):
    with open(LOG, 'a') as f:
        f.write(f"classification called: pk={ledger.pk} name={ledger.name!r} "
                f"group_path={ledger.group_path!r} parent_group_id={ledger.parent_group_id}\n")
        if ledger.parent_group:
            f.write(f"  parent_group.name={ledger.parent_group.name!r}\n")
    from apps.tally.services import customer_ledger_classification as orig
    result = orig(ledger)
    with open(LOG, 'a') as f:
        f.write(f"  -> {result!r}\n")
    return result

# Monkey-patch
from apps.tally import services
services.customer_ledger_classification = patched_customer_ledger_classification

# Now run the test
if __name__ == '__main__':
    import sys
    from django.test.utils import get_runner
    from django.conf import settings
    TestRunner = get_runner(settings)
    runner = TestRunner(verbosity=2, keepdb=True)
    failures = runner.run_tests(['apps.tally.test_sync_audit.SyncAuditTests.test_rate_tax_fixture_and_verified_masters'])
    
    with open(LOG, 'r') as f:
        print("=== LOG ===")
        print(f.read())
    
    sys.exit(1 if failures else 0)
