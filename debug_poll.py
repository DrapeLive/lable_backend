"""Debug script for test_sync_audit failures."""
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings_local_test")
import django
django.setup()

from django.test import Client, override_settings
from django.contrib.auth import get_user_model
from apps.tally.models import (TallyConnectorApiKey, TallyCompanyConnection,
    TallyLedger, TallyVoucherType, TallyInvoiceSyncJob, TallyLedgerGroup)
from apps.business.models import Brand, Agent
from apps.customers.models import Customer
from apps.orders.models import Order, DispatchInvoice
from apps.tally.services import enqueue_dispatch_invoice, _outbound_invoice_snapshot, invoice_validation_errors
from django.utils import timezone
from decimal import Decimal

# Clean up existing data
Customer.objects.filter(name__startswith="Cx_").delete()
DispatchInvoice.objects.filter(invoice_number__startswith="INV-DBG").delete()
Order.objects.filter(customer__name__startswith="Cx_").delete()
TallyLedger.objects.filter(company_id=1).filter(external_id__endswith="_dbg").delete()
TallyVoucherType.objects.filter(company_id=1).filter(external_id__endswith="_dbg").delete()

User = get_user_model()
company = Brand.objects.first()
connection = TallyCompanyConnection.objects.filter(company=company).first()
agent_user = User.objects.filter(role='AGENT').order_by('id').first()
if agent_user is None:
    agent_user = User.objects.create_user(username='agnt_dbg', email='d@e.com', password='pass1234', role='AGENT', brand=company)
    Agent.objects.create(user=agent_user, contact='111')
agent = agent_user.agent if hasattr(agent_user, 'agent') else Agent.objects.filter(user=agent_user).first()

customer = Customer.objects.create(name='Cx_debug', agent=agent, state='Maharashtra', state_code='27', gst='27ABCDE1234F1Z5', gst_registration_type='REGULAR')

ledger_row = TallyLedger.objects.create(company=company, connection=connection, external_id='party_dbg', name='Customer', customer=customer, is_customer=True, group_path='Sundry Debtors')
print(f"Created ledger pk={ledger_row.pk}, is_customer={ledger_row.is_customer}, customer_id={ledger_row.customer_id}, group_path={repr(ledger_row.group_path)}, parent_group_id={ledger_row.parent_group_id}")

groups = list(TallyLedgerGroup.objects.filter(connection=connection).values_list('pk','path'))
print(f"Groups for connection: {groups}")

sales_ledger_row = TallyLedger.objects.create(company=company, connection=connection, external_id='sales_dbg', name='Sales', group_path='Primary -> Sales Accounts')
vt = TallyVoucherType.objects.create(company=company, connection=connection, external_id='vt-sales-debug', name='Sales', is_inventory_voucher=True, numbering_method='Automatic')
connection.accounting_config = {"voucher_type": "Sales", "sales_ledger": "Sales", "voucher_mode": "INVENTORY", "invoice_representation": "INVENTORY", "unit": "pcs", "supplier_state": "Maharashtra", "supplier_state_code": "27", "supplier_gstin": "27ABCDE1234F1Z5", "tax_ledgers": [{"ledger": "Output CGST", "rate": "2.5", "kind": "CGST"}, {"ledger": "Output SGST", "rate": "2.5", "kind": "SGST"}]}
connection.verified_company_identifier = connection.external_id
connection.save()

order = Order.objects.create(customer=customer, agent=agent, status='DISPATCHED')
invoice = DispatchInvoice.objects.create(original_order=order, dispatch_order=order, customer=customer, invoice_number='INV-DBG', sequence=1, subtotal=Decimal('55380'), tax=Decimal('2769'), total=Decimal('58149'), review_status='APPROVED', dispatched_at=timezone.now(), item_snapshot=[{"item_price":str(r), "quantity":q, "piece_count":1, "tax":"0", "stock_mapping_status":"VERIFIED", "verified_tally_stock_identity":"JS", "stock_item_description":"JS", "hsn":"62052000", "unit":"pcs"} for r,q in [(330,9),(340,80)]])

print(f"Invoice pk={invoice.pk}, review_status={invoice.review_status}, customer.tally_ledger_id={invoice.customer.tally_ledger_id}")
admin = User.objects.filter(role='ADMIN').order_by('id').first()

snap = _outbound_invoice_snapshot(invoice, connection, ledger_row)
print(f"Snapshot keys: {list(snap.keys())}")
print(f"  ledger_id: {snap.get('ledger_id')}")
print(f"  rule_diagnostics: {snap.get('rule_diagnostics')}")
errs = invoice_validation_errors(snap)
print(f"validation_errors: {errs}")

job = enqueue_dispatch_invoice(invoice, admin, 'MANUAL')
print(f"Enqueued job pk={job.pk}, status={job.status}, type={job.job_type}")

api_key = TallyConnectorApiKey(company=company, name='test_poll')
raw_key = api_key.issue_key()
api_key.save()
print(f"API key prefix={api_key.key_prefix}, raw[:20]={raw_key[:20]}")

client = Client()
client.credentials(HTTP_AUTHORIZATION=f'Bearer {raw_key}')
with override_settings(TALLY_OUTBOUND_WRITES_ENABLED=False):
    poll = client.get('/api/tally/connector/invoice-sync/', {'tally_company_identifier': connection.external_id})
    print(f"Poll status={poll.status_code}, data={poll.data}")
