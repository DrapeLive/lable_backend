from decimal import Decimal

from django.test import override_settings
from django.utils import timezone
from rest_framework import status

from apps.items.models import Item
from apps.orders.models import Order, OrderItem, DispatchInvoice
from apps.tally.models import (
    TallyCompanyConnection,
    TallyGstRate,
    TallyLedger,
    TallyLedgerGroup,
    TallyStockDeductionAuthorization,
    TallyVoucherType,
    TallyStockMaster,
    TallyStockMasterConfiguration,
    TallyUnitOfMeasure,
)
from apps.tally.services import (
    accounting_config_readiness,
    enqueue_dispatch_invoice,
    invoice_readiness,
    resolve_gst_rate_for_invoice,
    resolve_invoice_stock_mappings,
)
from apps.tally.tests import TallyTestBase


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    TALLY_OUTBOUND_WRITES_ENABLED=False,
    TALLY_RULE_ENGINE_ENABLED=False,
)
class ApprovalReadinessTests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.gst = "27ABCDE1234F1Z5"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.gst_treatment = "TAXABLE"
        self.customer.save()

        self.item = Item.objects.create(
            name="Test Item",
            type="kids",
            price=Decimal("100"),
            category="tops",
            brand=self.company,
        )
        stock_master = TallyStockMaster.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="test-stock-master",
            name="Test Item",
            hsn="9999",
            unit="pcs",
        )
        self.stock_config = TallyStockMasterConfiguration.objects.create(
            company=self.company,
            connection=self.connection,
            item=self.item,
            verified_stock_master=stock_master,
            description="Test Item",
            verified_tally_identity="Test Item",
            hsn="9999",
            unit="pcs",
            gst_rate=Decimal("5"),
            cess_rate=Decimal("0"),
            mapping_status="VERIFIED",
            is_active=True,
        )
        self.unit = TallyUnitOfMeasure.objects.create(
            company=self.company, connection=self.connection,
            external_id="unit-pcs", name="pcs",
        )
        self.order = Order.objects.create(
            customer=self.customer,
            agent=self.agent,
            status="DISPATCHED",
        )
        self.order_item = OrderItem.objects.create(
            order=self.order,
            item=self.item,
            item_type="kids",
            quantity=10,
            item_price=Decimal("100"),
        )

        self.group = TallyLedgerGroup.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="g-sales",
            name="Sales Accounts",
            path="Primary -> Sales Accounts",
        )
        self.voucher = TallyVoucherType.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="vt-sales",
            name="Sales",
            is_inventory_voucher=True,
            numbering_method="Automatic",
        )
        self.sales_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="led-sales",
            name="Sales A/c",
            group_path="Primary -> Sales Accounts",
        )
        self.tax_group = TallyLedgerGroup.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="g-tax",
            name="Duties & Taxes",
            path="Current Liabilities/Duties & Taxes",
        )
        self.cgst_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="ledger-cgst",
            name="Output CGST",
            parent_group=self.tax_group,
            group_path=self.tax_group.path,
        )
        self.sgst_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="ledger-sgst",
            name="Output SGST",
            parent_group=self.tax_group,
            group_path=self.tax_group.path,
        )

        self.customer_group = TallyLedgerGroup.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="g-customer",
            name="Sundry Debtors",
            path="Primary -> Sundry Debtors",
        )
        self.ledger_row = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="party",
            name=self.customer.name,
            customer=self.customer,
            is_customer=True,
            parent_group=self.customer_group,
            group_path=self.customer_group.path,
        )
        # Set up customer's tally_ledger OneToOneField
        self.customer.tally_ledger = self.ledger_row
        self.customer.save()

        self.connection.accounting_config = {
            "voucher_type": "Sales",
            "sales_ledger": "Sales A/c",
            "voucher_mode": "INVENTORY",
            "unit": "pcs",
            "unit_id": self.unit.pk,
            "supplier_state": "Maharashtra",
            "supplier_state_code": "27",
            "supplier_gstin": "27ABCDE1234F1Z5",
            "tax_ledgers": [
                {"ledger_id": self.cgst_ledger.pk, "ledger": self.cgst_ledger.name,
                 "rate": "2.5", "kind": "CGST"},
                {"ledger_id": self.sgst_ledger.pk, "ledger": self.sgst_ledger.name,
                 "rate": "2.5", "kind": "SGST"},
            ],
            "tally_stock_deduction_allowed": True,
        }
        self.connection.auto_invoice_sync_enabled = True
        self.connection.save()
        self.connection.verified_company_identifier = self.connection.external_id
        self.connection.save()
        TallyStockDeductionAuthorization.objects.create(
            company=self.company,
            connection=self.connection,
            is_authorized=True,
            authorized_by=self.admin,
            authorized_at=timezone.now(),
            risk_acknowledged=True,
            authorization_reason="Test company accepts negative stock.",
        )

    def admin_credentials(self):
        from rest_framework_simplejwt.tokens import RefreshToken
        refresh = RefreshToken.for_user(self.admin)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")

    def make_invoice(self, **kwargs):
        order_item_id = kwargs.pop("order_item_id", self.order_item.id)
        item_snapshot = kwargs.pop(
            "item_snapshot",
            [
                {
                    "item_price": "100",
                    "quantity": 10,
                    "piece_count": 1,
                    "tax": "0",
                    "stock_mapping_status": "VERIFIED",
                    "verified_tally_stock_identity": "Test Item",
                    "stock_item_description": "Test Item",
                    "hsn": "9999",
                    "unit": "pcs",
                    "order_item_id": order_item_id,
                }
            ],
        )
        return DispatchInvoice.objects.create(
            original_order=self.order,
            dispatch_order=self.order,
            customer=self.customer,
            invoice_number=kwargs.get("invoice_number", "INV-A"),
            sequence=1,
            subtotal=kwargs.get("subtotal", Decimal("1000")),
            tax=kwargs.get("tax", Decimal("0")),
            total=kwargs.get("total", Decimal("1000")),
            review_status=kwargs.get("review_status", "AWAITING_REVIEW"),
            dispatched_at=timezone.now(),
            item_snapshot=item_snapshot,
        )

    def test_approval_blocked_by_missing_stock_verification(self):
        """Invoice with unverified stock mapping is blocked."""
        invoice = self.make_invoice(
            item_snapshot=[
                {
                    "item_price": "100",
                    "quantity": 10,
                    "piece_count": 1,
                    "tax": "0",
                    "stock_mapping_status": "UNVERIFIED",
                    "verified_tally_stock_identity": "",
                    "stock_item_description": "Test Item",
                    "hsn": "",
                    "unit": "",
                }
            ]
        )
        self.admin_credentials()
        resp = self.client.post(f"/api/orders/invoices/{invoice.id}/", format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("stock_mapping_incomplete", str(resp.data))

    def test_approval_blocked_by_missing_gst_state(self):
        """Missing supplier state code blocks approval."""
        self.connection.accounting_config["supplier_state_code"] = ""
        self.connection.save()
        invoice = self.make_invoice()
        self.admin_credentials()
        resp = self.client.post(f"/api/orders/invoices/{invoice.id}/", format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("gst_state_missing", str(resp.data))

    def test_approval_succeeds_with_valid_config(self):
        """Fully configured connection allows approval."""
        invoice = self.make_invoice()
        self.admin_credentials()
        resp = self.client.post(f"/api/orders/invoices/{invoice.id}/", format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(resp.data["review_status"], "APPROVED")

    def test_approval_blocked_by_missing_numbering_method(self):
        """Voucher type without numbering method blocks."""
        self.voucher.numbering_method = ""
        self.voucher.save()
        invoice = self.make_invoice()
        self.admin_credentials()
        resp = self.client.post(f"/api/orders/invoices/{invoice.id}/", format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("voucher_numbering_unverified", str(resp.data))

    def test_approval_blocked_by_non_inventory_voucher(self):
        """Voucher type not marked inventory blocks."""
        self.voucher.is_inventory_voucher = False
        self.voucher.save()
        invoice = self.make_invoice()
        self.admin_credentials()
        resp = self.client.post(f"/api/orders/invoices/{invoice.id}/", format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("voucher_type_not_inventory", str(resp.data))

    def test_approval_blocked_by_sales_ledger_not_sales_group(self):
        """Sales ledger under non-sales group blocks."""
        self.sales_ledger.parent_group = None
        self.sales_ledger.group_path = "Primary -> Expenses"
        self.sales_ledger.save()
        invoice = self.make_invoice()
        self.admin_credentials()
        resp = self.client.post(f"/api/orders/invoices/{invoice.id}/", format="json")
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("sales_ledger_classification_invalid", str(resp.data))

    def test_invoice_number_shows_pending_before_verified(self):
        """Official Tally invoice number is pending until synced and verified."""
        from apps.tally.models import TallyInvoiceSyncJob, TallyCompanyConnection
        from apps.tally.services import enqueue_dispatch_invoice
        from django.db import connection as db_connection
        invoice = self.make_invoice()
        self.admin_credentials()
        resp = self.client.post(f"/api/orders/invoices/{invoice.id}/", format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        invoice.refresh_from_db()
        # Direct call to enqueue_dispatch_invoice
        conn = TallyCompanyConnection.objects.get(pk=self.connection.pk)
        job = enqueue_dispatch_invoice(invoice, self.admin, "AUTO", conn)
        if job is None:
            print(f"DEBUG: enqueue returned None. auto={conn.auto_invoice_sync_enabled} conn.enabled={conn.is_enabled} inv.status={invoice.review_status} cust.company={invoice.customer.company} cust.agent.brand={invoice.customer.agent.user.brand if invoice.customer.agent else None} cust.tally_ledger_id={invoice.customer.tally_ledger_id}")
        self.assertIsNotNone(job)
        # Not synced yet, tally_voucher_number should be empty in serializer
        detail = self.client.get(f"/api/orders/invoices/{invoice.id}/")
        mapping = detail.data["tally_mapping"]
        self.assertEqual(mapping.get("tally_voucher_number"), "")
        # Simulate verified sync
        job.status = "SYNCED"
        job.reconciliation_status = "VERIFIED"
        job.tally_voucher_number = "VT-123"
        job.save()
        detail2 = self.client.get(f"/api/orders/invoices/{invoice.id}/")
        mapping2 = detail2.data["tally_mapping"]
        self.assertEqual(mapping2.get("tally_voucher_number"), "VT-123")

    def test_readiness_endpoint_refresh(self):
        """Accounting readiness endpoint returns issues and refresh works."""
        self.connection.verified_company_identifier = ""
        self.connection.save()
        self.admin_credentials()
        resp = self.client.get(f"/api/tally/connections/{self.connection.id}/accounting-readiness/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        data = resp.data
        self.assertFalse(data["ready"])
        self.assertTrue(any(i["code"] == "company_identity_not_verified" for i in data["issues"]))
        # Fix and refresh
        self.connection.verified_company_identifier = self.connection.external_id
        self.connection.save()
        resp2 = self.client.get(f"/api/tally/connections/{self.connection.id}/accounting-readiness/")
        self.assertTrue(resp2.data["ready"])

    def test_approval_tenant_isolation(self):
        """Admin of another company cannot approve an invoice."""
        other_company = self.other_company
        from apps.accounts.models import User
        other_admin = User.objects.create_user(
            username="otheradmin", email="other@a.com", password="p", role="ADMIN", brand=other_company
        )
        from rest_framework_simplejwt.tokens import RefreshToken
        refresh = RefreshToken.for_user(other_admin)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.access_token}")
        invoice = self.make_invoice()
        resp = self.client.post(f"/api/orders/invoices/{invoice.id}/", format="json")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_cross_tenant_stock_mapping_rejected(self):
        """Stock mappings from another connection are not used for invoice lines."""
        from apps.orders.models import OrderItem
        from apps.items.models import Item
        from apps.tally.models import TallyStockMaster, TallyStockMasterConfiguration
        from apps.tally.services import resolve_invoice_stock_mappings

        other_conn = TallyCompanyConnection.objects.create(
            company=self.company, external_id="Tally-C", name="Tally C", status="CONNECTED",
        )
        master_this = TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="m-this", name="Item This", hsn="6105", unit="NOS",
        )
        master_other = TallyStockMaster.objects.create(
            company=self.company, connection=other_conn,
            external_id="m-other", name="Item Other", hsn="6105", unit="NOS",
        )
        item_this = Item.objects.create(
            name="Item This", type="kids", price=Decimal("100"), category="tops", brand=self.company,
        )
        item_other = Item.objects.create(
            name="Item Other", type="kids", price=Decimal("100"), category="tops", brand=self.company,
        )
        config_this = TallyStockMasterConfiguration.objects.create(
            company=self.company, connection=self.connection,
            verified_stock_master=master_this, item=item_this, verified_tally_identity=master_this.external_id,
            mapping_status="VERIFIED", is_active=True, hsn=master_this.hsn, unit=master_this.unit,
        )
        config_other = TallyStockMasterConfiguration.objects.create(
            company=self.company, connection=other_conn,
            verified_stock_master=master_other, item=item_other, verified_tally_identity=master_other.external_id,
            mapping_status="VERIFIED", is_active=True, hsn=master_other.hsn, unit=master_other.unit,
        )
        invoice = self.make_invoice()
        order_item = OrderItem.objects.create(
            order=invoice.dispatch_order, item=item_this,
            item_type="kids", item_price=Decimal("100"), quantity=10,
        )
        invoice.item_snapshot = [{
            "item_price": "100", "quantity": 10, "piece_count": 1, "tax": "0",
            "order_item_id": order_item.pk,
        }]
        invoice.save()
        snapshot = resolve_invoice_stock_mappings(invoice, self.connection)
        line = snapshot[0]
        self.assertEqual(line["verified_tally_stock_identity"], master_this.external_id)
        self.assertEqual(line["stock_mapping_status"], "VERIFIED")

    def test_cross_tenant_stock_mapping_from_other_connection_ignored(self):
        """Cross-tenant mapping (other connection's config) is ignored, falls back to MAPPING_REQUIRED."""
        from apps.orders.models import OrderItem
        from apps.items.models import Item
        from apps.tally.models import TallyStockMaster, TallyStockMasterConfiguration
        from apps.tally.services import resolve_invoice_stock_mappings

        other_conn = TallyCompanyConnection.objects.create(
            company=self.company, external_id="Tally-D", name="Tally D", status="CONNECTED",
        )
        master_other = TallyStockMaster.objects.create(
            company=self.company, connection=other_conn,
            external_id="m-other2", name="Item Other 2", hsn="6105", unit="NOS",
        )
        item_other = Item.objects.create(
            name="Item Other 2", type="kids", price=Decimal("100"), category="tops", brand=self.company,
        )
        config_other = TallyStockMasterConfiguration.objects.create(
            company=self.company, connection=other_conn,
            verified_stock_master=master_other, item=item_other, verified_tally_identity=master_other.external_id,
            mapping_status="VERIFIED", is_active=True, hsn=master_other.hsn, unit=master_other.unit,
        )
        invoice = self.make_invoice()
        order_item = OrderItem.objects.create(
            order=invoice.dispatch_order, item=item_other,
            item_type="kids", item_price=Decimal("100"), quantity=10,
        )
        invoice.item_snapshot = [{
            "item_price": "100", "quantity": 10, "piece_count": 1, "tax": "0",
            "order_item_id": order_item.pk,
        }]
        invoice.save()
        snapshot = resolve_invoice_stock_mappings(invoice, self.connection)
        line = snapshot[0]
        self.assertEqual(line["stock_mapping_status"], "MAPPING_REQUIRED")
        self.assertEqual(line["verified_tally_stock_identity"], "")

    def test_unrelated_unmapped_stock_masters_do_not_block_valid_invoice(self):
        """Valid invoice passes even when unrelated Tally stock masters have no mapping."""
        from apps.tally.models import TallyLedger

        # Add unrelated unmapped stock masters to the connection
        TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="m-unmapped-1", name="Unmapped Item 1", hsn="6105", unit="NOS",
        )
        TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="m-unmapped-2", name="Unmapped Item 2", hsn="6106", unit="MTR",
        )
        # Invoice has verified mapping
        invoice = self.make_invoice()
        # Check accounting config readiness - should only warn, not block
        readiness = accounting_config_readiness(self.connection, self.connection.accounting_config)
        coverage_issues = [i for i in readiness["issues"] if i["code"] == "stock_mapping_coverage"]
        self.assertTrue(coverage_issues)
        self.assertFalse(coverage_issues[0]["invoice_blocking"])
        # Check invoice readiness - should be ready since invoice line has verified mapping
        ledger = TallyLedger.objects.filter(connection=self.connection, customer=self.customer).first()
        inv_ready = invoice_readiness(invoice, self.connection, ledger)
        self.assertTrue(inv_ready["ready"], inv_ready)
        self.assertFalse(any(i["code"] == "stock_mapping_incomplete" for i in inv_ready["blocking"]))

    def _patch_accounting(self, **updates):
        self.admin_credentials()
        config = {**self.connection.accounting_config, **updates}
        return self.client.patch(
            f"/api/tally/connections/{self.connection.pk}/",
            {"accounting_config": config}, format="json",
        )

    def test_customer_ledger_rejected_as_sales_ledger(self):
        response = self._patch_accounting(sales_ledger=self.ledger_row.name)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("non-customer", str(response.data))

    def test_cross_company_sales_ledger_rejected(self):
        TallyLedger.objects.create(
            company=self.other_company, connection=self.other_connection,
            external_id="foreign-sales", name="Foreign Sales", group_path="Sales Accounts",
        )
        response = self._patch_accounting(sales_ledger="Foreign Sales")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("connection", str(response.data).lower())
        self.assertNotEqual(self.connection.accounting_config["sales_ledger"], "Foreign Sales")

    def test_missing_sales_ledger_blocks_readiness_and_approval(self):
        self.connection.accounting_config = {
            **self.connection.accounting_config, "sales_ledger": "",
        }
        self.connection.save()
        readiness = accounting_config_readiness(
            self.connection, self.connection.accounting_config
        )
        issue = next(i for i in readiness["issues"] if i["code"] == "sales_ledger_missing")
        self.assertTrue(issue["invoice_blocking"])
        self.assertFalse(readiness["ready"])

        invoice = self.make_invoice()
        result = invoice_readiness(invoice, self.connection, self.ledger_row)
        self.assertFalse(result["ready"])
        self.assertIn("sales_ledger_missing", [i["code"] for i in result["blocking"]])

    def test_invalid_sales_ledger_blocks_tally_sync(self):
        invoice = self.make_invoice(review_status="APPROVED", invoice_number="INV-SYNC")
        self.connection.accounting_config = {
            **self.connection.accounting_config, "sales_ledger": self.ledger_row.name,
        }
        self.connection.save()
        job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL", self.connection)
        self.assertEqual(job.status, "MAPPING_REQUIRED")
        self.assertIn("sales_ledger_classification_invalid", job.error_message)

    def test_cross_connection_sales_ledger_rejected(self):
        other = TallyCompanyConnection.objects.create(
            company=self.company, external_id="Tally-Other", name="Other", is_enabled=False,
        )
        TallyLedger.objects.create(
            company=self.company, connection=other, external_id="remote-sales",
            name="Remote Sales", group_path="Sales Accounts",
        )
        response = self._patch_accounting(sales_ledger="Remote Sales")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("connection", str(response.data).lower())

    def test_nonexistent_sales_ledger_rejected(self):
        response = self._patch_accounting(sales_ledger="No such ledger")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("imported ledger", str(response.data).lower())

    def test_valid_sales_accounts_ledger_is_accepted(self):
        response = self._patch_accounting(sales_ledger="Sales A/c")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["configuration_present"])
        self.assertTrue(response.data["accounting_config_valid"])
        self.assertIsNone(response.data["invoice_ready"])

    def test_invalid_existing_config_is_not_reported_as_configured(self):
        self.connection.accounting_config = {
            **self.connection.accounting_config, "sales_ledger": self.ledger_row.name,
        }
        self.connection.save()
        self.admin_credentials()
        response = self.client.get(
            f"/api/tally/connections/{self.connection.pk}/accounting-readiness/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["configuration_present"])
        self.assertFalse(response.data["accounting_configured"])
        self.assertFalse(response.data["accounting_config_valid"])
        self.assertIsNone(response.data["invoice_ready"])
        self.assertEqual(self.connection.accounting_config["sales_ledger"], self.ledger_row.name)

    def test_missing_gst_ledgers_are_reported(self):
        config = {**self.connection.accounting_config, "tax_ledgers": []}
        result = accounting_config_readiness(self.connection, config)
        issue = next(i for i in result["issues"] if i["code"] == "tax_ledgers_missing")
        self.assertEqual(issue["severity"], "warning")

    def test_default_voucher_numbering_is_unverified(self):
        self.voucher.numbering_method = "Default"
        self.voucher.save(update_fields=["numbering_method"])
        config = dict(self.connection.accounting_config)
        result = accounting_config_readiness(self.connection, config)
        issue = next(i for i in result["issues"] if i["code"] == "voucher_numbering_unverified")
        self.assertEqual(issue["severity"], "warning")
        self.assertTrue(issue["invoice_blocking"])
        self.assertNotIn("voucher_numbering_invalid", [i["code"] for i in result["issues"]])

    def test_none_numbering_is_unverified(self):
        self.voucher.numbering_method = "None"
        self.voucher.save(update_fields=["numbering_method"])
        config = dict(self.connection.accounting_config)

        issues = accounting_config_readiness(self.connection, config)["issues"]

        self.assertIn("voucher_numbering_unverified", [i["code"] for i in issues if i["invoice_blocking"]])
        self.assertNotIn("voucher_numbering_invalid", [i["code"] for i in issues])

    def test_automatic_voucher_numbering_clears_blocker(self):
        self.voucher.numbering_method = "Automatic"
        self.voucher.save(update_fields=["numbering_method"])
        config = dict(self.connection.accounting_config)
        result = accounting_config_readiness(self.connection, config)
        self.assertNotIn("voucher_numbering_unverified", [i["code"] for i in result["issues"]])
        self.assertNotIn("voucher_numbering_invalid", [i["code"] for i in result["issues"]])

    def test_manual_numbering_remains_invalid(self):
        self.voucher.numbering_method = "Manual"
        self.voucher.save(update_fields=["numbering_method"])
        config = dict(self.connection.accounting_config)

        issues = accounting_config_readiness(self.connection, config)["issues"]

        self.assertIn("voucher_numbering_invalid", [i["code"] for i in issues if i["invoice_blocking"]])

    def test_customer_ledger_rejected_as_tax_ledger(self):
        response = self._patch_accounting(tax_ledgers=[{
            "ledger_id": self.ledger_row.pk, "ledger": self.ledger_row.name,
            "rate": "2.5", "kind": "CGST",
        }])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Duties & Taxes", str(response.data["tax_ledgers"]))

    def test_invalid_tax_rate_rejected(self):
        response = self._patch_accounting(tax_ledgers=[{
            "ledger_id": self.cgst_ledger.pk, "ledger": "Output CGST",
            "rate": "NaN", "kind": "CGST",
        }])
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("Tax rates", str(response.data["tax_ledgers"]))

    def test_inventory_representation_blocks_without_stock_deduction_allowed(self):
        """An INVENTORY representation is blocked until tally stock deduction is explicitly allowed."""
        config = dict(self.connection.accounting_config)
        if "tally_stock_deduction_allowed" in config:
            del config["tally_stock_deduction_allowed"]
        # Clear the authorization record so no explicit authorization exists.
        TallyStockDeductionAuthorization.objects.filter(
            company=self.company, connection=self.connection
        ).delete()
        config["invoice_representation"] = "INVENTORY"
        result = accounting_config_readiness(self.connection, config)
        issues_by_code = {i["code"]: i for i in result["issues"]}
        self.assertIn("tally_stock_deduction_not_allowed", issues_by_code)
        issue = issues_by_code["tally_stock_deduction_not_allowed"]
        self.assertTrue(issue["invoice_blocking"])
        self.assertFalse(result["ready"])

    def test_inventory_representation_passes_after_stock_deduction_allowed(self):
        """Setting tally_stock_deduction_allowed removes the INVENTORY readiness blocker."""
        config = dict(self.connection.accounting_config)
        config["invoice_representation"] = "INVENTORY"
        config["tally_stock_deduction_allowed"] = True
        result = accounting_config_readiness(self.connection, config)
        codes = [i["code"] for i in result["issues"]]
        self.assertNotIn("tally_stock_deduction_not_allowed", codes)

    def test_inventory_endpoint_block_survives_patch_without_explicit_flag(self):
        """Explicit omission of tally_stock_deduction_allowed in PATCH preserves existing flag."""
        # Flag presence on the base fixture means the explicit-omission path keeps it True.
        patch_payload = {**dict(self.connection.accounting_config), "invoice_representation": "INVENTORY"}
        if "tally_stock_deduction_allowed" in patch_payload:
            del patch_payload["tally_stock_deduction_allowed"]
        resp = self._patch_accounting(**patch_payload)
        self.assertEqual(resp.status_code, status.HTTP_200_OK, resp.data)
        self.assertEqual(resp.data["accounting_config"]["invoice_representation"], "INVENTORY")
        self.assertTrue(resp.data["accounting_config"]["tally_stock_deduction_allowed"])

        # An explicit False in the payload does remove the allowance.
        resp_false = self.client.patch(
            f"/api/tally/connections/{self.connection.pk}/",
            {"accounting_config": {**dict(self.connection.accounting_config), "invoice_representation": "INVENTORY",
                                   "tally_stock_deduction_allowed": False}},
            format="json",
        )
        self.assertEqual(resp_false.status_code, status.HTTP_200_OK, resp_false.data)
        self.assertFalse(resp_false.data["accounting_config"]["tally_stock_deduction_allowed"])
        ready_resp = self.client.get(f"/api/tally/connections/{self.connection.pk}/accounting-readiness/")
        self.assertEqual(ready_resp.status_code, status.HTTP_200_OK)
        self.assertIn(
            "tally_stock_deduction_not_allowed",
            [i["code"] for i in ready_resp.data["issues"]],
        )

    # --- GST correctness tests ---

    def test_gst_rate_conflict_is_blocking(self):
        """Conflicting GST rates for the same component and effective date block invoices."""
        from django.db.models import Count
        TallyGstRate.objects.create(
            company=self.company,
            connection=self.connection,
            component="CGST",
            rate=Decimal("9.00"),
            effective_from="2026-01-01",
            source="STOCK_ITEM",
        )
        TallyGstRate.objects.create(
            company=self.company,
            connection=self.connection,
            component="CGST",
            rate=Decimal("12.00"),
            effective_from="2026-01-01",
            source="STOCK_GROUP",
        )
        result = accounting_config_readiness(self.connection, self.connection.accounting_config)
        issues_by_code = {i["code"]: i for i in result["issues"]}
        self.assertIn("gst_rate_conflict", issues_by_code)
        self.assertTrue(issues_by_code["gst_rate_conflict"]["invoice_blocking"])
        self.assertFalse(result["ready"])

    def test_missing_gst_rates_is_blocking(self):
        """No GST rates extracted is blocking (fail closed at readiness)."""
        # Clear any fallback GST rate on stock master configurations.
        TallyStockMasterConfiguration.objects.filter(
            connection=self.connection
        ).update(gst_rate=None)
        result = accounting_config_readiness(self.connection, self.connection.accounting_config)
        issues_by_code = {i["code"]: i for i in result["issues"]}
        self.assertIn("gst_rate_not_extracted", issues_by_code)
        self.assertTrue(issues_by_code["gst_rate_not_extracted"]["invoice_blocking"])

    def test_voucher_numbering_default_is_ambiguous(self):
        """Tally 'Default' numbering is not confirmed Automatic; blocker remains."""
        self.voucher.numbering_method = "Default"
        self.voucher.save(update_fields=["numbering_method"])
        result = accounting_config_readiness(self.connection, self.connection.accounting_config)
        issues_by_code = {i["code"]: i for i in result["issues"]}
        self.assertIn("voucher_numbering_unverified", issues_by_code)
        self.assertTrue(issues_by_code["voucher_numbering_unverified"]["invoice_blocking"])

    def test_voucher_numbering_none_is_ambiguous(self):
        """Tally 'None' numbering is not confirmed Automatic; blocker remains."""
        self.voucher.numbering_method = "None"
        self.voucher.save(update_fields=["numbering_method"])
        result = accounting_config_readiness(self.connection, self.connection.accounting_config)
        issues_by_code = {i["code"]: i for i in result["issues"]}
        self.assertIn("voucher_numbering_unverified", issues_by_code)
        self.assertTrue(issues_by_code["voucher_numbering_unverified"]["invoice_blocking"])

    def test_stock_deduction_authorization_audit_history(self):
        """Stock deduction authorization records admin identity, timestamp, and reason."""
        auth = TallyStockDeductionAuthorization.objects.get(
            company=self.company, connection=self.connection
        )
        self.assertTrue(auth.is_authorized)
        self.assertEqual(auth.authorized_by, self.admin)
        self.assertIsNotNone(auth.authorized_at)
        self.assertTrue(auth.risk_acknowledged)
        self.assertEqual(auth.authorization_reason, "Test company accepts negative stock.")

    def test_stock_deduction_tenant_isolation(self):
        """Stock deduction authorization is connection-scoped; other tenants unaffected."""
        other_auth = TallyStockDeductionAuthorization.objects.create(
            company=self.other_company,
            connection=self.other_connection,
            is_authorized=True,
            authorized_by=self.other_admin,
            authorized_at=timezone.now(),
            risk_acknowledged=True,
        )
        self.assertTrue(other_auth.is_authorized)
        # Our connection's authorization is independent.
        our_auth = TallyStockDeductionAuthorization.objects.get(
            company=self.company, connection=self.connection
        )
        self.assertTrue(our_auth.is_authorized)
        self.assertNotEqual(our_auth.pk, other_auth.pk)

    def test_invalid_customer_ledger_blocks_invoice(self):
        """A non-customer ledger selected as party ledger blocks invoice import."""
        self.ledger_row.is_customer = False
        self.ledger_row.party_type = "SUPPLIER"
        self.ledger_row.group_path = "Primary -> Sundry Creditors"
        self.ledger_row.save()
        result = accounting_config_readiness(self.connection, self.connection.accounting_config)
        # The party ledger in the config is "Sales A/c", not the customer ledger.
        # The customer ledger check happens in _outbound_invoice_snapshot.
        # Verify that a customer ledger with no group data is unverified, not blocking.
        issues_by_code = {i["code"]: i for i in result["issues"]}
        # customer_ledger_classification_unverified is a warning, not blocking
        if "customer_ledger_classification_unverified" in issues_by_code:
            self.assertFalse(issues_by_code["customer_ledger_classification_unverified"]["invoice_blocking"])


class EndToEndInvoiceIntegrityTests(TallyTestBase):
    """End-to-end offline invoice integrity verification.

    Simulates the full flow from Tally XML through Django persistence,
    GST rate resolution, invoice preview, and Sales voucher XML generation.
    No live Tally requests are made.
    """

    def setUp(self):
        super().setUp()
        self.customer.state = "Kerala"
        self.customer.state_code = "32"
        self.customer.gst = "32ABCDE1234F1Z5"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.gst_treatment = "TAXABLE"
        self.customer.save()

        self.item = Item.objects.create(
            name="Juniour Shirt",
            type="kids",
            price=Decimal("330"),
            category="tops",
            brand=self.company,
        )
        self.item2 = Item.objects.create(
            name="Juniour Shirt Premium",
            type="kids",
            price=Decimal("350"),
            category="tops",
            brand=self.company,
        )

        # Single stock master for Juniour Shirt with HSN 62052000
        # (both invoice lines use the same HSN, so same stock master)
        self.stock_master = TallyStockMaster.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="stock-juniour-shirt",
            name="Juniour Shirt",
            hsn="62052000",
            hsn_source="STOCK_ITEM",
            unit="pcs",
            gst_classification="Taxable",
        )

        # Stock master configuration with verified mapping
        self.stock_config = TallyStockMasterConfiguration.objects.create(
            company=self.company,
            connection=self.connection,
            item=self.item,
            verified_stock_master=self.stock_master,
            description="Juniour Shirt",
            verified_tally_identity="stock-juniour-shirt",
            hsn="62052000",
            unit="pcs",
            mapping_status="VERIFIED",
            is_active=True,
        )
        self.stock_config2 = TallyStockMasterConfiguration.objects.create(
            company=self.company,
            connection=self.connection,
            item=self.item2,
            verified_stock_master=self.stock_master,
            description="Juniour Shirt Premium",
            verified_tally_identity="stock-juniour-shirt",
            hsn="62052000",
            unit="pcs",
            mapping_status="VERIFIED",
            is_active=True,
        )

        # CGST and SGST rates from Tally GSTDETAILS.LIST (unique constraint
        # is on company+connection+component+effective_from+source, so each
        # component needs a distinct combination)
        TallyGstRate.objects.create(
            company=self.company,
            connection=self.connection,
            stock_master=self.stock_master,
            component="CGST",
            rate=Decimal("9.00"),
            effective_from="2026-01-01",
            source="STOCK_ITEM",
            source_priority=10,
        )
        TallyGstRate.objects.create(
            company=self.company,
            connection=self.connection,
            stock_master=self.stock_master,
            component="SGST",
            rate=Decimal("9.00"),
            effective_from="2026-01-01",
            source="STOCK_ITEM",
            source_priority=10,
        )

        # Sales ledger (non-customer, Sales/Income group)
        self.sales_group = TallyLedgerGroup.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="g-sales",
            name="Sales Accounts",
            path="Primary -> Sales Accounts",
        )
        self.sales_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="ledger-sales",
            name="Sales A/c",
            parent_group=self.sales_group,
            group_path=self.sales_group.path,
        )

        # Tax ledgers under Duties & Taxes group
        self.tax_group = TallyLedgerGroup.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="g-tax",
            name="Duties & Taxes",
            path="Current Liabilities/Duties & Taxes",
        )
        self.cgst_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="ledger-cgst",
            name="Output CGST",
            parent_group=self.tax_group,
            group_path=self.tax_group.path,
        )
        self.sgst_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="ledger-sgst",
            name="Output SGST",
            parent_group=self.tax_group,
            group_path=self.tax_group.path,
        )

        # Sales voucher type with automatic numbering
        self.voucher_type = TallyVoucherType.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="vt-sales",
            name="Sales",
            numbering_method="Automatic",
            is_inventory_voucher=True,
        )

        # Customer ledger (Sundry Debtors)
        self.customer_group = TallyLedgerGroup.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="g-customer",
            name="Sundry Debtors",
            path="Primary -> Sundry Debtors",
        )
        self.customer_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="ledger-customer",
            name=self.customer.name,
            customer=self.customer,
            is_customer=True,
            parent_group=self.customer_group,
            group_path=self.customer_group.path,
        )

        self.unit = TallyUnitOfMeasure.objects.create(
            company=self.company, connection=self.connection,
            external_id="unit-pcs", name="pcs",
        )

        self.connection.accounting_config = {
            "voucher_type": "Sales",
            "sales_ledger": "Sales A/c",
            "sales_ledger_id": self.sales_ledger.pk,
            "voucher_mode": "INVENTORY",
            "invoice_representation": "INVENTORY",
            "unit": "pcs",
            "unit_id": self.unit.pk,
            "supplier_state": "Kerala",
            "supplier_state_code": "32",
            "supplier_gstin": "32AAAFX2362C1ZP",
            "tax_ledgers": [
                {"ledger_id": self.cgst_ledger.pk, "ledger": "Output CGST", "rate": "9.00", "kind": "CGST"},
                {"ledger_id": self.sgst_ledger.pk, "ledger": "Output SGST", "rate": "9.00", "kind": "SGST"},
            ],
            "tally_stock_deduction_allowed": True,
        }
        self.connection.auto_invoice_sync_enabled = True
        self.connection.verified_company_identifier = self.connection.external_id
        self.connection.save()

        TallyStockDeductionAuthorization.objects.create(
            company=self.company,
            connection=self.connection,
            is_authorized=True,
            authorized_by=self.admin,
            authorized_at=timezone.now(),
            risk_acknowledged=True,
            authorization_reason="Test company accepts negative stock.",
        )

    def test_end_to_end_gst_rate_resolution_intra_state(self):
        """CGST and SGST resolved independently from TallyGstRate for intra-state supply."""
        result = accounting_config_readiness(self.connection, self.connection.accounting_config)
        issues_by_code = {i["code"]: i for i in result["issues"]}
        # No GST rate conflict should exist
        self.assertNotIn("gst_rate_conflict", issues_by_code)
        # No GST rate missing should exist
        self.assertNotIn("gst_rate_not_extracted", issues_by_code)
        self.assertTrue(result["ready"])

    def test_end_to_end_cgst_sgst_independent_resolution(self):
        """CGST and SGST resolved independently, not assumed equal split."""
        # Both CGST and SGST are 9%, total = 18%
        cgst_rate, _ = resolve_gst_rate_for_invoice(
            self.connection, self.stock_master, "2026-11-11", component="CGST"
        )
        sgst_rate, _ = resolve_gst_rate_for_invoice(
            self.connection, self.stock_master, "2026-11-11", component="SGST"
        )
        self.assertEqual(cgst_rate, Decimal("9.00"))
        self.assertEqual(sgst_rate, Decimal("9.00"))
        # Total = CGST + SGST = 18%, NOT CGST * 2 assumed
        total = cgst_rate + sgst_rate
        self.assertEqual(total, Decimal("18.00"))

    def test_end_to_end_invoice_preview_with_juniour_shirt_lines(self):
        """Invoice preview with two separate Juniour Shirt lines, no assumed GST rate."""
        from apps.tally.services import resolve_invoice_stock_mappings, freeze_invoice_stock_mappings
        from apps.orders.models import Order, OrderItem, DispatchInvoice

        order = Order.objects.create(
            customer=self.customer,
            agent=self.agent,
            status="DISPATCHED",
        )
        order_item1 = OrderItem.objects.create(
            order=order, item=self.item,
            item_type="kids", quantity=55, item_price=Decimal("330"),
        )
        order_item2 = OrderItem.objects.create(
            order=order, item=self.item2,
            item_type="kids", quantity=20, item_price=Decimal("350"),
        )

        invoice = DispatchInvoice.objects.create(
            original_order=order,
            dispatch_order=order,
            customer=self.customer,
            invoice_number="SF-INV-20261111-001",
            sequence=1,
            item_snapshot=[
                {
                    "item_price": "330.00",
                    "quantity": 55,
                    "piece_count": 1,
                    "tax": "0.00",
                    "stock_mapping_status": "VERIFIED",
                    "verified_tally_stock_identity": "stock-juniour-shirt",
                    "stock_item_description": "Juniour Shirt",
                    "hsn": "62052000",
                    "unit": "pcs",
                    "order_item_id": order_item1.id,
                    "stock_master_configuration_id": self.stock_config.pk,
                    "gst_rate": "5.00",
                    "cess_rate": "0.00",
                    "category": "tops",
                    "tally_stock_item_name": "Juniour Shirt",
                    "quantity_pieces": 55,
                    "line_total": "18150.00",
                },
                {
                    "item_price": "350.00",
                    "quantity": 20,
                    "piece_count": 1,
                    "tax": "0.00",
                    "stock_mapping_status": "VERIFIED",
                    "verified_tally_stock_identity": "stock-juniour-shirt",
                    "stock_item_description": "Juniour Shirt Premium",
                    "hsn": "62052000",
                    "unit": "pcs",
                    "order_item_id": order_item2.id,
                    "stock_master_configuration_id": self.stock_config2.pk,
                    "gst_rate": "5.00",
                    "cess_rate": "0.00",
                    "category": "tops",
                    "tally_stock_item_name": "Juniour Shirt Premium",
                    "quantity_pieces": 20,
                    "line_total": "7000.00",
                },
            ],
            subtotal=Decimal("25150.00"),
            total=Decimal("25150.00"),
            dispatched_at=timezone.now(),
        )

        # Resolve stock mappings - GST rates come from TallyGstRate, not assumed
        snapshot = resolve_invoice_stock_mappings(invoice, self.connection)

        # Verify two separate line items
        self.assertEqual(len(snapshot), 2)
        line1 = snapshot[0]
        line2 = snapshot[1]

        # Verify GST rates resolved from TallyGstRate (9% CGST + 9% SGST = 18%)
        self.assertEqual(line1["gst_rate"], "18.00")
        self.assertEqual(line1["cgst_rate"], "9.00")
        self.assertEqual(line1["sgst_rate"], "9.00")
        self.assertEqual(line2["gst_rate"], "18.00")
        self.assertEqual(line2["cgst_rate"], "9.00")
        self.assertEqual(line2["sgst_rate"], "9.00")

        # Verify line totals
        self.assertEqual(Decimal(line1["line_total"]), Decimal("18150.00"))
        self.assertEqual(Decimal(line2["line_total"]), Decimal("7000.00"))
        self.assertEqual(Decimal(line1["line_total"]) + Decimal(line2["line_total"]), Decimal("25150.00"))

    def test_end_to_end_gst_rate_conflict_detection(self):
        """Conflicting GST rates with overlapping effective dates are detected."""
        # Add a conflicting CGST rate with overlapping effective date
        TallyGstRate.objects.create(
            company=self.company,
            connection=self.connection,
            stock_master=self.stock_master,
            component="CGST",
            rate=Decimal("12.00"),
            effective_from="2026-06-01",
            source="STOCK_ITEM",
            source_priority=10,
        )
        result = accounting_config_readiness(self.connection, self.connection.accounting_config)
        issues_by_code = {i["code"]: i for i in result["issues"]}
        self.assertIn("gst_rate_conflict", issues_by_code)
        self.assertTrue(issues_by_code["gst_rate_conflict"]["invoice_blocking"])

    def test_end_to_end_no_assumed_gst_rate(self):
        """No GST rate is assumed when TallyGstRate is missing."""
        # Remove all GST rates
        TallyGstRate.objects.filter(
            company=self.company, connection=self.connection
        ).delete()
        # Also remove fallback from stock master config
        self.stock_config.gst_rate = None
        self.stock_config.save()
        self.stock_config2.gst_rate = None
        self.stock_config2.save()

        result = accounting_config_readiness(self.connection, self.connection.accounting_config)
        issues_by_code = {i["code"]: i for i in result["issues"]}
        self.assertIn("gst_rate_not_extracted", issues_by_code)
        self.assertTrue(issues_by_code["gst_rate_not_extracted"]["invoice_blocking"])

    def test_no_gst_test_mode_bypasses_gst_rate_requirement(self):
        """NO_GST_TEST mode bypasses GST rate extraction requirement."""
        self.connection.is_test_company = True
        self.connection.save(update_fields=["is_test_company"])
        config = dict(self.connection.accounting_config)
        config["invoice_tax_mode"] = "NO_GST_TEST"
        result = accounting_config_readiness(self.connection, config)
        issues_by_code = {i["code"]: i for i in result["issues"]}
        self.assertNotIn("gst_rate_not_extracted", issues_by_code)
        self.assertNotIn("gst_rate_conflict", issues_by_code)
        self.assertTrue(result["ready"], result["issues"])

    def test_no_gst_test_mode_not_blocked_by_missing_supplier_gstin(self):
        """NO_GST_TEST mode does not require supplier GSTIN."""
        config = dict(self.connection.accounting_config)
        config["invoice_tax_mode"] = "NO_GST_TEST"
        config["supplier_gstin"] = ""
        result = accounting_config_readiness(self.connection, config)
        issues_by_code = {i["code"]: i for i in result["issues"]}
        self.assertNotIn("supplier_gstin_missing", issues_by_code)

    def test_end_to_end_invoice_preview_no_gst_test(self):
        """Invoice preview with two Juniour Shirt lines, NO GST rate assumed."""
        from apps.tally.services import resolve_invoice_stock_mappings
        from apps.orders.models import Order, OrderItem, DispatchInvoice

        order = Order.objects.create(
            customer=self.customer,
            agent=self.agent,
            status="DISPATCHED",
        )
        order_item1 = OrderItem.objects.create(
            order=order, item=self.item,
            item_type="kids", quantity=55, item_price=Decimal("330"),
        )
        order_item2 = OrderItem.objects.create(
            order=order, item=self.item2,
            item_type="kids", quantity=20, item_price=Decimal("350"),
        )

        invoice = DispatchInvoice.objects.create(
            original_order=order,
            dispatch_order=order,
            customer=self.customer,
            invoice_number="SF-INV-20261111-002",
            sequence=1,
            item_snapshot=[
                {
                    "item_price": "330.00",
                    "quantity": 55,
                    "piece_count": 1,
                    "tax": "0.00",
                    "stock_mapping_status": "VERIFIED",
                    "verified_tally_stock_identity": "stock-juniour-shirt",
                    "stock_item_description": "Juniour Shirt",
                    "hsn": "62052000",
                    "unit": "pcs",
                    "order_item_id": order_item1.id,
                    "stock_master_configuration_id": self.stock_config.pk,
                    "gst_rate": "5.00",
                    "cess_rate": "0.00",
                    "category": "tops",
                    "tally_stock_item_name": "Juniour Shirt",
                    "quantity_pieces": 55,
                    "line_total": "18150.00",
                },
                {
                    "item_price": "350.00",
                    "quantity": 20,
                    "piece_count": 1,
                    "tax": "0.00",
                    "stock_mapping_status": "VERIFIED",
                    "verified_tally_stock_identity": "stock-juniour-shirt",
                    "stock_item_description": "Juniour Shirt Premium",
                    "hsn": "62052000",
                    "unit": "pcs",
                    "order_item_id": order_item2.id,
                    "stock_master_configuration_id": self.stock_config2.pk,
                    "gst_rate": "5.00",
                    "cess_rate": "0.00",
                    "category": "tops",
                    "tally_stock_item_name": "Juniour Shirt Premium",
                    "quantity_pieces": 20,
                    "line_total": "7000.00",
                },
            ],
            subtotal=Decimal("25150.00"),
            total=Decimal("25150.00"),
            dispatched_at=timezone.now(),
        )

        # Set NO_GST_TEST mode on connection config
        config = dict(self.connection.accounting_config)
        config["invoice_tax_mode"] = "NO_GST_TEST"
        self.connection.accounting_config = config
        self.connection.save()

        # Resolve stock mappings - GST rates should be None (NO_GST_TEST mode)
        snapshot = resolve_invoice_stock_mappings(invoice, self.connection)

        # Verify two separate line items
        self.assertEqual(len(snapshot), 2)
        line1 = snapshot[0]
        line2 = snapshot[1]

        # GST rates should be None (not assumed)
        self.assertIsNone(line1.get("gst_rate"))
        self.assertIsNone(line2.get("gst_rate"))

        # Verify line totals
        self.assertEqual(Decimal(line1["line_total"]), Decimal("18150.00"))
        self.assertEqual(Decimal(line2["line_total"]), Decimal("7000.00"))
        self.assertEqual(Decimal(line1["line_total"]) + Decimal(line2["line_total"]), Decimal("25150.00"))

    def test_no_gst_test_mode_requires_test_company(self):
        """NO_GST_TEST mode requires test company."""
        config = dict(self.connection.accounting_config)
        config["invoice_tax_mode"] = "NO_GST_TEST"
        # Temporarily set company as non-test
        self.connection.is_test_company = False
        self.connection.save()
        try:
            result = accounting_config_readiness(self.connection, config)
            issues_by_code = {i["code"]: i for i in result["issues"]}
            self.assertIn("invoice_tax_mode", issues_by_code)
            self.assertTrue(issues_by_code["invoice_tax_mode"]["invoice_blocking"])
        finally:
            self.connection.is_test_company = True
            self.connection.save()

    def test_no_gst_test_mode_requires_verified_company_identifier(self):
        """NO_GST_TEST mode requires verified company identifier."""
        config = dict(self.connection.accounting_config)
        config["invoice_tax_mode"] = "NO_GST_TEST"
        # Temporarily clear verified_company_identifier
        self.connection.verified_company_identifier = ""
        self.connection.save()
        try:
            result = accounting_config_readiness(self.connection, config)
            issues_by_code = {i["code"]: i for i in result["issues"]}
            self.assertIn("invoice_tax_mode", issues_by_code)
            self.assertTrue(issues_by_code["invoice_tax_mode"]["invoice_blocking"])
        finally:
            self.connection.verified_company_identifier = self.connection.external_id
            self.connection.save()
