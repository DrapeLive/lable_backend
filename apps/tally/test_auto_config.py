from decimal import Decimal

from django.utils import timezone
from rest_framework import status

from apps.items.models import Item, ItemType
from apps.orders.models import DispatchInvoice, Order
from apps.tally.models import (
    TallyCompanyConnection,
    TallyLedger,
    TallyLedgerGroup,
    TallyManagementAudit,
    TallyStockGroup,
    TallyStockMaster,
    TallyStockMasterConfiguration,
    TallyStockDeductionAuthorization,
    TallyUnitOfMeasure,
    TallyVoucherType,
)
from apps.tally.services import (
    accounting_config_readiness,
    _outbound_invoice_snapshot,
    auto_configure_accounting,
    refresh_accounting_config_state,
)
from apps.tally.tests import TallyTestBase


class AutoAccountingConfigTests(TallyTestBase):
    def setUp(self):
        super().setUp()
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
            parent_group=self.group,
            group_path="Primary -> Sales Accounts",
        )
        self.unit = TallyUnitOfMeasure.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="u-nos",
            name="NOS",
        )
        self.connection.verified_company_identifier = self.connection.external_id
        self.connection.save()

    def test_sales_ledger_is_never_chosen_automatically(self):
        self.connection.accounting_config = {
            "supplier_state": "Maharashtra",
            "supplier_state_code": "27",
        }
        self.connection.save()
        result = auto_configure_accounting(self.connection)
        self.assertFalse(result["ready"])
        self.assertEqual(result["state"], "INCOMPLETE")
        config = self.connection.accounting_config
        self.assertNotIn("voucher_type", config)
        self.assertNotIn("sales_ledger", config)
        self.assertNotIn("unit", config)
        self.assertNotIn("voucher_mode", config)
        selection = [i for i in result["issues"] if i["code"] == "sales_ledger_selection_required"]
        self.assertEqual(len(selection), 1)
        self.assertEqual(selection[0]["candidates"], [{"id": self.sales_ledger.pk, "name": "Sales A/c"}])
        self.assertTrue(TallyManagementAudit.objects.filter(
            action="ACCOUNTING_AUTO_CONFIGURED", connection=self.connection
        ).exists())

    def test_missing_supplier_state_requires_review(self):
        result = auto_configure_accounting(self.connection)
        self.assertFalse(result["ready"])
        self.assertIn(
            "supplier_state_code_missing",
            [issue["code"] for issue in result["issues"]],
        )
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.accounting_config_state, "INCOMPLETE")
        # Unambiguous choices were still discovered and saved.
        self.assertNotIn("voucher_type", self.connection.accounting_config)

    def test_ambiguous_sales_ledger_is_not_guessed(self):
        TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="led-sales-2",
            name="Sales B/c",
            parent_group=self.group,
            group_path="Primary -> Sales Accounts",
        )
        result = auto_configure_accounting(self.connection)
        codes = [issue["code"] for issue in result["issues"]]
        self.assertIn("sales_ledger_ambiguous", codes)
        self.assertEqual(
            result["issues"][codes.index("sales_ledger_ambiguous")]["candidates"],
            [
                {"id": self.sales_ledger.pk, "name": "Sales A/c"},
                {"id": TallyLedger.objects.get(name="Sales B/c").pk, "name": "Sales B/c"},
            ],
        )
        self.assertNotIn("sales_ledger", self.connection.accounting_config)

    def test_manual_values_are_preserved(self):
        self.connection.accounting_config = {
            "voucher_type": "Wholesale Sales",
            "supplier_state": "Maharashtra",
            "supplier_state_code": "27",
        }
        self.connection.save()
        auto_configure_accounting(self.connection)
        self.assertEqual(
            self.connection.accounting_config["voucher_type"], "Wholesale Sales"
        )

    def test_auto_configure_endpoint_is_tenant_scoped(self):
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/accounting/auto-configure/",
            {"connection": self.other_connection.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        self.admin_credentials(self.other_admin)
        response = self.client.post(
            "/api/tally/accounting/auto-configure/",
            {"connection": self.connection.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class RefreshConfigStateTests(TallyTestBase):
    def setUp(self):
        super().setUp()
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
            parent_group=self.group,
            group_path="Primary -> Sales Accounts",
        )
        self.unit = TallyUnitOfMeasure.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="u-nos",
            name="NOS",
        )
        self.connection.verified_company_identifier = self.connection.external_id
        self.connection.save()

    def test_refresh_marks_stale_when_masters_disappear(self):
        self.connection.accounting_config = {
            "voucher_type_id": self.voucher.pk,
            "sales_ledger_id": self.sales_ledger.pk,
            "unit_id": self.unit.pk,
            "unit": self.unit.name,
            "invoice_representation": "INVENTORY",
            "supplier_state": "Maharashtra",
            "supplier_state_code": "27",
            "supplier_gstin": "27ABCDE1234F1Z5",
            "tax_ledgers": [],
            "tally_stock_deduction_allowed": True,
        }
        self.connection.accounting_config_state = "AUTO_CONFIGURED"
        self.connection.save()
        self.voucher.delete()
        state = refresh_accounting_config_state(self.connection)
        self.assertEqual(state, "STALE")
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.accounting_config_state, "STALE")

    def test_refresh_keeps_state_when_masters_intact(self):
        TallyStockDeductionAuthorization.objects.create(
            company=self.company, connection=self.connection,
            is_authorized=True, authorized_by=self.admin,
        )
        self.connection.accounting_config = {
            "voucher_type_id": self.voucher.pk,
            "sales_ledger_id": self.sales_ledger.pk,
            "unit_id": self.unit.pk,
            "unit": self.unit.name,
            "invoice_representation": "INVENTORY",
            "supplier_state": "Maharashtra",
            "supplier_state_code": "27",
            "supplier_gstin": "27ABCDE1234F1Z5",
            "gst_rate": "5",
            "tax_ledgers": [],
            "tally_stock_deduction_allowed": True,
        }
        self.connection.accounting_config_state = "VERIFIED"
        self.connection.save()
        readiness = accounting_config_readiness(self.connection, self.connection.accounting_config)
        self.assertTrue(readiness["ready"], readiness["issues"])
        state = refresh_accounting_config_state(self.connection)
        self.assertEqual(state, "VERIFIED")


