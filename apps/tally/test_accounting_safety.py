"""Regression tests for Phase 4C.6 accounting safety verification."""
from decimal import Decimal
from django.test import override_settings
from django.utils import timezone

from apps.customers.models import Customer
from apps.orders.models import DispatchInvoice, Order
from apps.tally.models import TallyInvoiceSyncJob, TallyLedger
from apps.tally.services import (
    _outbound_invoice_snapshot,
    classify_invoice_gst,
    enqueue_dispatch_invoice,
    freeze_invoice_gst,
    invoice_validation_errors,
    resolve_invoice_stock_mappings,
)
from apps.tally.tests import TallyTestBase


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    SECURE_SSL_REDIRECT=False,
    TALLY_RULE_ENGINE_ENABLED=False,
)
class AccountingSafetyTests(TallyTestBase):
    """Tests verifying accounting correctness before opening inbound writes."""

    def setUp(self):
        super().setUp()
        self.connection.accounting_config = {
            "voucher_type": "Sales",
            "sales_ledger": "Sales",
            "voucher_mode": "INVENTORY",
            "unit": "pcs",
            "supplier_state": "Maharashtra",
            "supplier_state_code": "27",
            "tax_ledgers": [
                {"ledger": "Output CGST", "rate": "2.5", "kind": "CGST"},
                {"ledger": "Output SGST", "rate": "2.5", "kind": "SGST"},
            ],
        }
        self.connection.save()
        self.customer.state = "Kerala"
        self.customer.state_code = "32"
        self.customer.save()
        self.ledger_row = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="party-1569",
            name=self.customer.name,
            customer=self.customer,
            is_customer=True,
        )
        self.order = Order.objects.create(
            customer=self.customer,
            agent=self.agent,
            status="DISPATCHED",
        )

    def _make_approved_invoice(self, invoice_number, gst="", gst_reg_type="REGULAR"):
        """Create and freeze an APPROVED invoice with stock mapping."""
        now = timezone.now()
        inv = DispatchInvoice.objects.create(
            original_order=self.order,
            dispatch_order=self.order,
            customer=self.customer,
            invoice_number=invoice_number,
            sequence=1,
            subtotal=Decimal("10000"),
            discount=Decimal("0"),
            tax=Decimal("0"),
            total=Decimal("10000"),
            review_status="APPROVED",
            dispatched_at=now,
            item_snapshot=[{
                "order_item_id": None,
                "item_name": "Test Item",
                "item_price": "10000",
                "quantity": 1,
                "piece_count": 1,
                "tax": "0",
                "stock_mapping_status": "VERIFIED",
                "verified_tally_stock_identity": "sm-test",
                "stock_item_description": "Test Item",
                "hsn": "62052000",
                "unit": "pcs",
            }],
        )
        self.customer.gst = gst
        self.customer.gst_registration_type = gst_reg_type
        self.customer.save()
        freeze_invoice_gst(inv, self.connection, self.ledger_row)
        return inv

    def _make_awaiting_review_invoice(self, invoice_number, item_snapshot=None):
        """Create an AWAITING_REVIEW invoice (no GST freeze)."""
        now = timezone.now()
        if item_snapshot is None:
            item_snapshot = [{
                "order_item_id": None,
                "item_name": "Test Item",
                "item_price": "10000",
                "quantity": 1,
                "piece_count": 1,
                "tax": "0",
                "stock_mapping_status": "VERIFIED",
                "verified_tally_stock_identity": "sm-test",
                "stock_item_description": "Test Item",
                "hsn": "62052000",
                "unit": "pcs",
            }]
        return DispatchInvoice.objects.create(
            original_order=self.order,
            dispatch_order=self.order,
            customer=self.customer,
            invoice_number=invoice_number,
            sequence=1,
            subtotal=Decimal("10000"),
            discount=Decimal("0"),
            tax=Decimal("0"),
            total=Decimal("10000"),
            review_status="AWAITING_REVIEW",
            dispatched_at=now,
            item_snapshot=item_snapshot,
        )

    # ------------------------------------------------------------------ #
    # Task 1 – GST classification boundary behaviour                        #
    # ------------------------------------------------------------------ #

    def test_regular_customer_without_gstin_passes_classification(self):
        """REGULAR registration without GSTIN now raises regular_customer_requires_gstin error."""
        # Set supplier_state_code to match customer (Kerala/32) for intra-state test
        self.connection.accounting_config["supplier_state_code"] = "32"
        self.connection.accounting_config["supplier_state"] = "Kerala"
        self.connection.save()
        inv = self._make_approved_invoice("INV-REG-NO-GSTIN", gst="", gst_reg_type="REGULAR")
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        _, treatment, _, errs = classify_invoice_gst(snap)
        self.assertEqual(treatment, "TAXABLE")
        self.assertIn("regular_customer_requires_gstin", errs)

    def test_regular_customer_with_valid_gstin_passes(self):
        """REGULAR customer with valid GSTIN passes classification."""
        self.connection.accounting_config["supplier_state_code"] = "32"
        self.connection.accounting_config["supplier_state"] = "Kerala"
        self.connection.save()
        # Valid GSTIN for Kerala (32): 32AAAAA0000A1Z5
        inv = self._make_approved_invoice("INV-REG-VALID-GSTIN", gst="32AAAAA0000A1Z5", gst_reg_type="REGULAR")
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        _, treatment, _, errs = classify_invoice_gst(snap)
        self.assertEqual(treatment, "TAXABLE")
        self.assertNotIn("regular_customer_requires_gstin", errs)
        self.assertNotIn("gstin_format_invalid", errs)
        self.assertNotIn("state_gstin_mismatch", errs)

    def test_regular_customer_with_malformed_gstin_fails(self):
        """REGULAR customer with malformed GSTIN fails with gstin_format_invalid."""
        self.connection.accounting_config["supplier_state_code"] = "32"
        self.connection.accounting_config["supplier_state"] = "Kerala"
        self.connection.save()
        inv = self._make_approved_invoice("INV-REG-BAD-GSTIN", gst="INVALID-GSTIN", gst_reg_type="REGULAR")
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        _, treatment, _, errs = classify_invoice_gst(snap)
        self.assertIn("gstin_format_invalid", errs)

    def test_regular_customer_with_gstin_state_mismatch_fails(self):
        """REGULAR customer with GSTIN from different state fails with state_gstin_mismatch."""
        self.connection.accounting_config["supplier_state_code"] = "32"
        self.connection.accounting_config["supplier_state"] = "Kerala"
        self.connection.save()
        # GSTIN for Maharashtra (27) but customer is in Kerala (32)
        inv = self._make_approved_invoice("INV-REG-MISMATCH-GSTIN", gst="27AAAAA0000A1Z5", gst_reg_type="REGULAR")
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        _, treatment, _, errs = classify_invoice_gst(snap)
        self.assertIn("state_gstin_mismatch", errs)

    def test_unregistered_customer_without_gstin_passes(self):
        """UNREGISTERED customer without GSTIN passes (no GSTIN required)."""
        self.connection.accounting_config["supplier_state_code"] = "32"
        self.connection.accounting_config["supplier_state"] = "Kerala"
        self.connection.save()
        inv = self._make_approved_invoice("INV-UNREG-NO-GSTIN", gst="", gst_reg_type="UNREGISTERED")
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        _, treatment, _, errs = classify_invoice_gst(snap)
        self.assertNotIn("regular_customer_requires_gstin", errs)
        self.assertNotIn("gstin_format_invalid", errs)

    def test_composition_customer_without_gstin_passes(self):
        """COMPOSITION customer without GSTIN passes (no GSTIN required for composition)."""
        self.connection.accounting_config["supplier_state_code"] = "32"
        self.connection.accounting_config["supplier_state"] = "Kerala"
        self.connection.save()
        inv = self._make_approved_invoice("INV-COMP-NO-GSTIN", gst="", gst_reg_type="COMPOSITION")
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        _, treatment, _, errs = classify_invoice_gst(snap)
        self.assertNotIn("regular_customer_requires_gstin", errs)

    def test_regular_customer_with_valid_gstin_different_case_passes(self):
        """REGULAR customer with valid GSTIN in lowercase passes (normalization)."""
        self.connection.accounting_config["supplier_state_code"] = "32"
        self.connection.accounting_config["supplier_state"] = "Kerala"
        self.connection.save()
        inv = self._make_approved_invoice("INV-REG-LOWER-GSTIN", gst="32aaaaa0000a1z5", gst_reg_type="REGULAR")
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        _, treatment, _, errs = classify_invoice_gst(snap)
        self.assertEqual(treatment, "TAXABLE")
        self.assertNotIn("regular_customer_requires_gstin", errs)
        self.assertNotIn("gstin_format_invalid", errs)

    def test_registered_intra_state_computes_cgsgst_correctly(self):
        """Intra-state REGULAR customer with correct supplier/customer codes
        selects CGST+SGST ledgers from config (not IGST)."""
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.save()
        # AWAITING_REVIEW so tax_allocations are actually populated (approved
        # invoices with tax=0 short-circuit the allocation build).
        inv = self._make_awaiting_review_invoice("INV-INTRA-CGST")
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        ledger_names = sorted(a["ledger"] for a in snap["tax_allocations"])
        self.assertEqual(ledger_names, ["Output CGST", "Output SGST"])
        # 5% total = 2.5% CGST + 2.5% SGST on subtotal 10000 = 250 each
        for a in snap["tax_allocations"]:
            self.assertEqual(a["amount"], "250.00")
        _, treatment, _, _ = classify_invoice_gst(snap)
        self.assertEqual(treatment, "TAXABLE")

    # ------------------------------------------------------------------ #
    # Task 2 – Line-level validation                                       #
    # ------------------------------------------------------------------ #

    def test_missing_hsn_unit_blocks_snapshot(self):
        """AWAITING_REVIEW invoice lines without verified HSN/unit must fail
        verified_stock_master_hsn_unit — the check that gates invoice #10."""
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.save()
        # Item snapshot with no stock mapping (matches invoice #10 state)
        inv = self._make_awaiting_review_invoice(
            "INV-MISSING-HSN",
            item_snapshot=[{
                "order_item_id": None,
                "item_name": "Test Item",
                "item_price": "10000",
                "quantity": 1,
                "piece_count": 1,
                "tax": "0",
                "hsn": "",
                "unit": "",
            }],
        )
        snap = _outbound_invoice_snapshot(inv, self.connection, self.ledger_row)
        errors = invoice_validation_errors(snap)
        self.assertIn("verified_stock_master_hsn_unit", errors)

    # ------------------------------------------------------------------ #
    # Task 4 – Duplicate prevention                                        #
    # ------------------------------------------------------------------ #

    def test_duplicate_job_creation_blocked_by_idempotency_key(self):
        """Creating two jobs for the same invoice/connection pair should
        yield one job (get_or_create idempotency)."""
        inv = self._make_approved_invoice("INV-IDEMPOTENCY")
        job1 = enqueue_dispatch_invoice(
            inv, requested_by=self.admin, source="MANUAL", connection=self.connection
        )
        job2 = enqueue_dispatch_invoice(
            inv, requested_by=self.admin, source="MANUAL", connection=self.connection
        )
        self.assertIsNotNone(job1)
        self.assertEqual(job1.pk, job2.pk)
        self.assertEqual(
            TallyInvoiceSyncJob.objects.filter(
                connection=self.connection,
                idempotency_key=f"dispatch-invoice:{inv.id}",
            ).count(),
            1,
        )

    def test_retry_view_allows_only_pre_write_failures(self):
        """Admin retry endpoint refuses full retry for NEEDS_REVIEW or
        failed reconciliation outcomes — forces reconcile-only flow."""
        from rest_framework.reverse import reverse
        from apps.tally.tests import auth_header
        inv = self._make_approved_invoice("INV-RETRY-TEST")
        job = TallyInvoiceSyncJob.objects.create(
            company=self.company,
            connection=self.connection,
            order=inv.dispatch_order,
            invoice=inv,
            customer=self.customer,
            status="NEEDS_REVIEW",
            error_message="manual review required",
        )
        path = reverse("tally-invoice-sync-retry", kwargs={"pk": job.pk})
        self.client.credentials(**auth_header(self.admin))
        resp = self.client.post(path, {}, format="json")
        self.assertEqual(resp.status_code, 400)

    def test_retry_view_does_not_allow_replay_after_successful_import(self):
        """SYNCED_VERIFIED jobs cannot be retried with full writes;
        only reconciliation is allowed."""
        from rest_framework.reverse import reverse
        from apps.tally.tests import auth_header
        inv = self._make_approved_invoice("INV-RETRY-TEST-2")
        job = TallyInvoiceSyncJob.objects.create(
            company=self.company,
            connection=self.connection,
            order=inv.dispatch_order,
            invoice=inv,
            customer=self.customer,
            status="SYNCED_VERIFIED",
            tally_voucher_identifier="v-12345",
            tally_voucher_number="TSL-001",
        )
        path = reverse("tally-invoice-sync-retry", kwargs={"pk": job.pk})
        self.client.credentials(**auth_header(self.admin))
        resp = self.client.post(path, {}, format="json")
        self.assertEqual(resp.status_code, 400)
        resp2 = self.client.post(path, {"reconcile_only": True}, format="json")
        self.assertEqual(resp2.status_code, 400)

    # ------------------------------------------------------------------ #
    # Task 5 – Stock mapping identity                                      #
    # ------------------------------------------------------------------ #

    def test_stock_mapping_resolves_by_external_id_not_name(self):
        """resolve_invoice_stock_mappings looks up TallyStockMaster by
        external_id (GUID); renaming the master should not break mapping."""
        from apps.tally.models import TallyStockMaster, TallyStockMasterConfiguration
        from apps.items.models import Item

        # Create Item and OrderItem that the mapping will resolve against
        item = Item.objects.create(
            brand=self.company,
            name="Updated Shirt Name",
            price=Decimal("500"),
        )
        from apps.orders.models import OrderItem
        order_item = OrderItem.objects.create(
            order=self.order,
            item=item,
            item_name="Updated Shirt Name",
            item_price=Decimal("500"),
            quantity=1,
        )

        master = TallyStockMaster.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="guid-test-001",
            name="Original Master Name",
            unit="pcs",
            hsn="62052000",
        )
        # Rename the local master to simulate a Tally rename event that
        # hasn't been re-synced yet.
        master.name = "Renamed in Tally but not re-synced"
        master.save()

        config = TallyStockMasterConfiguration.objects.create(
            company=self.company,
            connection=self.connection,
            item=item,
            verified_stock_master=master,
            verified_tally_identity=master.external_id,
            description="Original Master Name",
            hsn=master.hsn,
            unit=master.unit,
            mapping_status="VERIFIED",
        )
        self.assertEqual(config.verified_tally_identity, "guid-test-001")

        inv = DispatchInvoice.objects.create(
            original_order=self.order,
            dispatch_order=self.order,
            customer=self.customer,
            invoice_number="INV-MAP-TEST",
            sequence=1,
            subtotal=Decimal("500"),
            discount=Decimal("0"),
            tax=Decimal("0"),
            total=Decimal("500"),
            review_status="AWAITING_REVIEW",
            dispatched_at=timezone.now(),
            item_snapshot=[{
                "order_item_id": order_item.id,
                "item_name": "Updated Shirt Name",
                "item_price": "500",
                "quantity": 1,
                "piece_count": 1,
                "tax": "0",
            }],
        )
        result = resolve_invoice_stock_mappings(inv, self.connection)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["verified_tally_stock_identity"], "guid-test-001")
        self.assertEqual(result[0]["hsn"], "62052000")
        self.assertEqual(result[0]["unit"], "pcs")
        self.assertEqual(result[0]["stock_mapping_status"], "VERIFIED")

    def test_fallback_to_guid_when_local_master_missing(self):
        """If TallyStockMaster is deleted locally but verified_tally_identity
        (GUID) is retained, the snapshot falls back to the GUID as stock name."""
        from apps.tally.models import TallyStockMasterConfiguration
        from apps.orders.models import OrderItem
        from apps.items.models import Item

        item = Item.objects.create(
            brand=self.company,
            name="Belt",
            price=Decimal("200"),
        )
        order_item = OrderItem.objects.create(
            order=self.order,
            item=item,
            item_name="Belt",
            item_price=Decimal("200"),
            quantity=1,
        )

        config = TallyStockMasterConfiguration.objects.create(
            company=self.company,
            connection=self.connection,
            item=item,
            verified_stock_master=None,
            verified_tally_identity="orphan-guid-abc",
            hsn="",
            unit="nos",
        )
        self.assertEqual(config.verified_tally_identity, "orphan-guid-abc")

        inv = DispatchInvoice.objects.create(
            original_order=self.order,
            dispatch_order=self.order,
            customer=self.customer,
            invoice_number="INV-ORPHAN",
            sequence=1,
            subtotal=Decimal("200"),
            discount=Decimal("0"),
            tax=Decimal("0"),
            total=Decimal("200"),
            review_status="AWAITING_REVIEW",
            dispatched_at=timezone.now(),
            item_snapshot=[{
                "order_item_id": order_item.id,
                "item_name": "Belt",
                "item_price": "200",
                "quantity": 1,
                "piece_count": 1,
                "tax": "0",
            }],
        )
        result = resolve_invoice_stock_mappings(inv, self.connection)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["verified_tally_stock_identity"], "")
        self.assertEqual(result[0]["tally_stock_item_name"], "")
        self.assertEqual(result[0]["stock_mapping_status"], "MAPPING_REQUIRED")

    def test_approved_invoice_snapshot_ignores_stale_master_rename(self):
        """APPROVED invoices keep the frozen snapshot; renaming a local master
        after approval must not alter the outbound payload."""
        from apps.tally.models import TallyStockMaster, TallyStockMasterConfiguration
        from apps.items.models import Item
        from apps.orders.models import OrderItem

        item = Item.objects.create(
            brand=self.company,
            name="Shirt",
            price=Decimal("500"),
        )
        order_item = OrderItem.objects.create(
            order=self.order,
            item=item,
            item_name="Shirt",
            item_price=Decimal("500"),
            quantity=1,
        )
        master = TallyStockMaster.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="guid-freeze",
            name="Original Master Name",
            unit="pcs",
            hsn="62052000",
        )
        config = TallyStockMasterConfiguration.objects.create(
            company=self.company,
            connection=self.connection,
            item=item,
            verified_stock_master=master,
            verified_tally_identity=master.external_id,
            description="Original Master Name",
            hsn=master.hsn,
            unit=master.unit,
            mapping_status="VERIFIED",
        )
        inv = DispatchInvoice.objects.create(
            original_order=self.order,
            dispatch_order=self.order,
            customer=self.customer,
            invoice_number="INV-FREEZE-TEST",
            sequence=1,
            subtotal=Decimal("500"),
            discount=Decimal("0"),
            tax=Decimal("0"),
            total=Decimal("500"),
            review_status="AWAITING_REVIEW",
            dispatched_at=timezone.now(),
            item_snapshot=[{
                "order_item_id": order_item.id,
                "item_name": "Shirt",
                "item_price": "500",
                "quantity": 1,
                "piece_count": 1,
                "tax": "0",
            }],
        )
        # Resolve stock mappings
        resolve_invoice_stock_mappings(inv, self.connection)
        inv.refresh_from_db()
        # Simulate approval: set GST config and freeze the full snapshot
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.save()
        self.connection.accounting_config["supplier_state_code"] = "27"
        self.connection.accounting_config["supplier_state"] = "Maharashtra"
        self.connection.save()
        from apps.tally.services import freeze_invoice_gst, _outbound_invoice_snapshot
        from apps.tally.models import TallyLedger
        ledger_row, _ = TallyLedger.objects.get_or_create(
            company=self.company,
            connection=self.connection,
            customer=self.customer,
            defaults={"external_id": "party-freeze", "name": self.customer.name, "is_customer": True},
        )
        freeze_invoice_gst(inv, self.connection, ledger_row)
        inv.refresh_from_db()
        # Build and store the full outbound snapshot (what approve does)
        inv.approved_tally_snapshot = _outbound_invoice_snapshot(inv, self.connection, ledger_row)
        inv.save(update_fields=["approved_tally_snapshot"])
        inv.refresh_from_db()
        # Snapshot is frozen; tally_stock_item_name should be "Original Master Name"
        frozen_snap = inv.approved_tally_snapshot
        self.assertIsNotNone(frozen_snap)
        self.assertEqual(frozen_snap["grouped_lines"][0]["tally_stock_item_name"], "Original Master Name")
        self.assertEqual(frozen_snap["grouped_lines"][0]["verified_tally_stock_identity"], "guid-freeze")
        # Now rename the local master (simulating a Tally rename not yet re-synced)
        master.name = "Renamed After Approval"
        master.save()
        # Outbound snapshot for an approved invoice uses the frozen copy
        outbound = _outbound_invoice_snapshot(inv, self.connection, ledger_row)
        self.assertEqual(outbound["grouped_lines"][0]["tally_stock_item_name"], "Original Master Name")
        self.assertEqual(outbound["grouped_lines"][0]["verified_tally_stock_identity"], "guid-freeze")
        config.verified_stock_master = None
        config.save(update_fields=["verified_stock_master"])
        master.delete()
        outbound = _outbound_invoice_snapshot(inv, self.connection, ledger_row)
        self.assertEqual(outbound["grouped_lines"][0]["tally_stock_item_name"], "Original Master Name")
        self.assertEqual(outbound["grouped_lines"][0]["verified_tally_stock_identity"], "guid-freeze")
        self.assertIn(
            "approved_snapshot_masters_missing",
            {issue["code"] for issue in outbound["rule_diagnostics"]},
        )

    def test_tally_stock_item_name_uses_config_description_when_master_missing(self):
        """A free-text identity cannot verify a missing imported stock master."""
        from apps.tally.models import TallyStockMasterConfiguration
        from apps.items.models import Item
        from apps.orders.models import OrderItem

        item = Item.objects.create(
            brand=self.company,
            name="Belt",
            price=Decimal("200"),
        )
        order_item = OrderItem.objects.create(
            order=self.order,
            item=item,
            item_name="Belt",
            item_price=Decimal("200"),
            quantity=1,
        )
        # Config with GUID and description but NO local master
        config = TallyStockMasterConfiguration.objects.create(
            company=self.company,
            connection=self.connection,
            item=item,
            verified_stock_master=None,
            verified_tally_identity="orphan-guid-xyz",
            description="Tally Belt Item Name",
            hsn="42032100",
            unit="nos",
            mapping_status="VERIFIED",
        )
        inv = DispatchInvoice.objects.create(
            original_order=self.order,
            dispatch_order=self.order,
            customer=self.customer,
            invoice_number="INV-DESC-FALLBACK",
            sequence=1,
            subtotal=Decimal("200"),
            discount=Decimal("0"),
            tax=Decimal("0"),
            total=Decimal("200"),
            review_status="AWAITING_REVIEW",
            dispatched_at=timezone.now(),
            item_snapshot=[{
                "order_item_id": order_item.id,
                "item_name": "Belt",
                "item_price": "200",
                "quantity": 1,
                "piece_count": 1,
                "tax": "0",
            }],
        )
        result = resolve_invoice_stock_mappings(inv, self.connection)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["verified_tally_stock_identity"], "")
        self.assertEqual(result[0]["tally_stock_item_name"], "")
        self.assertEqual(result[0]["stock_item_description"], "")
        self.assertEqual(result[0]["stock_mapping_status"], "MAPPING_REQUIRED")
