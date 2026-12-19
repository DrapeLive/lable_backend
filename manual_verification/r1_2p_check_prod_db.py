"""Check production DB state for Stock_flow connection."""
import os, django
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
django.setup()

from apps.tally.models import (
    TallyCompanyConnection, TallyLedger, TallyLedgerGroup,
    TallyVoucherType, TallyStockMaster, TallyGstRegistration,
)

print("=== CONNECTIONS ===")
for c in TallyCompanyConnection.objects.all():
    cfg = c.accounting_config or {}
    print(f"  id={c.id} name={c.name!r} ext={c.external_id!r} status={c.status!r}")
    print(f"    verified_id={repr((c.verified_company_identifier or '')[:50])}")
    print(f"    config_state={c.accounting_config_state!r}")
    print(f"    config_keys={list(cfg.keys()) if cfg else 'EMPTY'}")
    if cfg:
        print(f"    sales_ledger={cfg.get('sales_ledger')!r} voucher_type={cfg.get('voucher_type')!r}")
        print(f"    supplier_gstin={cfg.get('supplier_gstin')!r} supplier_state={cfg.get('supplier_state')!r}")
        print(f"    representation={cfg.get('invoice_representation')!r} tally_stock_deduction={cfg.get('tally_stock_deduction_allowed')}")
        print(f"    accounting_voucher_verified={cfg.get('accounting_voucher_verified')}")

print("\n=== STOCK MASTERS ===")
for sm in TallyStockMaster.objects.select_related("connection").all():
    print(f"  id={sm.id} conn={sm.connection_id} name={sm.name!r} hsn={sm.hsn!r} unit={sm.unit!r} src={sm.hsn_source!r}")

print("\n=== LEDGER COUNTS ===")
for c in TallyCompanyConnection.objects.all():
    lc = TallyLedger.objects.filter(connection=c).count()
    vc = TallyVoucherType.objects.filter(connection=c).count()
    print(f"  conn={c.id}({c.name}): {lc} ledgers, {vc} voucher types")

print("\n=== GST REGISTRATIONS ===")
for gr in TallyGstRegistration.objects.all():
    print(f"  gstin={gr.gstin!r} state={gr.state!r} state_code={gr.state_code!r} type={gr.registration_type!r} status={gr.status!r}")