class SizeChartStockMappingTests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.shirts = ItemType.objects.create(brand=self.company, code="shirts", name="Shirts")
        pants = ItemType.objects.create(brand=self.company, code="pants", name="Pants")
        for chart in (self.shirts, pants):
            Item.objects.create(name=f"Design {chart.name}", type=chart.code, price=Decimal("330"),
                                item_type=chart, brand=self.company)
        self.shirts_master = TallyStockMaster.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="sm-shirts",
            name="Shirts",
            hsn="6105",
            unit="NOS",
        )
        TallyStockGroup.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="sg-pants",
            name="Pants",
        )

    def auto_match(self, user=None, **body):
        self.admin_credentials(user or self.admin)
        payload = {"connection": self.connection.id}
        payload.update(body)
        return self.client.post(
            "/api/tally/stock-master-configurations/auto-match/",
            payload,
            format="json",
        )

    def test_size_chart_configs_created_and_matched(self):
        response = self.auto_match(apply=True)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data
        self.assertEqual(data["created_configs"], 2)
        self.assertEqual(data["applied"], 1)
        statuses = {d["description"]: d["status"] for d in data["details"]}
        # "Pants" exists only as a stock group, which is not invoiceable.
        self.assertEqual(statuses["Pants"], "group_not_invoiceable")
        config = TallyStockMasterConfiguration.objects.get(
            connection=self.connection, category=f"size-chart:{self.shirts.pk}"
        )
        self.assertEqual(config.mapping_status, "UNVERIFIED")
        self.assertEqual(config.verified_tally_identity, "sm-shirts")
        self.assertEqual(config.hsn, "6105")

    def test_master_without_hsn_is_not_applied(self):
        self.shirts_master.hsn = ""
        self.shirts_master.save()
        response = self.auto_match(apply=True)
        statuses = {d["description"]: d["status"] for d in response.data["details"]}
        self.assertEqual(statuses["Shirts"], "master_incomplete")
        config = TallyStockMasterConfiguration.objects.get(
            connection=self.connection, category=f"size-chart:{self.shirts.pk}"
        )
        self.assertEqual(config.mapping_status, "MAPPING_REQUIRED")

    def test_second_run_does_not_duplicate_configs(self):
        self.auto_match(apply=True)
        response = self.auto_match(apply=True)
        self.assertEqual(response.data["created_configs"], 0)
        self.assertEqual(
            TallyStockMasterConfiguration.objects.filter(
                connection=self.connection, item__isnull=True
            ).count(),
            2,
        )

    def test_other_company_items_are_ignored(self):
        Item.objects.create(
            name="Foreign", type="kids", price=Decimal("10"),
            item_type=ItemType.objects.create(brand=self.other_company, code="foreign", name="Foreign"),
            brand=self.other_company,
        )
        response = self.auto_match(apply=True)
        self.assertEqual(response.data["created_configs"], 2)


