"""Debug: examine why customer_ledger_classification returns unverified."""
import os
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings")
import django
django.setup()

from django.test.utils import override_settings
from apps.tally.tests import TallyTestBase
from apps.tally.services import _outbound_invoice_snapshot, invoice_validation_errors, customer_ledger_classification
from apps.orders.models import Order, DispatchInvoice
from django.utils import timezone
from decimal import Decimal
from django.db.models import Q

class DebugCase(TallyTestBase):
    def run_test(self):
        # First, run base setUp
        TallyTestBase.setUp(self)
        # Then apply the exact setUp from test_sync_audit
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.gst = "27ABCDE1234F1Z5"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.save()
        self.connection.accounting_config = {"voucher_type": "Sales", "sales_ledger": "Sales",
            "voucher_mode": "INVENTORY", "invoice_representation": "INVENTORY",
            "unit": "pcs", "supplier_state": "Maharashtra",
            "supplier_state_code": "27", "supplier_gstin": "27ABCDE1234F1Z5",
            "tax_ledgers": [
                {"ledger": "Output CGST", "rate": "2.5", "kind": "CGST"},
                {"ledger": "Output SGST", "rate": "2.5", "kind": "SGST"}]}
        self.connection.verified_company_identifier = self.connection.external_id
        self.connection.save()
        from apps.tally.models import TallyLedger, TallyVoucherType
        self.ledger_row = TallyLedger.objects.create(company=self.company, connection=self.connection,
            external_id="party_dbg", name="Customer", customer=self.customer, is_customer=True,
            group_path="Sundry Debtors")
        self.sales_ledger_row = TallyLedger.objects.create(company=self.company, connection=self.connection,
            external_id="sales_dbg", name="Sales", group_path="Primary -> Sales Accounts")
        TallyVoucherType.objects.create(company=self.company, connection=self.connection,
            external_id="vt-sales-debug", name="Sales", is_inventory_voucher=True, numbering_method="Automatic")

        order = Order.objects.create(customer=self.customer, agent=self.agent, status="DISPATCHED")
        invoice = DispatchInvoice.objects.create(original_order=order, dispatch_order=order, customer=self.customer,
            invoice_number="INV-A", sequence=1, subtotal=Decimal("55380"), tax=Decimal("2769"), total=Decimal("58149"),
            review_status="APPROVED", dispatched_at=timezone.now(), item_snapshot=[
                {"item_price": str(r), "quantity": q, "piece_count": 1, "tax": "0",
                 "stock_mapping_status": "VERIFIED", "verified_tally_stock_identity": "Junior Shirt - Size 20 x 36",
                 "stock_item_description": "Junior Shirt - Size 20 x 36", "hsn": "62052000", "unit": "pcs"}
                for r, q in [(330, 9), (340, 80), (350, 53), (360, 9), (380, 9)]])

        print(f"Invoice pk={invoice.pk}")
        print(f"Customer pk={self.customer.pk}, tally_ledger_id={self.customer.tally_ledger_id}")
        print(f"Ledger_row pk={self.ledger_row.pk}, is_customer={self.ledger_row.is_customer}, customer_id={self.ledger_row.customer_id}")
        print(f"Ledger_row group_path={repr(self.ledger_row.group_path)}, parent_group={self.ledger_row.parent_group}")

        # Show all ledgers matching this connection + customer
        matches = list(TallyLedger.objects.filter(connection=self.connection).filter(
            Q(pk=invoice.customer.tally_ledger_id) | Q(customer=invoice.customer)))
        print(f"Matching ledgers ({len(matches)}): {[(m.pk, m.name, repr(m.group_path), m.is_customer, m.parent_group_id) for m in matches]}")
        
        # Check the classification of each match
        for m in matches:
            cls = customer_ledger_classification(m)
            print(f"  Ledger pk={m.pk}: classification={cls}, group_path={repr(m.group_path)}, parent={m.parent_group_id}")

        snap = _outbound_invoice_snapshot(invoice, self.connection, self.ledger_row)
        print(f"Snapshot ledger_id: {snap.get('ledger_id')}")
        print(f"Snapshot rule_diagnostics: {snap.get('rule_diagnostics')}")
        errs = invoice_validation_errors(snap)
        print(f"Validation errors: {errs}")

with override_settings(TALLY_OUTBOUND_WRITES_ENABLED=False):
    t = DebugCase('run_test')
    t.run_test()
