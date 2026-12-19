"""Mimic EXACT test framework database setup."""
import os
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings_local_test')

import django
django.setup()

# Mimic what Django test framework does: syncdb for apps with MIGRATION_MODULES=None
from django.core.management import call_command

# First, truncate any existing data
from django.db import connection
with connection.cursor() as cur:
    cur.execute("DELETE FROM tally_tallyledger")
    cur.execute("DELETE FROM tally_tallyvouchertype")
    cur.execute("DELETE FROM tally_tallycompanyconnection")
    cur.execute("DELETE FROM customers_customer")
    cur.execute("DELETE FROM agents_agent")
    cur.execute("DELETE FROM accounts_user")
    cur.execute("DELETE FROM business_brand")

print("Running syncdb-equivalent...")
call_command('migrate', '--run-syncdb', verbosity=1)

# Clear classification log
open('/tmp/class_log2.txt', 'w').close()

from apps.tally import services
orig_cls = services.customer_ledger_classification
def patched_cls(ledger):
    with open('/tmp/class_log2.txt', 'a') as f:
        f.write(f"CALL pk={ledger.pk} name={ledger.name!r} group_path={ledger.group_path!r}\n")
    return orig_cls(ledger)
services.customer_ledger_classification = patched_cls

# Now run exact test setup
from apps.business.models import Brand
from apps.agents.models import Agent
from apps.customers.models import Customer
from apps.tally.models import TallyCompanyConnection, TallyAgent, TallyLedger, TallyVoucherType
from apps.tally.services import _outbound_invoice_snapshot, invoice_validation_errors
from apps.orders.models import Order, DispatchInvoice
from decimal import Decimal
from django.utils import timezone

company = Brand.objects.create(name="Company A", phone="1", email="a@example.com", address_line1="A")
agent_user = User.objects.create_user(username="agent-a", email="agent-a@example.com", password="pass1234", role="AGENT", brand=company)
agent = Agent.objects.create(user=agent_user, contact="111")
customer = Customer.objects.create(name="Existing Customer", contact="333", agent=agent)
conn = TallyCompanyConnection.objects.create(company=company, external_id="Tally-A", name="Tally A", status="CONNECTED")
ta = TallyAgent.objects.create(connection=conn, name="Agent A")
ta.set_registration_key("reg-key-a")
ta.save()

customer.state = "Maharashtra"
customer.state_code = "27"
customer.gst = "27ABCDE1234F1Z5"
customer.gst_registration_type = "REGULAR"
customer.save()

conn.accounting_config = {"voucher_type": "Sales", "sales_ledger": "Sales",
    "voucher_mode": "INVENTORY", "invoice_representation": "INVENTORY",
    "unit": "pcs", "supplier_state": "Maharashtra",
    "supplier_state_code": "27", "supplier_gstin": "27ABCDE1234F1Z5",
    "tax_ledgers": [
        {"ledger": "Output CGST", "rate": "2.5", "kind": "CGST"},
        {"ledger": "Output SGST", "rate": "2.5", "kind": "SGST"}]}
conn.verified_company_identifier = conn.external_id
conn.save()

ledger_row = TallyLedger.objects.create(company=company, connection=conn,
    external_id="party", name="Customer", customer=customer, is_customer=True,
    group_path="Sundry Debtors")

order = Order.objects.create(customer=customer, agent=agent, status="DISPATCHED")
invoice = DispatchInvoice.objects.create(original_order=order, dispatch_order=order, customer=customer,
    invoice_number="INV-A", sequence=1, subtotal=Decimal("55380"), tax=Decimal("2769"), total=Decimal("58149"),
    review_status="APPROVED", dispatched_at=timezone.now(),
    item_snapshot=[{"item_price": str(r), "quantity": q, "piece_count": "1", "tax": "0",
                   "stock_mapping_status": "VERIFIED", "verified_tally_stock_identity": "JS",
                   "stock_item_description": "JS", "hsn": "62052000", "unit": "pcs"}
                  for r, q in [(330, 9), (340, 80), (350, 53), (360, 9), (380, 9)]])

snap = _outbound_invoice_snapshot(invoice, conn, ledger_row)
errs = invoice_validation_errors(snap)
print(f"errors={errs!r}")

with open('/tmp/class_log2.txt', 'r') as f:
    print("\n=== LOG ===")
    for line in f:
        print(line.rstrip())