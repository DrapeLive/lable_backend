"""Exact reproduction of test_rate_tax_fixture_and_verified_masters without test framework."""
import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings_local_test')

import django
django.setup()

from django.test.utils import get_runner
from django.conf import settings
from django.test import override_settings
from django.core.management import call_command

# Clear any prior state and create fresh tables
from django.db import connection
cursor = connection.cursor()
# Disable deferred constraint checks
cursor.execute("PRAGMA defer_foreign_keys=ON")

# Create tables using syncdb (equivalent to test framework behavior)
from django.core.management import call_command
try:
    call_command('migrate', '--run-syncdb', verbosity=0)
except Exception as e:
    pass

# Now simulate the exact test
from django.test import override_settings

@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"], TALLY_OUTBOUND_WRITES_ENABLED=False)
def run_exact_test():
    from apps.tally.tests import TallyTestBase
    from apps.tally.models import TallyLedger, TallyVoucherType
    from apps.tally.services import _outbound_invoice_snapshot, invoice_validation_errors
    from apps.orders.models import Order, DispatchInvoice
    from decimal import Decimal
    from django.utils import timezone
    
    # Exact setUp from TallyTestBase + SyncAuditTests
    from django.test import TestCase
    from django.test.client import Client
    from rest_framework.test import APIClient
    from django.contrib.auth import get_user_model
    from apps.business.models import Brand
    from apps.agents.models import Agent
    from apps.customers.models import Customer
    from apps.tally.models import TallyCompanyConnection, TallyAgent, TallyConnectorApiKey
    
    User = get_user_model()
    
    client = APIClient()
    company = Brand.objects.create(name="Company A", phone="1", email="a@example.com", address_line1="A")
    other_company = Brand.objects.create(name="Company B", phone="2", email="b@example.com", address_line1="B")
    admin = User.objects.create_user(username="admin-a", email="admin-a@example.com", password="pass1234", role="ADMIN", brand=company)
    agent_user = User.objects.create_user(username="agent-a", email="agent-a@example.com", password="pass1234", role="AGENT", brand=company)
    agent = Agent.objects.create(user=agent_user, contact="111")
    customer = Customer.objects.create(name="Existing Customer", contact="333", agent=agent)
    
    connection_obj = TallyCompanyConnection.objects.create(company=company, external_id="Tally-A", name="Tally A", status="CONNECTED")
    tally_agent = TallyAgent.objects.create(connection=connection_obj, name="Agent A")
    tally_agent.set_registration_key("reg-key-a")
    tally_agent.save()
    token = tally_agent.issue_token()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    
    # SyncAuditTests.setUp additions
    customer.state = "Maharashtra"
    customer.state_code = "27"
    customer.gst = "27ABCDE1234F1Z5"
    customer.gst_registration_type = "REGULAR"
    customer.save()
    connection_obj.accounting_config = {"voucher_type": "Sales", "sales_ledger": "Sales",
        "voucher_mode": "INVENTORY", "invoice_representation": "INVENTORY",
        "unit": "pcs", "supplier_state": "Maharashtra",
        "supplier_state_code": "27", "supplier_gstin": "27ABCDE1234F1Z5",
        "tax_ledgers": [
            {"ledger": "Output CGST", "rate": "2.5", "kind": "CGST"},
            {"ledger": "Output SGST", "rate": "2.5", "kind": "SGST"}]}
    connection_obj.verified_company_identifier = connection_obj.external_id
    connection_obj.save()
    
    ledger_row = TallyLedger.objects.create(company=company, connection=connection_obj,
        external_id="party", name="Customer", customer=customer, is_customer=True,
        group_path="Sundry Debtors")
    sales_ledger_row = TallyLedger.objects.create(company=company, connection=connection_obj,
        external_id="sales", name="Sales", group_path="Primary -> Sales Accounts")
    vt = TallyVoucherType.objects.create(company=company, connection=connection_obj,
        external_id="vt-sales", name="Sales", is_inventory_voucher=True, numbering_method="Automatic")
    
    # Verify the ledger object BEFORE passing to snapshot
    ledger_row.refresh_from_db()
    print(f"LEDGER_BEFORE_SNAPSHOT:")
    print(f"  pk={ledger_row.pk}")
    print(f"  name={ledger_row.name!r}")
    print(f"  group_path={ledger_row.group_path!r} (type={type(ledger_row.group_path).__name__}, len={len(ledger_row.group_path)})")
    print(f"  parent_group_id={ledger_row.parent_group_id}")
    
    # Also check via direct DB query
    from django.db import connection as db_conn
    with db_conn.cursor() as cur:
        cur.execute("SELECT id, name, group_path, parent_group_id FROM tally_tallyledger WHERE id=%s", [ledger_row.pk])
        row = cur.fetchone()
        print(f"DB_QUERY: id={row[0]} name={row[1]!r} group_path={row[2]!r} parent_group_id={row[3]}")
    
    # Now create invoice and run snapshot
    order = Order.objects.create(customer=customer, agent=agent, status="DISPATCHED")
    invoice = DispatchInvoice.objects.create(original_order=order, dispatch_order=order, customer=customer,
        invoice_number="INV-A", sequence=1, subtotal=Decimal("55380"), tax=Decimal("2769"), total=Decimal("58149"),
        review_status="APPROVED", dispatched_at=timezone.now(),
        item_snapshot=[{"item_price": str(r), "quantity": q, "piece_count": "1", "tax": "0",
                       "stock_mapping_status": "VERIFIED", "verified_tally_stock_identity": "Junior Shirt - Size 20 x 36",
                       "stock_item_description": "Junior Shirt - Size 20 x 36", "hsn": "62052000", "unit": "pcs"}
                      for r, q in [(330, 9), (340, 80), (350, 53), (360, 9), (380, 9)]])
    
    snapshot = _outbound_invoice_snapshot(invoice, connection_obj, ledger_row)
    errs = invoice_validation_errors(snapshot)
    print(f"RESULT: errors={errs!r}")
    
    for d in snapshot.get("rule_diagnostics", []):
        print(f"  diag: {d.get('code')} blocking={d.get('invoice_blocking')}")

if __name__ == '__main__':
    run_exact_test()