class GroupedLineTraceabilityTests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="DISPATCHED"
        )
        self.connection.accounting_config = {
            "voucher_type": "Sales",
            "sales_ledger": "Sales A/c",
            "unit": "NOS",
            "voucher_mode": "INVENTORY",
            "supplier_state": "Maharashtra",
            "supplier_state_code": "27",
            "tally_stock_deduction_allowed": True,
        }
        self.connection.save()

    def _invoice(self, items):
        return DispatchInvoice.objects.create(
            original_order=self.order,
            dispatch_order=self.order,
            customer=self.customer,
            invoice_number="INV-T-1",
            sequence=1,
            subtotal=sum(Decimal(i["item_price"]) * i["quantity"] * int(i["piece_count"]) for i in items),
            total=sum(Decimal(i["item_price"]) * i["quantity"] * int(i["piece_count"]) for i in items),
            review_status="APPROVED",
            dispatched_at=timezone.now(),
            item_snapshot=items,
        )

    def test_same_rate_same_master_merges_designs_and_keeps_traceability(self):
        def snap(name, qty, price):
            return {
                "item_name": name,
                "item_price": price,
                "quantity": qty,
                "piece_count": 5,
                "tax": "0",
                "discount": "0",
                "stock_mapping_status": "VERIFIED",
                "verified_tally_stock_identity": "Shirts",
                "stock_item_description": "Shirts",
                "hsn": "6105",
                "unit": "NOS",
            }
        invoice = self._invoice([snap("Design A", 2, "330"), snap("Design B", 3, "330")])
        snapshot = _outbound_invoice_snapshot(invoice, self.connection, None)
        lines = snapshot["grouped_lines"]
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines[0]["quantity_pieces"], 25)
        self.assertEqual(Decimal(lines[0]["amount"]), Decimal("8250"))
        origins = lines[0]["original_items"]
        self.assertEqual(len(origins), 2)
        self.assertEqual(origins[0]["quantity"], 2)
        self.assertEqual(origins[0]["piece_count"], 5)
        self.assertEqual(origins[0]["item_price"], "330")
        self.assertEqual(Decimal(origins[0]["line_total"]), Decimal("3300"))

    def test_different_rates_stay_separate(self):
        def snap(price):
            return {
                "item_name": "Design",
                "item_price": price,
                "quantity": 1,
                "piece_count": 1,
                "tax": "0",
                "discount": "0",
                "stock_mapping_status": "VERIFIED",
                "verified_tally_stock_identity": "Shirts",
                "stock_item_description": "Shirts",
                "hsn": "6105",
                "unit": "NOS",
            }
        invoice = self._invoice([snap("330"), snap("340")])
        snapshot = _outbound_invoice_snapshot(invoice, self.connection, None)
        self.assertEqual(len(snapshot["grouped_lines"]), 2)
