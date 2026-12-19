import os, django, json
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
django.setup()

from django.conf import settings
from apps.business.models import Brand
from apps.tally.models import TallyCompanyConnection, TallyLedger, TallyLedgerGroup, TallyStockMasterConfiguration, TallyVoucherType, TallyUnitOfMeasure, TallyStockMaster
from apps.customers.models import Customer
from apps.orders.models import Order
from apps.items.models import Item
from apps.tally.services import accounting_config_readiness, invoice_readiness
from apps.tally import gst

lines = []
def W(s=''):
    lines.append(s)

W('# Phase 4C.1 — Invoice Readiness Audit')
W('**Date:** 2026-11-08')
W('**Scope:** Company 1 (XL APPARALS), Connection 2 (Stock_flow)')
W('')

# --- Companies ---
W('## 1. Environment Identity')
W('')
W('| ID | Name |')
for b in Brand.objects.all():
    W(f'| {b.id} | {b.name} |')
W('')

# --- Connections ---
conns = list(TallyCompanyConnection.objects.filter(company_id=1))
W('### Connections')
W('')
W('| ID | External ID | Name | Status | Config | AutoInvoice | VerifiedID |')
W('|---|---|---|---|---|---|---|')
for c in conns:
    cfg_keys = list((c.accounting_config or {}).keys()) if c.accounting_config else []
    W(f'| {c.id} | {c.external_id} | {c.name} | {c.status} | {cfg_keys} | {c.auto_invoice_sync_enabled} | {c.verified_company_identifier} |')
W('')

if conns:
    conn2 = TallyCompanyConnection.objects.get(pk=2)
    cfg = conn2.accounting_config or {}
    W('### Accounting Config for Connection 2')
    for k,v in sorted(cfg.items()):
        W(f'- {k}: {v}')
else:
    W('❌ NO CONNECTION FOUND!')
W('')

# --- Write gates ---
W('## 2. Write Gate Status')
W('')
gates = [
    ('TALLY_OUTBOUND_WRITES_ENABLED', getattr(settings, 'TALLY_OUTBOUND_WRITES_ENABLED', 'NOT_SET')),
    ('TALLY_LEDGER_WRITES_ENABLED', getattr(settings, 'TALLY_LEDGER_WRITES_ENABLED', 'NOT_SET')),
    ('TALLY_INVOICE_WRITES_ENABLED', getattr(settings, 'TALLY_INVOICE_WRITES_ENABLED', 'NOT_SET')),
    ('TALLY_TEST_IMPORT_ENABLED', getattr(settings, 'TALLY_TEST_IMPORT_ENABLED', 'NOT_SET')),
]
W('| Gate | Value |')
W('|------|-------|')
for k, v in gates:
    status = 'OFF ✅' if v == False else str(v)
    W(f'| {k} | {status} |')
W('')

# --- Ledgers ---
W('## 3. Ledgers (connection 2)')
W('')
total_ledgers = TallyLedger.objects.filter(connection_id=2).count()
sales_ledger = TallyLedger.objects.filter(connection_id=2, is_customer=False).count()
cust_ledger = TallyLedger.objects.filter(connection_id=2, is_customer=True).count()
gst_ledger = TallyLedger.objects.filter(connection_id=2).exclude(gstin='').exclude(gstin__isnull=True).count()
W(f'- Total ledgers: {total_ledgers}')
W(f'- Sales/Income ledgers (non-customer): {sales_ledger}')
W(f'- Customer ledgers: {cust_ledger}')
W(f'- GST ledgers (with gstin): {gst_ledger}')
W('')
W('GST ledger names:')
for l in TallyLedger.objects.filter(connection_id=2).exclude(gstin='').exclude(gstin__isnull=True).order_by('name')[:20]:
    W(f'  {l.name} (external: {l.external_id}, gstin: {l.gstin})')
W('')

# --- Voucher types ---
W('## 4. Imported Voucher Types')
W('')
vt_list = list(TallyVoucherType.objects.filter(connection_id=2).values_list('pk','name','is_inventory_voucher','numbering_method'))
W(f'Total voucher types: {len(vt_list)}')
W('')
W('| PK | Name | Inventory? | Numbering Method |')
W('|----|------|------------|------------------|')
for r in vt_list:
    W(f'| {r[0]} | {r[1]} | {r[2]} | {r[3]} |')
W('')

# --- Units ---
W('## 5. Units of Measure')
W('')
units = list(TallyUnitOfMeasure.objects.filter(connection_id=2).values_list('pk','name','formal_name')[:20])
W(f'Total units: {TallyUnitOfMeasure.objects.filter(connection_id=2).count()}')
for u in units:
    W(f'  {u[0]}: {u[1]} ({u[2]})')
W('')

