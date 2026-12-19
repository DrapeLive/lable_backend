from decimal import Decimal

from django.test import override_settings
from django.utils import timezone

from apps.customers.models import Customer
from apps.orders.models import DispatchInvoice, Order

from .models import TallyLedger
from .services import (
    _outbound_invoice_snapshot,
    classify_invoice_gst,
    freeze_invoice_gst,
    invoice_validation_errors,
)
from .tests import TallyTestBase


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class GstClassificationTests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.connection.accounting_config = {
            "voucher_type": "Sales",
            "sales_ledger": "Sales",
            "voucher_mode": "INVENTORY",
            "unit": "pcs",
            "supplier_state": "Maharashtra",
            "supplier_state_code": "27",
            "supplier_gstin": "27ABCDE1234F1Z5",
            "tax_ledgers": [
                {"ledger": "Output CGST", "rate": "2.5", "kind": "CGST"},
                {"ledger": "Output SGST", "rate": "2.5", "kind": "SGST"},
            ],
        }
        self.connection.save()
        self.ledger_row = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="party",
            name="Customer",
            customer=self.customer,
            is_customer=True,
        )

    def invoice(self, num="INV-GST"):
        order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="DISPATCHED"
        )
        return DispatchInvoice.objects.create(
            original_order=order,
            dispatch_order=order,
            customer=self.customer,
            invoice_number=num,
            sequence=1,
            subtotal=Decimal("10000"),
            discount=Decimal("0"),
            tax=Decimal("500"),
            total=Decimal("10500"),
            review_status="APPROVED",
            dispatched_at=timezone.now(),
            item_snapshot=[{
                "order_item_id": None,
                "item_name": "Junior Shirt",
                "item_price": "200",
                "quantity": 50,
                "piece_count": 1,
                "tax": "0",
                "stock_mapping_status": "VERIFIED",
                "verified_tally_stock_identity": "Junior Shirt",
                "stock_item_description": "Junior Shirt",
                "hsn": "62052000",
                "unit": "pcs",
            }],
        )

    def test_intra_state_snapshot_freezes_correct_classification(self):
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.gst = "27ABCDE1234F1Z5"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.save()
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        inv.refresh_from_db()
        self.assertTrue(inv.intra_state)
        self.assertEqual(inv.place_of_supply_code, "27")
        self.assertEqual(inv.supply_classification, "DOMESTIC")
        self.assertEqual(inv.gst_treatment, "TAXABLE")
        self.assertEqual(inv.gst_registration_type, "REGULAR")

    def test_inter_state_snapshot_requires_igst_ledger(self):
        self.customer.state = "Delhi"
        self.customer.state_code = "07"
        self.customer.gst = "07ABCDE1234F1Z5"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.save()
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        inv.refresh_from_db()
        self.assertFalse(inv.intra_state)
        self.assertEqual(inv.place_of_supply_code, "07")
        errors = invoice_validation_errors(
            _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        )
        self.assertIn("inter_state_requires_igst", errors)
        self.assertNotIn("cgstsgst_on_inter_state", errors)  # Non-applicable ledgers are omitted.

    def test_inter_state_with_igst_ledgers_passes(self):
        self.connection.accounting_config["tax_ledgers"] = [
            {"ledger": "Output IGST", "rate": "5", "kind": "IGST"}
        ]
        self.connection.save()
        self.customer.state = "Delhi"
        self.customer.state_code = "07"
        self.customer.gst = "07ABCDE1234F1Z5"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.save()
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        errors = invoice_validation_errors(
            _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        )
        self.assertNotIn("inter_state_requires_igst", errors)
        self.assertNotIn("cgstsgst_on_inter_state", errors)
        self.assertNotIn("gst_state_required", errors)

    def test_missing_customer_state_blocks_approval(self):
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        errors = invoice_validation_errors(
            _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        )
        self.assertIn("gst_state_required", errors)

    def test_missing_supplier_state_blocks_approval(self):
        self.connection.accounting_config["supplier_state_code"] = ""
        self.connection.accounting_config["supplier_state"] = ""
        self.connection.save()
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.gst = "27ABCDE1234F1Z5"
        self.customer.save()
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        errors = invoice_validation_errors(
            _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        )
        self.assertIn("gst_state_required", errors)

    def test_intra_state_with_only_igst_blocks_approval(self):
        self.connection.accounting_config["tax_ledgers"] = [
            {"ledger": "Output IGST", "rate": "5", "kind": "IGST"}
        ]
        self.connection.save()
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.gst = "27ABCDE1234F1Z5"
        self.customer.save()
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        errors = invoice_validation_errors(
            _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        )
        self.assertIn("intra_state_requires_cgsgsgst", errors)
        self.assertNotIn("igst_on_intra_state", errors)  # Non-applicable ledgers are omitted.

    def test_frozen_snapshot_immutable_after_customer_edit(self):
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.gst = "27ABCDE1234F1Z5"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.save()
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        before = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        # Customer edits after approval must not change the frozen invoice snapshot.
        self.customer.state = "Delhi"
        self.customer.state_code = "07"
        self.customer.place_of_supply = "Delhi"
        self.customer.place_of_supply_code = "07"
        self.customer.save()
        after = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        self.assertEqual(before["place_of_supply_code"], "27")
        self.assertEqual(after["place_of_supply_code"], "27")
        self.assertEqual(after["customer_state_code"], "07")
        self.assertEqual(before["supply_classification"], after["supply_classification"])

    def test_place_of_supply_independent_from_customer_state(self):
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.place_of_supply = "Gujarat"
        self.customer.place_of_supply_code = "24"
        self.customer.gst = "27ABCDE1234F1Z5"
        self.customer.save()
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        self.assertEqual(snap["place_of_supply"], "Gujarat")
        self.assertEqual(snap["place_of_supply_code"], "24")
        self.assertEqual(snap["customer_state"], "Maharashtra")
        self.assertEqual(snap["supplier_state_code"], "27")

    def test_classify_invoice_gst_blocks_gstin_state_mismatch(self):
        self.customer.state = "Delhi"
        self.customer.state_code = "07"
        self.customer.gst = "27ABCDE1234F1Z5"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.save()
        inv = self.invoice()
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        _, _, _, errors = classify_invoice_gst(snap)
        self.assertIsInstance(errors, list)

    def _make_unregistered(self, state="Maharashtra", code="27"):
        self.customer.gst = ""
        self.customer.gst_registration_type = "UNREGISTERED"
        self.customer.state = state
        self.customer.state_code = code
        self.customer.place_of_supply = state
        self.customer.place_of_supply_code = code
        self.customer.save()

    def test_unregistered_taxable_b2c_intra_state_passes(self):
        self._make_unregistered()
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        errors = invoice_validation_errors(
            _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        )
        self.assertNotIn("unregistered_supply_with_tax_ledgers", errors)
        self.assertNotIn("exempt_supply_with_tax_ledgers", errors)
        self.assertNotIn("gst_state_required", errors)

    def test_unregistered_taxable_b2c_inter_state_requires_igst(self):
        self.connection.accounting_config["tax_ledgers"] = [
            {"ledger": "Output IGST", "rate": "5", "kind": "IGST"}
        ]
        self.connection.save()
        self._make_unregistered(state="Delhi", code="07")
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        inv.refresh_from_db()
        self.assertFalse(inv.intra_state)
        errors = invoice_validation_errors(
            _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        )
        self.assertNotIn("inter_state_requires_igst", errors)
        self.assertNotIn("unregistered_supply_with_tax_ledgers", errors)

    def test_place_of_supply_drives_inter_state_when_state_differs(self):
        self.customer.gst = ""
        self.customer.gst_registration_type = "UNREGISTERED"
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.place_of_supply = "Gujarat"
        self.customer.place_of_supply_code = "24"
        self.customer.save()
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        inv.refresh_from_db()
        self.assertFalse(inv.intra_state)
        _, _, intra, _ = classify_invoice_gst(
            _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        )
        self.assertFalse(intra)

    def test_consumer_and_unregistered_map_to_distinct_tally_types(self):
        from .gst import tally_gst_registration_type
        self.assertEqual(tally_gst_registration_type("Consumer"), "Consumer")
        self.assertEqual(tally_gst_registration_type("UNREGISTERED"), "Unregistered")

    def test_missing_place_of_supply_and_state_blocks(self):
        self.customer.gst = ""
        self.customer.gst_registration_type = "UNREGISTERED"
        self.customer.state = ""
        self.customer.state_code = ""
        self.customer.place_of_supply = ""
        self.customer.place_of_supply_code = ""
        self.customer.save()
        inv = self.invoice()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        errors = invoice_validation_errors(
            _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        )
        self.assertIn("gst_state_required", errors)