# --- Stock masters ---
W('## 6. Tally Stock Masters & Mappings')
W('')
total_masters = TallyStockMaster.objects.filter(connection_id=2).count()
hsn_missing = TallyStockMaster.objects.filter(connection_id=2, hsn='').count()
unit_missing = TallyStockMaster.objects.filter(connection_id=2, unit='').count()
W(f'- Total TallyStockMaster: {total_masters}')
W(f'- Missing HSN: {hsn_missing}')
W(f'- Missing Unit: {unit_missing}')
W('')

# --- Mapped items ---
W('### Items with Tally stock master linkage')
W('')
mapped_count = Item.objects.filter(tally_stock_configurations__connection_id=2).distinct().count()
W(f'Total mapped items (conn 2): {mapped_count}')
for m in Item.objects.filter(tally_stock_configurations__connection_id=2).distinct().values_list('pk','name')[:10]:
    W(f'  Item {m[0]} "{m[1]}"')
W('')

# --- Customers ---
W('## 7. Customer GST State Summary (company 1, conn 2)')
W('')
custs = list(Customer.objects.filter(company_id=1, source='TALLY', tally_ledger__connection_id=2).values_list('pk','name','state','state_code','place_of_supply','place_of_supply_code','gst_registration_type','gst'))
total_c = len(custs)
valid_state = sum(1 for c in custs if c[2] and gst.STATE_NAMES.get(c[2]))
missing_state = total_c - valid_state
W(f'| Metric | Count |')
W(f'|--------|-------|')
W(f'| Total TALLY customers | {total_c} |')
W(f'| Valid GST state | {valid_state} |')
W(f'| Missing/invalid GST state | {missing_state} |')
W('')
W('Customer with invalid state:')
for c in custs:
    if not (c[2] and gst.STATE_NAMES.get(c[2])):
        W(f'  #{c[0]} ({c[1]}): state="{c[2]}" code="{c[3]}" pos="{c[4]}" gstin={c[7][:8]}...')
W('')

# --- Orders ---
W('## 8. Orders (company 1 customers)')
W('')
orders = list(Order.objects.filter(customer__company_id=1).select_related('customer').values_list('pk','id','status','customer_id','created_at').order_by('-pk')[:15])
W(f'Total orders: {Order.objects.filter(customer__company_id=1).count()}')
W('')
W('| Order ID | Status | Customer | Created |')
W('|----------|--------|----------|---------|')
for o in orders:
    created = o[4].strftime('%Y-%m-%d') if o[4] else 'N/A'
    W(f'| {o[1]} | {o[2]} | {o[3]} | {created} |')
W('')

# --- Select test order ---
test_order = None
for o in Order.objects.filter(customer__company_id=1).prefetch_related('items__item').order_by('-pk')[:20]:
    if o.items.exists():
        test_order = o
        break

if test_order:
    W('### Selected test order')
    W(f'**Order ID:** {test_order.pk}')
    W(f'**Status:** {test_order.status}')
    cust = test_order.customer
    W(f'**Customer:** {cust.pk} | name={cust.name} | state={cust.state} | pos_code={cust.place_of_supply_code} | gst_reg={cust.gst_registration_type}')
    W('')
    W('#### Items')
    W('| Item | Name | Qty | Price | Line Total | HSN | UOM |')
    W('|------|------|-----|-------|------------|-----|-----|')
    for oi in test_order.items.all().select_related('item'):
        itm = oi.item if oi.item else None
        if itm:
            line_total = oi.item_price * oi.quantity
            W(f'| {oi.item_id} | {itm.name} | {oi.quantity} | {oi.item_price} | {line_total} | - | - |')
else:
    W('⚠️ No suitable test order found.')
W('')

# --- Accounting config readiness ---
W('## 9. Accounting Configuration Readiness Diagnostics')
W('')
conn2 = TallyCompanyConnection.objects.get(pk=2)
try:
    r_acct = accounting_config_readiness(conn2, conn2.accounting_config or {})
    out_acct = json.dumps(r_acct, default=str, indent=2)
except Exception as e:
    import traceback; out_acct = f'ERROR: {e}\n{traceback.format_exc()}'
W(out_acct)
W('')

# --- Invoice readiness ---
W('## 10. Invoice Readiness Diagnostics')
W('')
if test_order:
    try:
        r_inv = invoice_readiness(test_order, conn2)
        out_inv = json.dumps(r_inv, default=str, indent=2)
    except Exception as e:
        import traceback; out_inv = f'ERROR: {e}\n{traceback.format_exc()}'
else:
    out_inv = 'No suitable test order found.'
W(out_inv)
W('')

# --- Job counts ---
from apps.tally.models import TallySyncRun, TallyInvoiceSyncJob, TallyLedgerSyncJob
W('## 11. Job Counts')
W('')
W(f'- TallySyncRun: {TallySyncRun.objects.count()}')
W(f'- TallyInvoiceSyncJob: {TallyInvoiceSyncJob.objects.count()}')
W(f'- TallyLedgerSyncJob: {TallyLedgerSyncJob.objects.count()}')
W('')

with open('/app/audit_output.txt','w',encoding='utf-8') as f:
    f.write('\n'.join(lines))
print('DONE')