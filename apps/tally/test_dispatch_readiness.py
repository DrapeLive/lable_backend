from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from threading import Barrier, Event
from unittest import mock, skipUnless
from uuid import UUID, uuid4

from django.db import close_old_connections, connection as db_connection, transaction
from django.contrib.auth import get_user_model
from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core import signing
from django.test import SimpleTestCase, override_settings
from django.utils import timezone

from apps.tally.catalogue_test_fixtures import size_chart, size_chart_key
from apps.business.datasets import advance_workspace_revision, commercial_operation, operating_context
from apps.business.models import Brand
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import DispatchInvoice, DispatchInvoiceAudit, Order, OrderItem, OrderLog
from apps.orders.utils import get_piece_count

from . import test_activation as fixtures
from .test_commercial_workflow import CommercialWorkflowRehearsal
from .test_compound_lifecycle import CompoundLifecycleRehearsal
from .activation import authorize_activation
from .dataset_identity import VerifiedConnectionObservation
from .dispatch_readiness import dispatch_accounting_readiness
from .invoicing import group_invoice_items
from .invoice_rehearsal import (
    RECOVERY_WINDOW, approved_accounting, authorize_invoice_recovery, claim_optional_invoice, issue_optional_observation,
    issue_recovery_observation, observation_accounting,
    recheck_optional_invoice, report_optional_invoice, report_optional_observation,
)
from .invoice_reconciliation import REVIEW_ACTION, SETTLEMENT_ACTION, authorize_invoice_settlement, invoice_accounting_differences
from .company_lifecycle import SALT
from .models import (
    TallyAgent, TallyCompanyConnection, TallyCustomerSalesLedger, TallyGstRate, TallyInvoiceSyncJob,
    TallyLedger, TallyLedgerGroup,
    TallyManagementAudit, TallyMappingRule,
    TallyStockDeductionAuthorization, TallyStockMaster, TallyStockMasterConfiguration, TallySyncRun,
    TallyTaxLedgerRule, TallyVoucher, TallyVoucherType,
)
from .services import (
    SyncConflict, apply_verified_ledger_readback, canonical_hash, current_outstanding, finalize_sync, upload_vouchers,
    upsert_stock_masters,
)
from .switching_readiness import switching_readiness
from rest_framework.exceptions import PermissionDenied as ApiPermissionDenied, ValidationError


class CatalogInvoiceDraftTests(SimpleTestCase):
    def test_dispatch_options_with_durable_runtime_and_no_legacy_profile(self):
        from .dispatch_readiness import verified_item_invoice_setups

        with (mock.patch("apps.tally.dispatch_readiness.installed_optional_runtime", return_value={"installation": "enrolled"}),
              mock.patch("apps.tally.dispatch_readiness.installed_optional_profile", return_value=None)):
            self.assertEqual(verified_item_invoice_setups(mock.Mock(), mock.Mock()), [])

    def test_durable_invoice_setup_requires_a_usable_current_catalog_item(self):
        from .views import _invoice_catalog_record

        identity = str(uuid4())
        stock = {"name": "Imported catalog item", "unit": "pcs"}
        checkpoint = mock.Mock(evidence={"records": {identity: stock}, "usable": {identity.replace("-", ""): True}})
        connection = mock.Mock(pk=13)
        company = mock.Mock(pk=2)
        with (mock.patch("apps.tally.company_onboarding.enabled", return_value=True),
              mock.patch("apps.tally.company_onboarding.active_scope", return_value={"profile": "TALLY_XML_INVOICE_SETUP_V1"}) as approval,
              mock.patch("apps.tally.views.installed_gst_item_pilot", return_value=None),
              mock.patch("apps.tally.views._catalog_checkpoint", return_value=checkpoint) as current):
            self.assertEqual(_invoice_catalog_record(company, connection, {}, identity, False), stock)
            current.assert_called_once_with(company, "13", "stock_masters")
            with self.assertRaises(ValidationError):
                _invoice_catalog_record(company, connection, {}, str(uuid4()), False)
            approval.return_value = {"profile": "TALLY_XML_CUSTOMERS_V1"}
            with self.assertRaises(ApiPermissionDenied):
                _invoice_catalog_record(company, connection, {}, identity, False)


@override_settings(
    TALLY_RULE_ENGINE_ENABLED=False,
    SYNC_REALTIME_ENABLED=False,
    CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}},
)
class DispatchAccountingReadinessTests(CompoundLifecycleRehearsal, CommercialWorkflowRehearsal, fixtures.ActivationFixture):
    def setUp(self):
        super().setUp()
        self.first.refresh_from_db()
        self.first.status = "FAILED"  # Simulated offline, credential remains active.
        lifecycle_fixture = self._testMethodName.startswith("test_phase12c_")
        if not lifecycle_fixture:
            self.order.status = "PACKED"
            self.order.save(update_fields=["status"])
        self.now = timezone.now()
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.gst_registration_type = "UNREGISTERED"
        self.customer.save()
        self.run = TallySyncRun.objects.create(
            company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=1, status="COMPLETED", source_snapshot_at=self.now - timedelta(minutes=5),
            started_at=self.now - timedelta(minutes=4), completed_at=self.now - timedelta(minutes=1),
        )
        self.observed = self.now - timedelta(minutes=2)
        for row in (self.group, self.ledger):
            type(row).objects.filter(pk=row.pk).update(last_seen_at=self.observed)
        self.freshness = dict.fromkeys(
            ("company_identity", "master_sync", "customer_ledger", "stock_master", "accounting_config"),
            timedelta(hours=24),
        )
        self.stock_master = self.master("Synthetic Shirts")
        self.mapping = self.mapping_for("Shirts", self.stock_master)
        if not lifecycle_fixture:
            self.lines = [
                self.order_line("Design A", "Shirts", 330, 10),
                self.order_line("Design B", "Shirts", 330, 20),
                self.order_line("Design C", "Shirts", 350, 15, "M,L,XL"),
                self.order_line("Design D", "Shirts", 370, 5),
            ]
            self.selected = {item.pk: item.packed_quantity // (3 if item.size_group == "M,L,XL" else 1)
                             for item in self.lines}
        sales = self.imported_ledger("Synthetic garment sales", "Sales Accounts")
        voucher = TallyVoucherType.objects.create(
            company=self.brand, connection=self.first, external_id=str(uuid4()),
            name="Synthetic automatic voucher", is_inventory_voucher=True,
            numbering_method="Automatic", last_seen_at=self.observed,
        )
        taxes = [
            {"ledger_id": row.pk, "ledger": row.name, "kind": kind, "rate": rate}
            for kind, rate in (("CGST", "2.5"), ("SGST", "2.5"), ("IGST", "5"))
            for row in [self.imported_ledger(f"Synthetic {kind}", "Duties & Taxes")]
        ]
        self.config = {
            "invoice_representation": "ACCOUNTING", "accounting_voucher_verified": True,
            "sales_ledger_id": sales.pk, "sales_ledger": sales.name,
            "voucher_type_id": voucher.pk, "voucher_type": voucher.name,
            "supplier_gstin": "27ABCDE1234F1Z5", "supplier_state": "Maharashtra", "supplier_state_code": "27",
            "tax_ledgers": taxes,
        }
        self.save_config()

    def imported_ledger(self, name, parent):
        group, _ = TallyLedgerGroup.objects.get_or_create(
            company=self.brand, connection=self.first, name=parent,
            defaults={"external_id": str(uuid4()), "last_seen_at": self.observed},
        )
        return TallyLedger.objects.create(
            company=self.brand, connection=self.first, external_id=str(uuid4()),
            name=name, parent_group=group, last_seen_at=self.observed,
        )

    def master(self, name, *, unit="pcs", identity=None):
        identity = identity or str(uuid4())
        return TallyStockMaster.objects.create(
            company=self.brand, connection=self.first, name=name, external_id=identity, guid=identity,
            unit=unit, hsn="6105", closing_balance=-80, last_seen_at=self.observed, verified_at=self.now,
        )

    def mapping_for(self, category, master, *, item=None):
        return TallyStockMasterConfiguration.objects.create(
            company=self.brand, connection=self.first, item=item, category=item.size_chart_key if item else size_chart_key(self.brand, category), description=master.name,
            verified_stock_master=master, verified_tally_identity=master.external_id, hsn=master.hsn,
            unit=master.unit, gst_rate=5, cess_rate=0, mapping_status="VERIFIED",
        )

    def order_line(self, name, category, rate, pieces, size_group="NONE"):
        return OrderItem.objects.create(
            order=self.order, item=Item.objects.create(brand=self.brand, name=name, price=rate, item_type=size_chart(self.brand, category)),
            item_name=name, item_price=rate, size_group=size_group, stock_reserved=True,
            quantity=pieces // (3 if size_group == "M,L,XL" else 1), packed_quantity=pieces,
        )

    def save_config(self):
        self.first.accounting_config = self.config.copy()
        self.first.accounting_config_state = "VERIFIED"
        self.first.verified_company_identifier = self.first.external_id
        self.first.save(update_fields=["accounting_config", "accounting_config_state", "status", "verified_company_identifier"])
        TallyManagementAudit.objects.create(
            company=self.brand, connection=self.first, actor=self.admin,
            action="ACCOUNTING_CONFIG_UPDATED", details=self.config,
        )

    def readiness(self, quantities=None, *, context=None, policy=True):
        return dispatch_accounting_readiness(
            context or operating_context(self.brand.pk), self.order.pk,
            quantities if quantities is not None else self.selected, freshness=self.freshness if policy else None,
        )

    def assert_blocked(self, code, **kwargs):
        found = self.readiness(**kwargs)
        self.assertFalse(found["ready"], found)
        self.assertIn(code, {issue["code"] for issue in found["blocking"]}, found["blocking"])
        return found

    def test_grouped_quantities_actual_prices_gst_and_no_mutations_offline(self):
        invoice_before = list(DispatchInvoice.objects.values())
        jobs_before = list(TallyInvoiceSyncJob.objects.values())
        orders_before = list(Order.objects.values())
        lines_before = list(OrderItem.objects.values())
        found = self.readiness()
        self.assertTrue(found["ready"], found["blocking"])
        self.assertTrue(found["customer_ledger_ready"])
        self.assertIn("connector_offline", {warning["code"] for warning in found["warnings"]})
        self.assertEqual(
            [(line["quantity_pieces"], Decimal(line["rate"]), Decimal(line["amount"])) for line in found["grouped_lines"]],
            [(30, 330, 9900), (15, 350, 5250), (5, 370, 1850)],
        )
        self.assertEqual(Decimal(found["subtotal"]), 17000)
        self.assertEqual([Decimal(alloc["amount"]) for alloc in found["tax_allocations"]], [425, 425])
        self.assertEqual(Decimal(found["total"]), 17850)
        self.assertEqual(list(DispatchInvoice.objects.values()), invoice_before)
        self.assertEqual(list(TallyInvoiceSyncJob.objects.values()), jobs_before)
        self.assertEqual(list(Order.objects.values()), orders_before)
        self.assertEqual(list(OrderItem.objects.values()), lines_before)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.stock, 37)

    def test_partial_pack_and_interstate_registered_customer(self):
        self.customer.state = "Karnataka"
        self.customer.state_code = "29"
        self.customer.gst = "29ABCDE1234F1Z5"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.save()
        for component, rate in (("CGST", "2.50"), ("SGST", "2.50"), ("IGST", "5.00")):
            TallyGstRate.objects.create(
                company=self.brand, connection=self.first, stock_master=self.stock_master,
                component=component, rate=Decimal(rate), source="STOCK_ITEM", effective_from=self.now.date(),
            )
        found = self.readiness({self.lines[2].pk: 2})
        self.assertTrue(found["ready"], found["blocking"])
        self.assertEqual(found["lines"][0]["quantity_pieces"], 6)
        self.assertEqual(Decimal(found["subtotal"]), 2100)
        self.assertEqual([Decimal(row["amount"]) for row in found["tax_allocations"]], [105])
        self.assert_blocked("invalid_dispatch_quantities", quantities={self.lines[2].pk: 6})
        self.customer.gst = "malformed"
        self.customer.save()
        self.assert_blocked("customer_accounting_conflict")
        self.customer.gst = ""
        self.customer.gst_registration_type = ""
        self.customer.save()
        self.assert_blocked("customer_accounting_conflict")

    def test_category_precedence_shared_targets_and_invalid_override(self):
        second = self.order_line("Extra design", "Trousers", 330, 5)
        self.selected[second.pk] = 5
        self.assert_blocked("category_mapping_missing")
        other = self.master("Synthetic Trousers")
        second_mapping = self.mapping_for("Trousers", other)
        found = self.readiness()
        self.assertTrue(found["ready"], found["blocking"])
        self.assertEqual(found["lines"][-1]["stock_master_id"], other.pk)
        second_mapping.verified_stock_master = self.stock_master
        second_mapping.verified_tally_identity = self.stock_master.external_id
        second_mapping.save()
        self.assertTrue(self.readiness()["ready"])
        override = self.mapping_for("Shirts", other, item=self.lines[0].item)
        self.assertEqual(self.readiness()["lines"][0]["stock_master_id"], other.pk)
        override.mapping_status = "UNVERIFIED"
        override.save()
        self.assert_blocked("stock_mapping_unverified")

    def test_managed_verification_shares_master_and_retirement_keeps_evidence(self):
        candidate = TallyStockMasterConfiguration.objects.create(
            company=self.brand, connection=self.first, description="Candidate",
            category="Casual shirts", hsn="6105", unit="pcs",
        )
        url = f"/api/tally/stock-master-configurations/{candidate.pk}/"
        api = self.admin_api()
        response = api.post(f"{url}verify/", {"stock_master": self.stock_master.pk}, format="json", **headers(self.brand))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["mapping_status"], "VERIFIED")
        self.assertEqual(api.delete(url, **headers(self.brand)).status_code, 204)
        candidate.refresh_from_db()
        self.assertFalse(candidate.is_active)
        self.assertEqual(candidate.mapping_status, "DISABLED")
        self.assertEqual(candidate.verified_tally_identity, self.stock_master.external_id)
        self.assertEqual(candidate.verified_stock_master_id, self.stock_master.pk)

    def test_master_identity_scope_hsn_unit_and_freshness(self):
        self.assert_blocked("verification_policy_unavailable", policy=False)
        self.master("Duplicate normalized identity", identity=UUID(self.stock_master.external_id).hex)
        self.assert_blocked("stock_master_identity_ambiguous")
        TallyStockMaster.objects.filter(name="Duplicate normalized identity").delete()
        TallyStockMaster.objects.filter(pk=self.stock_master.pk).update(hsn="")
        self.assert_blocked("stock_master_hsn_invalid")
        TallyStockMaster.objects.filter(pk=self.stock_master.pk).update(hsn="6205")
        self.assert_blocked("stock_master_hsn_invalid")
        TallyStockMaster.objects.filter(pk=self.stock_master.pk).update(hsn="6105", unit="Dozen")
        self.assert_blocked("stock_master_unit_incompatible")
        TallyStockMaster.objects.filter(pk=self.stock_master.pk).update(unit="")
        self.assert_blocked("stock_master_unit_incompatible")
        TallyStockMaster.objects.filter(pk=self.stock_master.pk).update(
            unit="pcs", verified_at=self.now - timedelta(days=2),
        )
        self.assert_blocked("verification_stale")
        TallyStockMaster.objects.filter(pk=self.stock_master.pk).update(last_seen_at=self.now)
        self.assert_blocked("stock_master_missing_from_current_sync")

    def test_missing_or_conflicting_customer_association(self):
        duplicate = TallyLedger.objects.create(
            company=self.brand, connection=self.first, name="Conflicting identity",
            external_id=UUID(self.ledger.external_id).hex, last_seen_at=self.observed,
        )
        self.assert_blocked("customer_ledger_identity_ambiguous")
        duplicate.delete()
        self.customer.import_status = "REVIEW"
        self.customer.save(update_fields=["import_status"])
        self.assert_blocked("customer_ledger_not_verified")
        self.customer.import_status = "MISSING"
        self.customer.save(update_fields=["import_status"])
        self.assert_blocked("customer_ledger_not_verified")
        self.customer.import_status = "ACTIVE"
        self.customer.address = "Locally changed accounting address"
        self.customer.save(update_fields=["import_status", "address"])
        TallyLedger.objects.filter(pk=self.ledger.pk).update(address="Verified ledger address")
        self.assert_blocked("customer_accounting_conflict")
        pending = Customer.objects.create(company=self.brand, dataset=self.a, name="Pending local buyer")
        self.order = Order.objects.create(customer=pending, dataset=self.a, status="PENDING")
        self.assert_blocked("customer_ledger_not_verified")
        unlinked = self.imported_ledger("Reverse-only buyer", "Sundry Debtors")
        unlinked.customer = pending
        unlinked.save(update_fields=["customer"])
        self.assert_blocked("customer_ledger_not_verified")

    def test_tax_configuration_and_stock_authorization(self):
        del self.config["sales_ledger_id"]
        self.save_config()
        self.assert_blocked("sales_ledger_unverified")
        self.config.update(sales_ledger_id=self.ledger.pk, sales_ledger=self.ledger.name)
        del self.config["voucher_type_id"]
        self.save_config()
        self.assert_blocked("sales_ledger_classification_invalid")
        self.assert_blocked("voucher_type_unverified")

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_resolved_tax_rules_and_stock_conflict(self):
        TallyMappingRule.objects.create(
            company=self.brand, connection=self.first, rule_name="Shirt mapping",
            stock_master=self.stock_master,
        )
        for tax in self.config["tax_ledgers"]:
            TallyGstRate.objects.create(
                company=self.brand, connection=self.first, stock_master=self.stock_master,
                component=tax["kind"], rate=tax["rate"], source="STOCK_ITEM",
                effective_from=(self.now - timedelta(days=1)).date(), last_seen_at=self.observed,
            )
            TallyTaxLedgerRule.objects.create(
                company=self.brand, connection=self.first, rule_name=tax["kind"], tax_kind=tax["kind"],
                ledger_id=tax["ledger_id"], rate_thresholds=[{"min_rate": 0, "max_rate": 10}],
            )
        found = self.readiness()
        self.assertTrue(found["ready"], found["blocking"])
        self.assertEqual(Decimal(found["total"]), 17850)
        replacement = self.master("Different stock target")
        TallyMappingRule.objects.filter(connection=self.first).update(stock_master=replacement)
        self.assert_blocked("mapping_rule_ambiguous")

    def test_stock_effect_requires_scoped_authorization_even_with_config_flag(self):
        self.config.update(invoice_representation="INVENTORY", tally_stock_deduction_allowed=True, unit="pcs")
        self.save_config()
        self.assert_blocked("tally_stock_deduction_not_allowed")
        auth = TallyStockDeductionAuthorization.objects.create(
            company=self.brand, connection=self.first, is_authorized=True, risk_acknowledged=True,
            authorized_at=self.now, authorized_by=self.admin,
        )
        self.assertTrue(self.readiness()["ready"])
        TallyStockDeductionAuthorization.objects.filter(pk=auth.pk).update(is_authorized=False)
        self.assert_blocked("tally_stock_deduction_not_allowed")

    def test_revocation_and_revision_cannot_be_rescued_by_recent_evidence(self):
        bootstrap_observed_at = self.readiness()["freshness"]["company_identity"][0]["observed_at"]
        self.observe(self.first, self.admin, self.first.agent, uuid4())
        self.assert_blocked("company_identity_mismatch")
        self.observe(self.first, self.admin, self.first.agent, self.a.verified_tally_company_guid)
        refreshed = self.readiness()
        self.assertTrue(refreshed["ready"], refreshed["blocking"])
        self.assertNotEqual(refreshed["freshness"]["company_identity"][0]["observed_at"], bootstrap_observed_at)
        old_context = operating_context(self.brand.pk)
        advance_workspace_revision(tenant=self.brand, expected_revision=1)
        self.assert_blocked("workspace_changed", context=old_context)
        self.assert_blocked("verification_missing")  # The completed run has old provenance.
        agent = self.first.agent
        agent.revoked_at = timezone.now()
        agent.save(update_fields=["revoked_at"])
        self.assert_blocked("connector_authorization_revoked")

    def test_detached_generation_preserves_mappings_and_requires_new_verification(self):
        self.order.status = "DISPATCHED"
        self.order.save(update_fields=["status"])
        retired = self.retire_current(self.first, 1)
        prepared, _, _ = self.prepare(retired, proposed_guid=self.a.verified_tally_company_guid)
        capture = self.projection(prepared, restore=True)
        self.activate(authorize_activation(**self.scope(prepared, capture)), capture, "RESTORE")
        self.mapping.refresh_from_db()
        self.assertEqual(self.mapping.mapping_status, "VERIFIED")
        self.assertEqual(self.mapping.connection_id, self.first.pk)
        self.assertEqual(TallyStockMasterConfiguration.objects.filter(company=self.brand).count(), 1)
        found = self.readiness()
        self.assertFalse(found["ready"])
        self.assertNotEqual(found["connection_id"], self.first.pk)
        response = self.admin_api().get(f"/api/tally/stock-master-configurations/{self.mapping.pk}/", **headers(self.brand))
        self.assertEqual(response.status_code, 404)

    def test_mapping_concurrent_creates_have_one_winner(self):
        def add():
            return self.admin_api().post("/api/tally/stock-master-configurations/", {
                "connection": self.first.pk, "description": "Synthetic category",
                "category": "One winner", "hsn": "6105", "unit": "pcs",
            }, format="json", **headers(self.brand))

        first, second = self.race(add, add)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertIn(second.status_code, (400, 409), second.data)
        self.assertEqual(TallyStockMasterConfiguration.objects.filter(connection=self.first, category="One winner").count(), 1)

    def test_other_brand_writes_do_not_change_readiness_or_expose_orders(self):
        tenant = Brand.objects.create(name="Other synthetic Brand")
        customer = Customer.objects.create(company=tenant, name="Standalone buyer")
        order = Order.objects.create(customer=customer)
        standalone = operating_context(tenant.pk)
        self.assertTrue(dispatch_accounting_readiness(standalone, order.pk, {})["ready"])
        hidden = dispatch_accounting_readiness(standalone, self.order.pk, {})
        self.assertEqual([issue["code"] for issue in hidden["blocking"]], ["order_outside_workspace"])
        technical = TallyCompanyConnection.objects.create(company=tenant, external_id="foreign")
        foreign = TallyStockMaster.objects.create(
            company=tenant, connection=technical, name=self.stock_master.name, external_id=self.stock_master.external_id,
            guid=self.stock_master.guid, hsn="6105", unit="pcs",
        )
        response = self.admin_api().post(
            f"/api/tally/stock-master-configurations/{self.mapping.pk}/verify/",
            {"stock_master": foreign.pk}, format="json", **headers(self.brand),
        )
        self.assertEqual(response.status_code, 404)

        def edit_foreign():
            close_old_connections()
            try:
                with commercial_operation(tenant.pk):
                    TallyStockMasterConfiguration.objects.create(
                        company=tenant, connection=technical, category="Shirts", description=foreign.name,
                        verified_stock_master=foreign, verified_tally_identity=foreign.external_id,
                        hsn="6105", unit="pcs", mapping_status="VERIFIED",
                    )
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as worker, commercial_operation(self.brand.pk):
            worker.submit(edit_foreign).result(timeout=10)
            found = self.readiness()
            self.assertTrue(found["ready"], found["blocking"])
            self.assertEqual(found["lines"][0]["stock_master_id"], self.stock_master.pk)

    def test_brand_lock_serializes_mutations_and_requires_a_fresh_decision(self):
        def read():
            with commercial_operation(self.brand.pk):
                return self.readiness()["ready"]

        authorized = operating_context(self.brand.pk)
        changes = [
            (self.mapping, "mapping_status", "UNVERIFIED", "stock_mapping_unverified"),
            (self.stock_master, "hsn", "", "stock_master_hsn_invalid"),
            (self.customer, "import_status", "REVIEW", "customer_ledger_not_verified"),
            (self.first, "accounting_config_state", "NEEDS_REVIEW", "accounting_config_unverified"),
        ]
        for instance, field, changed, code in changes:
            with self.subTest(code=code):
                row = type(instance).objects.filter(pk=instance.pk)

                def edit():
                    with commercial_operation(self.brand.pk):
                        row.update(**{field: changed})

                before, _ = self.race(read, edit)
                self.assertTrue(before)
                self.assert_blocked(code)
                row.update(**{field: getattr(instance, field)})

        before, _ = self.race(
            read, lambda: advance_workspace_revision(tenant=self.brand, expected_revision=1),
        )
        self.assertTrue(before)
        self.assert_blocked("workspace_changed", context=authorized)

    def test_master_refresh_does_not_keep_withdrawn_hsn_and_unit(self):
        TallyGstRate.objects.create(
            company=self.brand, connection=self.first, stock_master=self.stock_master,
            component="IGST", rate=5, source="STOCK_ITEM", effective_from=self.now.date(),
        )
        upsert_stock_masters(self.run, [{
            "external_id": self.stock_master.external_id, "guid": self.stock_master.guid,
            "name": self.stock_master.name, "hsn": "", "unit": "",
        }])
        self.stock_master.refresh_from_db()
        self.assertEqual((self.stock_master.hsn, self.stock_master.unit), ("", ""))
        self.assertFalse(self.stock_master.gst_rates.exists())
        self.assert_blocked("stock_master_hsn_invalid")

    def fresh_order(self):
        order = Order.objects.create(customer=self.customer, dataset=self.a, status="PACKED")
        fields = (
            "item", "variant", "size_group", "item_type", "item_name", "item_price", "variant_image",
            "size", "quantity", "packed_quantity", "stock_reserved",
        )
        self.lines = [
            OrderItem.objects.create(order=order, **{field: getattr(line, field) for field in fields})
            for line in self.lines
        ]
        self.order = order
        return order

    def dispatch_api(self, data=None, policy="default"):
        policy = self.freshness if policy == "default" else policy
        with override_settings(TALLY_DISPATCH_FRESHNESS_POLICY=policy):
            return self.admin_api().post(
                f"/api/orders/{self.order.pk}/dispatch/", data or {}, format="json", **headers(self.brand),
            )

    @skipUnless(db_connection.vendor == "postgresql" and os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"),
                "requires independent disposable PostgreSQL sessions")
    def test_independent_draft_orders_and_reservations_commit_while_held(self):
        from apps.agents.models import Agent, AgentItem
        from apps.orders.serializers import OrderSerializer
        from apps.sync.models import PendingPublicationChanges, SyncChange
        from .contention_rehearsal import commit_while_held

        second_agent = Agent.objects.create(user=fixtures.user(self.brand, "independent-order-agent", role="AGENT"))
        second_customer = Customer.objects.create(
            company=self.brand, dataset=self.a, agent=second_agent, name="Independent second buyer",
        )
        customers = (self.customer, second_customer)
        actors = (self.agent.user, second_agent.user)

        def post(index, path, body):
            return self.admin_api(actors[index]).post(path, body, format="json", **headers(self.brand))

        def create(index):
            return post(index, "/api/orders/", {"customer": customers[index].pk})

        with self.subTest(operation="draft creation"):
            first, second = commit_while_held("same company, independent draft creation",
                                              lambda: create(0), lambda: create(1))
            self.assertEqual((first.status_code, second.status_code), (201, 201))
            ids = (first.data["id"], second.data["id"])
            self.assertNotEqual(*ids)
            self.assertEqual(list(Order.objects.filter(pk__in=ids).order_by("customer_id").values_list(
                "customer_id", "created_by_id", "dataset_id",
            )), [(customer.pk, actor.pk, self.a.pk) for customer, actor in zip(customers, actors, strict=True)])
            self.assertEqual(SyncChange.objects.filter(entity="order", entity_id__in=[str(pk) for pk in ids],
                                                      action="created").count(), 2)

        orders = Order.objects.filter(dataset=self.a).count()
        before_changes = SyncChange.objects.filter(company_id=self.brand.pk).count()
        with mock.patch.object(OrderSerializer, "to_representation", side_effect=ValidationError("Rejected after save")):
            self.assertEqual(create(0).status_code, 400)
        self.assertEqual(Order.objects.filter(dataset=self.a).count(), orders)
        self.assertEqual(SyncChange.objects.filter(company_id=self.brand.pk).count(), before_changes)
        self.assertFalse(PendingPublicationChanges.objects.filter(company_id=self.brand.pk).exists())

        with self.subTest(operation="distinct stock reservations"):
            drafts, variants, stocks = [], [], []
            for index, agent in enumerate((self.agent, second_agent)):
                draft = create(index)
                self.assertEqual(draft.status_code, 201, draft.data)
                drafts.append(draft.data["id"])
                item = Item.objects.create(brand=self.brand, name=f"Independent stock {index}", price=25, type="gents")
                variant = ItemVariant.objects.create(item=item)
                variants.append(variant)
                stocks.append(ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=2))
                AgentItem.objects.create(agent=agent, variant=variant)

            def reserve(index):
                return post(index, f"/api/orders/{drafts[index]}/add-item/", {
                    "qr_code": str(variants[index].qr_code), "size_group": "M,L,XL", "quantity": 1,
                })

            first, second = commit_while_held("same company, different orders and stock",
                                              lambda: reserve(0), lambda: reserve(1))
            self.assertEqual((first.status_code, second.status_code), (201, 201))
            self.assertEqual(OrderItem.objects.filter(order_id__in=drafts, stock_reserved=True).count(), 2)
            for stock in stocks:
                stock.refresh_from_db()
                self.assertEqual(stock.stock, 1)

    @skipUnless(db_connection.vendor == "postgresql" and os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"),
                "requires independent disposable PostgreSQL sessions")
    def test_reservation_and_dispatch_commit_during_financial_capture(self):
        from apps.agents.models import AgentItem
        from . import test_financial_capture as finance
        from .contention_rehearsal import commit_while_held

        self.as_of = self.now - timedelta(minutes=1)
        item = Item.objects.create(brand=self.brand, name="Independent reservation", price=25, type="gents")
        variant = ItemVariant.objects.create(item=item)
        stock = ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=2)
        AgentItem.objects.create(agent=self.agent, variant=variant)
        draft = self.workflow_call("post", "/api/orders/", {"customer": self.customer.pk},
                                   actor=self.agent.user, status=201)["id"]

        def stage(amount):
            run = self.start_payload(self.make_capture())
            self.assertEqual(finance.FinancialCaptureTests.batch(self, run, [self.row(amount)]).status_code, 200)
            return run

        run = stage("53.00")
        def reserve(order_id=draft):
            return self.admin_api(self.agent.user).post(f"/api/orders/{order_id}/add-item/", {
                "qr_code": str(variant.qr_code), "size_group": "M,L,XL", "quantity": 1,
            }, format="json", **headers(self.brand))
        finalized, reserved = commit_while_held("balance publication and stock reservation",
                                               lambda: self.endpoint(run, "finalize"), reserve)
        self.assertEqual((finalized.status_code, reserved.status_code), (200, 201), reserved.data)
        stock.refresh_from_db()
        self.assertEqual(stock.stock, 1)
        first, second = [
            self.workflow_call("post", "/api/orders/", {"customer": self.customer.pk},
                               actor=self.agent.user, status=201)["id"] for _ in range(2)
        ]
        won, insufficient = commit_while_held("two orders compete for the last stock set",
            lambda: reserve(first), lambda: reserve(second), conflict=True)
        self.assertEqual(won.status_code, 201, won.data)
        self.assertEqual(insufficient.status_code, 400, insufficient.data)
        stock.refresh_from_db()
        self.assertEqual(stock.stock, 0)
        self.fresh_order()
        run = stage("54.00")
        finalized, dispatched = commit_while_held("balance publication and valid dispatch",
                                                 lambda: self.endpoint(run, "finalize"), self.dispatch_api)
        self.assertEqual(finalized.status_code, 200, finalized.data)
        self.assertEqual(dispatched.status_code, 200, dispatched.data)
        self.assertEqual(DispatchInvoice.objects.filter(original_order=self.order).count(), 1)
        stock.refresh_from_db()
        self.assertEqual(stock.stock, 0)

    @skipUnless(db_connection.vendor == "postgresql" and os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"),
                "requires independent disposable PostgreSQL sessions")
    def test_three_agent_order_lifecycles_commit_during_financial_capture(self):
        from apps.agents.models import Agent, AgentItem
        from apps.orders import views as order_views
        from .contention_rehearsal import commit_while_held
        from .models import TallyAgentGroupAssignment
        from .test_financial_capture import FinancialCaptureTests

        customers = [self.customer]
        agents = [self.agent]
        self.assignment.include_nested = False
        self.assignment.save(update_fields=["include_nested"])
        for number in (2, 3):
            agent = Agent.objects.create(user=fixtures.user(self.brand, f"lifecycle-agent-{number}", role="AGENT"))
            ledger = self.imported_ledger(f"Lifecycle Buyer {number}", f"Lifecycle Debtors {number}")
            group = ledger.parent_group
            group.parent = self.group
            group.path = f"{self.group.path} > {group.name}"
            group.save(update_fields=["parent", "path"])
            customer = Customer.objects.create(
                company=self.brand, dataset=self.a, agent=agent, name=ledger.name, source="TALLY",
                tally_ledger=ledger, tally_ancestry=[group.pk, self.group.pk], import_status="ACTIVE",
                tally_synced_at=self.observed, state="Maharashtra", state_code="27", gst_registration_type="UNREGISTERED",
            )
            ledger.is_customer = True
            ledger.party_type = "CUSTOMER"
            ledger.customer = customer
            ledger.group_path = group.path
            ledger.save(update_fields=["is_customer", "party_type", "customer", "group_path"])
            TallyAgentGroupAssignment.objects.create(company=self.brand, group=group, agent=agent)
            agents.append(agent)
            customers.append(customer)

        variants = []
        for index, agent in enumerate(agents):
            variants.append([])
            for line in (1, 2):
                item = Item.objects.create(brand=self.brand, name=f"Lifecycle item {index}-{line}",
                                           item_type=size_chart(self.brand, 'Shirts'), price=25, type="gents")
                variant = ItemVariant.objects.create(item=item)
                ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=2)
                AgentItem.objects.create(agent=agent, variant=variant)
                variants[index].append(variant)

        def parallel(action, inputs):
            gate = Barrier(len(inputs))

            def worker(index):
                try:
                    gate.wait(10)
                    return action(index)
                finally:
                    db_connection.close()

            with ThreadPoolExecutor(max_workers=len(inputs)) as pool:
                futures = [pool.submit(worker, index) for index in inputs]
                return [future.result(timeout=12) for future in futures]

        def post(index, url, payload=None):
            return self.admin_api(agents[index].user).post(url, payload or {}, format="json", **headers(self.brand))

        def drive_orders():
            indices = list(range(len(agents)))
            opened = parallel(lambda index: post(index, "/api/orders/", {"customer": customers[index].pk}), indices)
            self.assertEqual([row.status_code for row in opened], [201] * 3, [row.data for row in opened])
            ids = [row.data["id"] for row in opened]
            self.assertEqual(len(set(ids)), 3)

            def reserve(index, line):
                return post(index, f"/api/orders/{ids[index]}/add-item/", {
                    "qr_code": str(variants[index][line].qr_code), "size_group": "M,L,XL", "quantity": 1,
                })

            deduct = order_views._deduct_stock_for_item

            def interrupted(line):
                deduct(line)
                raise ValidationError("Interrupted after stock deduction")

            with mock.patch.object(order_views, "_deduct_stock_for_item", side_effect=interrupted):
                self.assertEqual(reserve(0, 0).status_code, 400)
            self.assertFalse(OrderItem.objects.filter(order_id=ids[0]).exists())
            self.assertEqual(variants[0][0].sizes.get().stock, 2)
            for line in (0, 1):
                self.assertEqual([r.status_code for r in parallel(lambda i: reserve(i, line), indices)], [201] * 3)

            submit = parallel(lambda i: post(i, f"/api/orders/{ids[i]}/place-order/"), indices * 2)
            for original, replay in zip(submit[:3], submit[3:], strict=True):
                statuses = sorted((original.status_code, replay.status_code))
                self.assertIn(statuses, ([200, 400], [200, 409]))
            pending = self.admin_api().get("/api/orders/", {"status": "PENDING"}, **headers(self.brand)).data["results"]
            self.assertTrue(set(ids).issubset({row["id"] for row in pending}))
            self.assertEqual(Order.objects.filter(pk__in=ids, status="PENDING").count(), 3)

            def edit(index):
                self.assertEqual(post(index, f"/api/orders/{ids[index]}/start-edit/").status_code, 200)
                return post(index, f"/api/orders/{ids[index]}/save-edit/", {"notes": f"Concurrent edit {index}"})

            self.assertEqual([r.status_code for r in parallel(edit, indices)], [200] * 3)
            self.assertEqual(OrderItem.objects.filter(order_id__in=ids, stock_reserved=True).count(), 6)

            def pack_and_dispatch(index):
                order = Order.objects.get(pk=ids[index])
                self.workflow_pack(order, full=True)
                return self.admin_api().post(f"/api/orders/{order.pk}/dispatch/", {}, format="json", **headers(self.brand))

            dispatched = parallel(pack_and_dispatch, indices)
            self.assertEqual([r.status_code for r in dispatched], [200] * 3, [r.data for r in dispatched])
            self.assertEqual(Order.objects.filter(pk__in=ids, status="DISPATCHED").count(), 3)
            self.assertEqual(DispatchInvoice.objects.filter(dispatch_order_id__in=ids).count(), 3)
            self.assertEqual(list(ItemVariantSize.objects.filter(
                item_variant__in=[variant for group in variants for variant in group],
            ).values_list("stock", flat=True)), [1] * 6)
            return dispatched[0]

        self.as_of = self.now - timedelta(minutes=1)
        capture = self.start_payload(self.make_capture())
        _, unrelated = FinancialCaptureTests.linked_customer(self, "Independent financial observation")
        self.assertEqual(FinancialCaptureTests.batch(self, capture, [self.row("71.00", ledger=unrelated)]).status_code, 200)
        with mock.patch("apps.orders.views.notify_user_safely"), override_settings(
            TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness,
        ):
            result, dispatched = commit_while_held("three complete agent orders during outstanding finalization",
                                                  lambda: self.endpoint(capture, "finalize"), drive_orders)
        self.assertEqual((result.status_code, dispatched.status_code), (200, 200))

    @skipUnless(db_connection.vendor == "postgresql" and os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"),
                "requires independent disposable PostgreSQL sessions")
    def test_automatic_approval_ignores_reports_and_holds_conflicting_ledger(self):
        from .contention_rehearsal import commit_while_held
        from .financial_reporting import FinancialReports

        self.optional_policy(approval_policy="AUTO", auto_sync=False)
        self.fresh_order()
        original = FinancialReports._report

        def held_report(signal):
            def report(view, *args, **kwargs):
                result = original(view, *args, **kwargs)
                signal()
                return result

            with mock.patch.object(FinancialReports, "_report", report):
                return self.admin_api().get("/api/tally/outstanding/summary/", {"report": "financial"}, **headers(self.brand))

        with self.optional_settings():
            report, response = commit_while_held("financial report and automatic approval",
                held_report, self.dispatch_api, report=True)
            self.assertEqual((report.status_code, response.status_code), (200, 200), response.data)
            invoice = DispatchInvoice.objects.get(pk=response.data["invoice_id"])
            self.assertEqual(invoice.review_status, "APPROVED")
            self.assertTrue(invoice.approved_tally_snapshot)

            self.fresh_order()
            _, response = commit_while_held("automatic approval and locked customer ledger",
                lambda: TallyLedger.objects.select_for_update().get(pk=self.ledger.pk), self.dispatch_api)
            self.assertEqual(response.status_code, 200, response.data)
            held = DispatchInvoice.objects.get(pk=response.data["invoice_id"])
            self.assertEqual(held.review_status, "AWAITING_REVIEW")
            self.assertFalse(held.approved_tally_snapshot)
            self.assertEqual(DispatchInvoiceAudit.objects.get(invoice=held, action="AUTO_APPROVAL_HELD")
                             .details["blocking"]["code"], "accounting_evidence_busy")

    def dispatch_state(self):
        return {
            "orders": list(Order.objects.order_by("pk").values()),
            "items": list(OrderItem.objects.order_by("pk").values()),
            "stock": list(ItemVariantSize.objects.order_by("pk").values()),
            "invoices": list(DispatchInvoice.objects.order_by("pk").values()),
            "logs": list(OrderLog.objects.order_by("pk").values()),
            "jobs": list(TallyInvoiceSyncJob.objects.order_by("pk").values()),
        }

    def assert_dispatch_blocked(self, code, *, policy="default", data=None, expected_status=409):
        before = self.dispatch_state()
        with mock.patch("apps.orders.views.notify_user_safely") as notify:
            response = self.dispatch_api(data, policy)
        self.assertEqual(response.status_code, expected_status, response.data)
        self.assertIn(code, {row["code"] for row in response.data["blocking"]}, response.data)
        self.assertEqual(self.dispatch_state(), before)
        notify.assert_not_called()
        self.assertEqual(DispatchInvoice.objects.get(pk=self.invoice.pk).item_snapshot, self.invoice.item_snapshot)
        return response

    def test_full_dispatch_enforces_policy_and_invoices_only_selected_sets(self):
        self.fresh_order()
        before = self.dispatch_state()
        response = self.dispatch_api()
        self.assertEqual(response.status_code, 200, response.data)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "DISPATCHED")
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        selected = {row["order_item_id"]: row["quantity"] for row in invoice.item_snapshot}
        self.assertEqual(
            selected, {item.pk: item.packed_quantity // (3 if item.size_group == "M,L,XL" else 1)
                       for item in self.lines},
        )
        self.assertEqual(Decimal(invoice.subtotal), Decimal("17000"))
        pieces = sum(Decimal(row["quantity"]) * Decimal(row["piece_count"]) for row in invoice.item_snapshot)
        self.assertEqual(pieces, 50)
        after = self.dispatch_state()
        self.assertEqual(after["stock"], before["stock"])
        self.assertEqual(after["jobs"], before["jobs"])
        self.assertEqual(DispatchInvoice.objects.get(pk=self.invoice.pk).item_snapshot, self.invoice.item_snapshot)

    def test_dispatch_remembers_sales_ledger_and_approval_keeps_each_invoice_choice(self):
        self.optional_policy()
        self.fresh_order()
        sales = self.imported_ledger("Customer-specific Sales", "Sales Accounts")
        default_id = self.config["sales_ledger_id"]
        voucher = TallyVoucherType.objects.create(company=self.brand, connection=self.first, name="Sales",
            external_id=str(uuid4()), numbering_method="Automatic", is_inventory_voucher=True, last_seen_at=self.observed)
        receipt = TallyVoucherType.objects.create(company=self.brand, connection=self.first, name="Receipt",
            external_id=str(uuid4()), numbering_method="Automatic", is_inventory_voucher=True, last_seen_at=self.observed)

        def options():
            return self.admin_api().get(f"/api/orders/{self.order.pk}/dispatch-sales-ledgers/", **headers(self.brand))

        initial = options()
        self.assertEqual(initial.status_code, 200, initial.data)
        self.assertEqual(initial.data["default_ledger_id"], default_id)
        self.assertIsNone(initial.data["saved_ledger"])
        self.assertIn({"id": sales.pk, "name": sales.name}, initial.data["ledgers"])
        self.assertIn({"id": voucher.pk, "name": "Sales"}, initial.data["voucher_types"])
        self.assertNotIn(receipt.pk, {row["id"] for row in initial.data["voucher_types"]})
        self.assertNotIn(self.ledger.pk, {row["id"] for row in initial.data["ledgers"]})
        self.assertGreaterEqual(self.dispatch_api({"sales_ledger_id": self.ledger.pk}).status_code, 400)
        self.assertGreaterEqual(self.dispatch_api({"voucher_type_id": receipt.pk}).status_code, 400)
        self.assertFalse(TallyCustomerSalesLedger.objects.filter(customer=self.customer).exists())

        with self.optional_settings():
            first = self.dispatch_api({"sales_ledger_id": sales.pk, "voucher_type_id": voucher.pk})
            self.assertEqual(first.status_code, 200, first.data)
            invoice = DispatchInvoice.objects.get(pk=first.data["invoice_id"])
            review = self.admin_api().get(f"/api/orders/invoices/{invoice.pk}/", **headers(self.brand))
            self.assertEqual(review.data["tally_mapping"]["sales_ledger_name"], sales.name)
            self.assertEqual(review.data["tally_mapping"]["voucher_type_name"], voucher.name)

            self.fresh_order()
            self.assertEqual(options().data["saved_ledger"], {"id": sales.pk, "name": sales.name})
            self.assertEqual(options().data["saved_voucher_type"], {"id": voucher.pk, "name": "Sales"})
            second = self.dispatch_api()
            self.assertEqual(second.status_code, 200, second.data)
            later = DispatchInvoice.objects.get(pk=second.data["invoice_id"])

            # A later preference change cannot redirect a previously dispatched invoice.
            TallyCustomerSalesLedger.objects.filter(customer=self.customer).update(
                ledger_id=default_id, voucher_type_id=self.config["voucher_type_id"],
            )
            for saved_invoice in (invoice, later):
                response = self.approve(saved_invoice)
                self.assertEqual(response.status_code, 200, response.data)
                job = saved_invoice.tally_sync_jobs.get()
                self.assertEqual(job.invoice_snapshot["accounting_config"]["sales_ledger_id"], sales.pk)
                self.assertEqual(job.invoice_snapshot["accounting_config"]["voucher_type_id"], voucher.pk)
                self.assertEqual(job.invoice_snapshot["approval_facts"]["voucher"]["id"], voucher.pk)
                self.assertEqual(job.invoice_snapshot["approval_facts"]["ledger_id"], self.ledger.pk)

        self.fresh_order()
        fallback = TallyLedger.objects.get(pk=default_id)
        fallback.parent_group = self.group
        fallback.group_path = self.group.name
        fallback.save(update_fields=["parent_group", "group_path"])
        self.assertIsNone(options().data["saved_ledger"])
        self.assertGreaterEqual(self.dispatch_api().status_code, 400)
        self.assertEqual(TallyCustomerSalesLedger.objects.get(customer=self.customer).ledger_id, default_id)

    def test_partial_dispatch_excludes_unshipped_unmapped_line(self):
        self.fresh_order()
        extra = self.order_line("Unshipped design", "Unmapped shirts", 300, 10)
        OrderItem.objects.filter(pk=extra.pk).update(packed_quantity=0)
        before = self.dispatch_state()
        response = self.dispatch_api({"dispatch_type": "partial"})
        self.assertEqual(response.status_code, 200, response.data)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        self.assertNotIn(extra.pk, {row["order_item_id"] for row in invoice.item_snapshot})
        self.assertEqual(Decimal(invoice.subtotal), Decimal("17000"))
        remainder = Order.objects.get(pk=response.data["remaining_order_id"])
        self.assertEqual(remainder.status, "PENDING")
        self.assertTrue(remainder.items.filter(item_name="Unshipped design").exists())
        after = self.dispatch_state()
        self.assertEqual(after["stock"], before["stock"])
        self.assertEqual(after["jobs"], before["jobs"])

    def test_approval_freezes_dispatch_evidence_without_current_re_resolution(self):
        self.fresh_order()
        self.assertEqual(self.dispatch_api().status_code, 200)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        evidence = invoice.item_snapshot[0]["dispatch_evidence"]
        self.assertEqual(evidence["connection_id"], self.first.pk)
        identity = evidence["line"]["verified_tally_stock_identity"]
        self.assertEqual(identity, self.mapping.verified_stock_master.external_id)

        response = self.approve(invoice)
        self.assertEqual(response.status_code, 200, response.data)
        invoice.refresh_from_db()
        self.assertEqual(invoice.item_snapshot[0]["verified_tally_stock_identity"], identity)
        self.assertEqual(
            invoice.approved_tally_snapshot["grouped_lines"][0]["verified_tally_stock_identity"],
            identity,
        )

    def test_approval_rejects_changed_config_after_dispatch(self):
        self.fresh_order()
        self.assertEqual(self.dispatch_api().status_code, 200)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        snapshot_before = invoice.item_snapshot

        replacement = self.master("Replacement shared stock")
        self.config = dict(self.config)
        self.config["invoice_stock_master_id"] = replacement.pk
        self.config["invoice_stock_master_name"] = replacement.name
        self.save_config()

        response = self.admin_api().post(
            f"/api/orders/invoices/{invoice.pk}/", {}, format="json", **headers(self.brand),
        )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("dispatch_evidence_config_changed", str(response.data))
        invoice.refresh_from_db()
        self.assertEqual(invoice.review_status, "AWAITING_REVIEW")
        self.assertEqual(invoice.item_snapshot, snapshot_before)

    def test_refresh_of_unapproved_dispatch_keeps_order_lines_and_requires_separate_approval(self):
        self.fresh_order()
        self.assertEqual(self.dispatch_api().status_code, 200)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        previous = invoice.item_snapshot
        self.config = {**self.config, "stock_neutrality_verified": True}
        self.save_config()
        path = f"/api/orders/invoices/{invoice.pk}/"
        with self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            refreshed = self.admin_api().post(path, {"action": "refresh_accounting"}, format="json", **headers(self.brand))
            self.assertEqual(refreshed.status_code, 200, refreshed.data)
            invoice.refresh_from_db()
            self.assertEqual(invoice.review_status, "AWAITING_REVIEW")
            self.assertFalse(invoice.tally_sync_jobs.exists())
            self.assertEqual(invoice.audit_events.get(action="INVOICE_ACCOUNTING_REFRESHED").details["previous_dispatch_items"], previous)
            self.assertEqual(
                [{k: v for k, v in item.items() if k != "dispatch_evidence"} for item in invoice.item_snapshot],
                [{k: v for k, v in item.items() if k != "dispatch_evidence"} for item in previous],
            )
            approved = self.approve(invoice)
            self.assertEqual(approved.status_code, 200, approved.data)
            rejected = self.admin_api().post(path, {"action": "refresh_accounting"}, format="json", **headers(self.brand))
            self.assertEqual(rejected.status_code, 400, rejected.data)

    def test_missing_freshness_policy_blocks_without_mutations(self):
        self.fresh_order()
        response = self.assert_dispatch_blocked("verification_policy_unavailable", policy=None)
        self.assertEqual(response.data["code"], "accounting_readiness_blocked")

    def test_unsynchronized_customer_blocks_dispatch(self):
        self.fresh_order()
        Customer.objects.filter(pk=self.customer.pk).update(import_status="PENDING")
        self.assert_dispatch_blocked("customer_ledger_not_verified")

    def test_missing_mapping_blocks_full_dispatch(self):
        self.fresh_order()
        self.order_line("Unmapped design", "Unmapped shirts", 300, 10)
        self.assert_dispatch_blocked("category_mapping_missing")

    def test_dispatch_uses_verified_default_stock_item_from_invoice_setup(self):
        self.fresh_order()
        self.mapping_for("", self.stock_master)
        self.config["invoice_stock_master_id"] = self.stock_master.pk
        self.save_config()
        extra_line = self.order_line("Unmapped design", "Unmapped shirts", 300, 10)
        response = self.dispatch_api()
        self.assertEqual(response.status_code, 200, response.data)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        item = next(row for row in invoice.item_snapshot if row["order_item_id"] == extra_line.pk)
        self.assertEqual(item["dispatch_evidence"]["line"]["stock_master_id"], self.stock_master.pk)

    def test_dispatch_freezes_verified_gst_voucher_class_for_selected_sales_type(self):
        self.fresh_order()
        voucher = TallyVoucherType.objects.get(pk=self.config["voucher_type_id"])
        self.config.update(invoice_representation="INVENTORY", invoice_tax_mode="NORMAL_GST",
                           unit="pcs", tally_stock_deduction_allowed=True)
        self.save_config()
        TallyStockDeductionAuthorization.objects.create(
            company=self.brand, connection=self.first, is_authorized=True, authorized_by=self.admin,
            authorized_at=self.now, risk_acknowledged=True,
        )
        proof = {"name": "5%", "sales_ledger": self.config["sales_ledger"],
                 "tax_ledgers": [row["ledger"] for row in self.config["tax_ledgers"] if row["kind"] in {"CGST", "SGST"}]}
        source = {"epoch": "fixture-epoch", "voucher_type": voucher.name, "reference_sha256": "a" * 64,
                  "provider_sha256": "b" * 64, "classes": [proof]}
        cash = TallyVoucherType.objects.create(
            company=self.brand, connection=self.first, external_id=str(uuid4()), name="Cash sale subtype",
            numbering_method="Automatic", last_seen_at=self.observed,
        )
        catalog = {
            "epoch": source["epoch"], "reference_sha256": "c" * 64, "provider_sha256": "d" * 64,
            "types": {
                voucher.external_id: {"name": voucher.name, "classes": ["5%", "18%"]},
                cash.external_id: {"name": cash.name, "classes": ["12%"]},
            },
        }
        scope = {"commercial_testing_brand": self.brand.pk, "connection": self.first.pk,
                 "company_guid": str(self.first.dataset_observed_guid),
                 "dataset": self.a.pk, "epoch": source["epoch"], "workspace_revision": operating_context(self.brand.pk).provenance,
                 "dispatch_sales_voucher_catalog": catalog,
                 "dispatch_sales_voucher_classes": {voucher.external_id: source}}
        with self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=scope,
                           TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            options = self.admin_api().get(f"/api/orders/{self.order.pk}/dispatch-sales-ledgers/", **headers(self.brand))
            self.assertEqual(options.status_code, 200, options.data)
            self.assertEqual(options.data["party_ledger"], self.ledger.name)
            self.assertIn({"id": voucher.pk, "name": voucher.name,
                           "classes": [{"name": "5%", "sales_ledger": proof["sales_ledger"],
                                        "tax_ledgers": sorted(proof["tax_ledgers"])},
                                       {"name": "18%", "selectable": False}]},
                          options.data["voucher_types"])
            self.assertIn({"id": cash.pk, "name": cash.name, "classes": [{"name": "12%", "selectable": False}]},
                          options.data["voucher_types"])
            selections = {"voucher_type_id": voucher.pk, "sales_ledger_id": self.config["sales_ledger_id"]}
            rejected = self.dispatch_api({**selections, "voucher_class": "18%"})
            self.assertIn("voucher_class_unverified", str(rejected.data))
            response = self.dispatch_api({**selections, "voucher_class": "5%"})
            self.assertEqual(response.status_code, 200, response.data)
            invoice = DispatchInvoice.objects.get(pk=response.data["invoice_id"])
            reviewed = self.approve(invoice)
            self.assertEqual(reviewed.status_code, 200, reviewed.data)
            self.assertEqual(reviewed.data["tally_mapping"]["voucher_class"], "5%")
            self.assertEqual(reviewed.data["tally_mapping"]["invoice_representation"], "INVENTORY")
            invoice.refresh_from_db()
            self.assertEqual(approved_accounting(invoice.approved_tally_snapshot)["voucher_class"], "5%")

    def test_recurring_gst_profile_binds_bill_wise_evidence_to_the_party_and_source(self):
        from .services import installed_gst_item_pilot

        stock = self.master("Item chosen in Invoice Setup")
        config = {**self.config, "invoice_representation": "INVENTORY", "invoice_tax_mode": "NORMAL_GST",
                  "sync_intent": "OPTIONAL", "optional_voucher_enabled": True, "invoice_stock_catalog_id": stock.external_id}
        template = {"source_epoch": "fixture-epoch", "voucher_type_id": config["voucher_type_id"],
                    "sales_ledger_id": config["sales_ledger_id"], "stock_identity": stock.external_id,
                    "voucher_class": "5%", "bill_wise": False, "native_voucher_sha256": "a" * 64}
        evidence = {"source_epoch": template["source_epoch"], "bill_wise": True, "provider_sha256": "b" * 64}
        profile = {"prepare": True, "verified_gst_item_profiles": [template],
                   "gst_party_bill_wise": {self.ledger.external_id: evidence}}
        scope = {"optional_sales": profile, "connection": self.first.pk, "company_guid": str(self.first.dataset_observed_guid),
                 "dataset": self.a.pk, "epoch": template["source_epoch"],
                 "workspace_revision": operating_context(self.brand.pk).provenance}
        with (self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=scope),
              mock.patch("apps.tally.services.installed_optional_runtime", return_value=True)):
            exact = installed_gst_item_pilot(self.first, config, party_ledger=self.ledger)
            self.assertTrue(exact["bill_wise"])
            self.assertEqual(exact["party_bill_wise_proof"], {**evidence, "party_identity": self.ledger.external_id})
            self.assertFalse(installed_gst_item_pilot(self.first, config)["bill_wise"])
            evidence["source_epoch"] = "obsolete-epoch"
            self.assertFalse(installed_gst_item_pilot(self.first, config, party_ledger=self.ledger)["bill_wise"])

    def test_verified_interstate_class_supplies_igst_when_invoice_setup_uses_local_tax(self):
        from .dispatch_readiness import verified_gst_class_tax_ledgers

        interstate_tax = self.imported_ledger("IGST 5%", "Duties & Taxes")
        voucher = TallyVoucherType.objects.get(pk=self.config["voucher_type_id"])
        local_taxes = [row for row in self.config["tax_ledgers"] if row["kind"] != "IGST"]
        config = {**self.config, "voucher_class": "5%", "tax_ledgers": local_taxes}
        proof = {"name": "5%", "sales_ledger": config["sales_ledger"], "tax_ledgers": [interstate_tax.name]}
        source = {"epoch": "fixture-epoch", "voucher_type": voucher.name, "reference_sha256": "a" * 64,
                  "provider_sha256": "b" * 64, "classes": [proof]}
        scope = {"commercial_testing_brand": self.brand.pk, "connection": self.first.pk,
                 "dataset": self.a.pk, "epoch": source["epoch"], "workspace_revision": operating_context(self.brand.pk).provenance,
                 "dispatch_sales_voucher_classes": {voucher.external_id: source}}
        pilot = {"intra_state": False, "rates": {"igst_rate": "5.00"}}
        with self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.assertEqual(verified_gst_class_tax_ledgers(self.first, config, pilot), [
                {"ledger": interstate_tax.name, "ledger_id": interstate_tax.pk, "kind": "IGST", "rate": "5.00"},
            ])
            self.assertEqual(verified_gst_class_tax_ledgers(self.first, {**config, "voucher_class": "18%"}, pilot), [])
            self.assertEqual(verified_gst_class_tax_ledgers(self.first, config, {**pilot, "rates": {"igst_rate": "18"}}), [])
            self.assertEqual(config["tax_ledgers"], local_taxes)

    def test_isolated_no_gst_invoice_dispatch_approval_and_preparation(self):
        self.fresh_order()
        TallyVoucherType.objects.filter(pk=self.config["voucher_type_id"]).update(is_inventory_voucher=None)
        setup_stock = self.master("Item chosen in Invoice Setup")
        self.config.update(
            invoice_tax_mode="NO_GST_TEST", sync_intent="OPTIONAL", optional_voucher_enabled=True,
            optional_voucher_type_id=self.config["voucher_type_id"], supplier_gstin="",
            invoice_stock_master_id=setup_stock.pk, accounting_voucher_verified=False,
        )
        self.save_config()
        Customer.objects.filter(pk=self.customer.pk).update(gst="", gst_registration_type="REGULAR")
        TallyLedger.objects.filter(pk=self.ledger.pk).update(gstin="", gst_registration_type="Regular")
        self.assert_dispatch_blocked("invoice_tax_mode")

        scope = {
            "connection": self.first.pk, "dataset": self.a.pk, "company_guid": str(self.first.dataset_observed_guid),
            "workspace_revision": operating_context(self.brand.pk).provenance,
            "epoch": "qualification-epoch",
            "optional_sales": {"prepare": True, "no_gst_test": True},
        }
        with self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=scope,
                           TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness, TALLY_RULE_ENGINE_ENABLED=False):
            self.assert_dispatch_blocked("invoice_representation_unverified")
            voucher = TallyVoucherType.objects.get(pk=self.config["voucher_type_id"])
            voucher_date = (timezone.localdate() - timedelta(days=1)).isoformat()
            proof = {
                "voucher_type_guid": str(uuid4()), "voucher_date": voucher_date,
                "source_epoch": scope["epoch"], "readback_sha256": "a" * 64,
            }
            scope["optional_sales"]["no_gst_accounting_invoice"] = proof
            self.assert_dispatch_blocked("invoice_representation_unverified")
            proof["voucher_type_guid"] = voucher.external_id
            response = self.dispatch_api()
            self.assertEqual(response.status_code, 200, response.data)
            invoice = DispatchInvoice.objects.get(pk=response.data["invoice_id"])
            self.assertEqual(timezone.localtime(invoice.dispatched_at).date(), timezone.localdate())
            approved = self.approve(invoice)
            self.assertEqual(approved.status_code, 200, approved.data)
            self.assertEqual(approved.data["tally_invoice_date"], voucher_date)
            prepared = self.admin_api().post("/api/tally/invoice-sync/", {"invoice": invoice.pk},
                                              format="json", **headers(self.brand))
            self.assertIn(prepared.status_code, (200, 201), prepared.data)
            job = invoice.tally_sync_jobs.get()
            frozen = job.invoice_snapshot
            self.assertEqual(frozen["invoice_tax_mode"], "NO_GST_TEST")
            self.assertTrue(frozen["accounting_voucher_verified"])
            self.assertEqual(frozen["approval_facts"]["installed_no_gst_accounting_evidence"], proof)
            self.assertEqual(frozen["invoice_date"], voucher_date)
            self.assertEqual(frozen["ledger_id"], self.ledger.pk)
            self.assertEqual(frozen["sync_intent"], "OPTIONAL")
            self.assertFalse(frozen["tax_allocations"])
            self.assertFalse(frozen["accounting_config"]["tax_ledgers"])
            self.assertEqual(Decimal(frozen["tax"]), 0)
            self.assertEqual(Decimal(frozen["total"]), Decimal(frozen["subtotal"]))
            self.assertEqual({row["tally_stock_item_name"] for row in frozen["grouped_lines"]}, {setup_stock.name})

    def test_save_dispatch_defaults_without_creating_an_invoice(self):
        self.fresh_order()
        self.customer.gst = "27BBBBB1111B1Z1"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.save(update_fields=["gst", "gst_registration_type"])
        self.config.update(invoice_representation="INVENTORY", invoice_tax_mode="NORMAL_GST")
        self.save_config()
        sales = self.imported_ledger("Customer-specific Sales", "Sales Accounts")
        before = self.dispatch_state()
        path = f"/api/orders/{self.order.pk}/dispatch-sales-ledgers/"
        choices = {"sales_ledger_id": sales.pk, "voucher_type_id": self.config["voucher_type_id"]}
        request_headers = headers(self.brand)
        unscoped = self.admin_api().patch(path, choices, format="json")
        self.assertEqual(unscoped.status_code, 409, unscoped.data)
        self.assertEqual(unscoped.data["code"], "commercial_protocol_required")
        invalid = self.admin_api().patch(path, {**choices, "voucher_type_id": self.stock_master.pk + 100000},
                                         format="json", **request_headers)
        self.assertEqual(invalid.status_code, 400)
        self.assertFalse(TallyCustomerSalesLedger.objects.filter(customer=self.customer).exists())

        saved = self.admin_api().patch(path, choices, format="json", **headers(self.brand))
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["saved_ledger"]["id"], choices["sales_ledger_id"])
        self.assertEqual(saved.data["saved_voucher_type"]["id"], choices["voucher_type_id"])
        self.assertEqual(self.dispatch_state(), before)

        self.fresh_order()
        path = f"/api/orders/{self.order.pk}/dispatch-sales-ledgers/"
        recommended = {"invoice_stock_catalog_id": None, "sales_ledger_id": self.config["sales_ledger_id"],
                       "voucher_type_id": choices["voucher_type_id"], "voucher_class": "5%", "intra_state": True}
        with (mock.patch("apps.tally.dispatch_readiness.verified_item_invoice_setups", return_value=[recommended]),
              mock.patch("apps.tally.dispatch_readiness._approved_voucher_classes", return_value=[
                  {"name": "5%", "sales_ledger": self.config["sales_ledger"], "tax_ledgers": []},
              ])):
            next_order = self.admin_api().get(path, **request_headers)
        self.assertEqual(next_order.status_code, 200, next_order.data)
        self.assertEqual(next_order.data["default_voucher_class"], "5%")
        self.assertEqual(next_order.data["saved_ledger"], {"id": sales.pk, "name": sales.name})

    def test_manual_optional_uses_invoice_creation_date_in_company_time(self):
        self.fresh_order()
        stock = self.master("Item chosen in Invoice Setup")
        voucher = TallyVoucherType.objects.get(pk=self.config["voucher_type_id"])
        self.config.update(
            invoice_tax_mode="NO_GST_TEST", sync_intent="OPTIONAL", optional_voucher_enabled=True,
            optional_voucher_type_id=voucher.pk, supplier_gstin="", invoice_stock_master_id=stock.pk,
        )
        self.save_config()
        context = operating_context(self.brand.pk)
        reference_date = (timezone.localdate() - timedelta(days=5)).isoformat()
        scope = {
            "connection": self.first.pk, "dataset": self.a.pk, "company_guid": str(self.first.dataset_observed_guid),
            "workspace_revision": context.provenance, "epoch": "qualification-epoch",
            "optional_sales": {
                "prepare": True, "no_gst_test": True, "manual_execution": True,
                "no_gst_accounting_invoice": {"voucher_type_guid": voucher.external_id, "voucher_date": reference_date,
                                             "source_epoch": "qualification-epoch", "readback_sha256": "a" * 64},
            },
        }
        with self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=scope,
                           TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness, TIME_ZONE="Asia/Kolkata"):
            dispatched = self.dispatch_api()
            self.assertEqual(dispatched.status_code, 200, dispatched.data)
            invoice = DispatchInvoice.objects.get(pk=dispatched.data["invoice_id"])
            created = (timezone.now() - timedelta(days=2)).replace(hour=19, minute=15)
            DispatchInvoice.objects.filter(pk=invoice.pk).update(created_at=created)
            expected = (created.date() + timedelta(days=1)).isoformat()
            detail = self.admin_api().get(f"/api/orders/invoices/{invoice.pk}/", **headers(self.brand))
            self.assertEqual(detail.data["tally_invoice_date"], expected)
            approved = self.approve(invoice)
            self.assertEqual(approved.status_code, 200, approved.data)
            self.assertEqual(approved.data["tally_invoice_date"], expected)
            prepared = self.admin_api().post("/api/tally/invoice-sync/", {"invoice": invoice.pk},
                                              format="json", **headers(self.brand))
            self.assertEqual(prepared.status_code, 200, prepared.data)
            snapshot = invoice.tally_sync_jobs.get().invoice_snapshot
            self.assertEqual(snapshot["invoice_date"], expected)
            self.assertEqual(snapshot["installed_no_gst_accounting_evidence"]["voucher_date"], reference_date)

    def test_explicit_stockflow_only_dispatch_is_local_to_qualification(self):
        self.fresh_order()
        self.order_line("Unmapped design", "Unmapped shirts", 300, 10)
        self.assert_dispatch_blocked("category_mapping_missing")
        before = self.dispatch_state()
        self.assertEqual(self.dispatch_api({"stockflow_only": True}).status_code, 403)
        self.assertEqual(self.dispatch_state(), before)
        scope = {"commercial_testing_brand": self.brand.pk, "dataset": self.a.pk,
                 "workspace_revision": operating_context(self.brand.pk).provenance}
        with self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=scope):
            for dispatch_type in ("full", "partial"):
                with self.subTest(dispatch_type=dispatch_type):
                    if dispatch_type == "partial":
                        self.fresh_order()
                        self.order.items.filter(pk=self.lines[0].pk).update(packed_quantity=0)
                    response = self.dispatch_api({"stockflow_only": True, "dispatch_type": dispatch_type})
                    self.assertEqual(response.status_code, 200, response.data)
                    self.assertIs(response.data["stockflow_only"], True)
                    self.assertNotIn("invoice_id", response.data)
                    self.order.refresh_from_db()
                    self.assertEqual(self.order.status, "DISPATCHED")
                    self.assertTrue(OrderLog.objects.filter(order=self.order, action="DISPATCHED",
                                                            details__stockflow_only=True).exists())
                    if dispatch_type == "partial":
                        self.assertEqual(Order.objects.get(pk=response.data["remaining_order_id"]).status, "PENDING")
        after = self.dispatch_state()
        self.assertEqual(after["invoices"], before["invoices"])
        self.assertEqual(after["jobs"], before["jobs"])

    def test_expired_invoice_setup_result_cannot_be_reused(self):
        from .invoice_setup_verification import MAX_AGE, REQUEST, RESULT, read

        context = operating_context(self.brand.pk)
        work = TallyManagementAudit.objects.create(company=self.brand, connection=self.first, action=REQUEST,
            details={"expected": {"order": self.order.pk, "revision": context.provenance}})
        result = TallyManagementAudit.objects.create(company=self.brand, connection=self.first, action=RESULT,
            details={"request": work.pk, "result": {"status": "VERIFIED"}})
        TallyManagementAudit.objects.filter(pk=result.pk).update(created_at=timezone.now() - MAX_AGE - timedelta(seconds=1))
        self.assertEqual(read(self.order, context, work.pk)["status"], "EXPIRED")

    def test_maintenance_drain_allows_drafts_but_blocks_invoice_sync(self):
        from . import fleet
        from .models import TallyFleetState

        self.fresh_order()
        api = self.admin_api()
        path = f"/api/orders/{self.order.pk}/prepare-dispatch-invoice/"
        selected = {"sales_ledger_id": self.config["sales_ledger_id"], "voucher_type_id": self.config["voucher_type_id"]}
        scope = {"commercial_testing_brand": self.brand.pk, "dataset": self.a.pk,
                 "workspace_revision": operating_context(self.brand.pk).provenance}
        with self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=scope,
                           TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            self.assertEqual(self.dispatch_api({"stockflow_only": True}).status_code, 200)
            before = self.dispatch_state()
            registered = fleet.scope_for(self.first, self.first.agent)
            fleet_state = TallyFleetState.objects.create(connection=self.first, workspace_revision=registered["revision"],
                scope=registered, pause={"purpose": "RETIREMENT"})
            request_headers = headers(self.brand)
            self.assertEqual(api.get(path, selected, **request_headers).status_code, 409)
            self.assertEqual(api.post(path, selected, format="json", **request_headers).status_code, 409)

            for purpose, status, seen, hold in (
                (None, "CONNECTED", self.now, None), (None, "CONNECTED", None, "OFFLINE"),
                (None, "DISCONNECTED", self.now, "OFFLINE"), ("MAINTENANCE", "CONNECTED", self.now, "PAUSED"),
            ):
                with self.subTest(hold=hold, status=status, seen=bool(seen)):
                    self.first.__class__.objects.filter(pk=self.first.pk).update(status=status, connector_last_seen_at=seen)
                    fleet_state.pause = {"purpose": purpose} if purpose else {}
                    fleet_state.save(update_fields=["pause"])
                    preview = api.get(path, selected, **request_headers)
                    self.assertEqual(preview.status_code, 200, preview.data)
                    self.assertTrue(preview.data["ready"], preview.data)
                    self.assertEqual(preview.data["connection_hold"], hold)

            created = api.post(path, {**selected, "preview_digest": preview.data["preview_digest"]},
                               format="json", **request_headers)
            self.assertEqual(created.status_code, 201, created.data)
            reopened = api.get(path, selected, **request_headers)
            self.assertEqual(reopened.data, created.data)
            review = api.get(f'/api/orders/invoices/{created.data["invoice_id"]}/', **request_headers)
            self.assertEqual(review.data["tally_mapping"]["connection_hold"], "PAUSED")
            self.assertNotEqual(review.data["tally_mapping"]["status"], "READY")
            blocked = api.post("/api/tally/invoice-sync/", {"invoice": created.data["invoice_id"], "execute": True},
                               format="json", **request_headers)
            self.assertEqual(blocked.status_code, 409, blocked.data)
            self.assertIn("fleet drain", str(blocked.data))
            after = self.dispatch_state()
            for part in ("orders", "items", "stock", "logs", "jobs"):
                self.assertEqual(after[part], before[part])

    def test_prepare_invoice_after_dispatch_checks_evidence_without_shipping_again(self):
        scope = {"commercial_testing_brand": self.brand.pk, "dataset": self.a.pk,
                 "workspace_revision": operating_context(self.brand.pk).provenance}
        selections = {"sales_ledger_id": self.config["sales_ledger_id"], "voucher_type_id": self.config["voucher_type_id"]}
        with self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.fresh_order()
            api = self.admin_api()
            order_path = f"/api/orders/{self.order.pk}/"
            prepare = f"{order_path}prepare-dispatch-invoice/"
            request_headers = headers(self.brand)
            self.assertEqual(api.post(prepare, selections, format="json", **request_headers).status_code, 400)

            self.order.items.filter(pk=self.lines[0].pk).update(packed_quantity=0)
            dispatch = self.dispatch_api({"stockflow_only": True, "dispatch_type": "partial"})
            self.assertEqual(dispatch.status_code, 200, dispatch.data)
            dispatched = api.get(order_path, **request_headers)
            self.assertIs(dispatched.data["can_prepare_dispatched_invoice"], True)
            self.assertIsNone(dispatched.data["dispatch_invoice_id"])
            before = self.dispatch_state()
            stale_preview = api.get(prepare, selections)
            self.assertEqual(stale_preview.status_code, 409, stale_preview.data)
            with self.settings(TALLY_DISPATCH_FRESHNESS_POLICY={}):
                current = api.get(prepare, selections, **request_headers)
                self.assertEqual(current.status_code, 200, current.data)
                self.assertFalse(current.data["ready"])
                self.assertNotIn("invoice", current.data)
                blocked = api.post(prepare, selections, format="json", **request_headers)
                self.assertEqual(blocked.status_code, 409, blocked.data)
                self.assertEqual(blocked.data["code"], "accounting_readiness_blocked")
                preview = blocked.data["shipment_preview"]
                self.assertEqual(preview["order_id"], self.order.pk)
                self.assertEqual(len(preview["lines"]), self.order.items.count())
                self.assertTrue(all("tax" not in line for line in preview["lines"]))
                self.assertEqual(Decimal(preview["subtotal"]), sum(Decimal(line["line_total"]) for line in preview["lines"]))
            self.assertEqual(self.dispatch_state(), before)
            with self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
                current = api.get(prepare, selections, **request_headers)
                self.assertEqual(current.status_code, 200, current.data)
                self.assertTrue(current.data["ready"], current.data)
                self.assertEqual(self.dispatch_state(), before)
                mismatch = api.post(prepare, {**selections, "preview_digest": "obsolete"}, format="json", **request_headers)
                self.assertEqual(mismatch.status_code, 409, mismatch.data)
                self.assertEqual(self.dispatch_state(), before)
                created = api.post(prepare, {**selections, "preview_digest": current.data["preview_digest"]},
                                   format="json", **request_headers)
                self.assertEqual(created.status_code, 201, created.data)
                repeat = api.post(prepare, selections, format="json", **request_headers)
                self.assertEqual(repeat.status_code, 200, repeat.data)
                self.assertEqual(repeat.data, created.data)
            invoice = DispatchInvoice.objects.get(pk=created.data["invoice_id"])
            self.assertEqual(invoice.review_status, "AWAITING_REVIEW")
            self.assertEqual(invoice.subtotal, Decimal(preview["subtotal"]))
            self.assertEqual(invoice.total, Decimal(current.data["invoice"]["total"]))
            pending = api.get("/api/tally/invoice-sync/?view=pending", **request_headers)
            self.assertEqual(pending.status_code, 200, pending.data)
            listed = next(row for row in pending.data["results"] if row["id"] == invoice.pk)
            self.assertEqual((listed["order"], listed["review_status"], listed["total"]),
                             (self.order.pk, "AWAITING_REVIEW", str(invoice.total)))
            self.assertEqual(invoice.dispatched_at, Order.objects.get(pk=self.order.pk).dispatched_at)
            self.assertEqual(
                {row["order_item_id"]: row["quantity"] for row in invoice.item_snapshot},
                dict(OrderItem.objects.filter(order=self.order).values_list("pk", "quantity")),
            )
            self.assertEqual(api.get(order_path, **request_headers).data["dispatch_invoice_id"], invoice.pk)
            after = self.dispatch_state()
            for part in ("orders", "items", "stock", "logs", "jobs"):
                self.assertEqual(after[part], before[part])

    def test_prepared_invoice_business_approval_does_not_authorize_tally_send(self):
        from .invoice_setup_verification import PREPARED
        from .optional_execution_authority import BUSINESS_APPROVED
        from .services import create_dispatch_invoice

        self.fresh_order()
        TallyCompanyConnection.objects.filter(pk=self.first.pk).update(status="CONNECTED", connector_last_seen_at=self.now)
        self.order.status, self.order.dispatched_at = "DISPATCHED", self.now
        self.order.save(update_fields=["status", "dispatched_at"])
        invoice = create_dispatch_invoice(self.order, self.now, self.selected)
        draft = {"preparation_only": True, "connection_id": self.first.pk, "ledger_name": self.ledger.name,
                 "invoice_date": self.now.date().isoformat(), "grouped_lines": [], "tax_allocations": [],
                 "total": str(invoice.total)}
        preparation = {"snapshot": draft, "sha256": canonical_hash(draft)}
        DispatchInvoiceAudit.objects.create(invoice=invoice, action=PREPARED, details=preparation)
        path = f"/api/orders/invoices/{invoice.pk}/"
        send = "/api/tally/invoice-sync/"
        api, request_headers = self.admin_api(), headers(self.brand)
        before = self.dispatch_state()
        exact_request = {"invoice": invoice.pk, "execute": True, "reviewed_draft": preparation["sha256"]}
        different = api.post(send, {**exact_request, "reviewed_draft": "0" * 64}, format="json", **request_headers)
        self.assertEqual(different.status_code, 400, different.data)
        self.assertIn("This invoice changed", str(different.data))
        held = api.post(send, exact_request, format="json", **request_headers)
        self.assertEqual(held.status_code, 400, held.data)
        self.assertFalse(invoice.audit_events.filter(action__in=(BUSINESS_APPROVED, "INVOICE_APPROVED")).exists())
        with mock.patch("apps.tally.optional_execution_authority.business_review_draft", return_value=preparation):
            for _ in range(2):
                reviewed = api.post(path, {}, format="json", **request_headers)
                self.assertEqual(reviewed.status_code, 200, reviewed.data)
                self.assertEqual(reviewed.data["review_status"], "APPROVED")
                self.assertFalse(reviewed.data["tally_mapping"]["can_send_optional"])
        invoice.refresh_from_db()
        self.assertEqual(invoice.approved_tally_snapshot, {})
        self.assertEqual(invoice.audit_events.filter(action=BUSINESS_APPROVED).count(), 1)
        pending = api.get(f"{send}?view=pending", **request_headers)
        self.assertEqual(next(row for row in pending.data["results"] if row["id"] == invoice.pk)["review_status"], "APPROVED")
        self.assertEqual(api.post(send, {"invoice": invoice.pk, "execute": True}, format="json", **request_headers).status_code, 400)
        self.assertEqual(self.dispatch_state()["jobs"], before["jobs"])
        self.assertEqual(self.dispatch_state()["stock"], before["stock"])

    def test_partial_invoice_pieces_are_reserved_and_synced_by_invoice(self):
        self.optional_policy()
        self.fresh_order()
        scope = {"commercial_testing_brand": self.brand.pk, "dataset": self.a.pk,
                 "workspace_revision": operating_context(self.brand.pk).provenance}
        selections = {"sales_ledger_id": self.config["sales_ledger_id"], "voucher_type_id": self.config["voucher_type_id"]}
        order_path = f"/api/orders/{self.order.pk}/"
        prepare = f"{order_path}prepare-dispatch-invoice/"
        request_headers = headers(self.brand)
        api = self.admin_api()

        with (self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=scope,
                            TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness), self.optional_settings()):
            dispatch = self.dispatch_api({"stockflow_only": True})
            self.assertEqual(dispatch.status_code, 200, dispatch.data)
            before = self.dispatch_state()
            line = self.order.items.get(size_group="M,L,XL")
            key = str(line.pk)
            excluded = str(self.order.items.exclude(pk=line.pk).first().pk)

            def preview(quantities):
                return api.get(prepare, {**selections, "quantities": json.dumps(quantities)}, **request_headers)

            for invalid in (-1, line.packed_quantity + 1, True, 1.5):
                self.assertEqual(preview({key: invalid}).status_code, 400)
            empty = preview({key: 0})
            self.assertEqual((empty.status_code, empty.data["ready"], Decimal(empty.data["subtotal"])), (200, False, 0))

            drafts = []
            for pieces in (1, 2):
                quantities = {key: pieces, excluded: 0}
                shown = preview(quantities)
                self.assertTrue(shown.data["ready"], shown.data)
                self.assertEqual(sum(row["quantity_pieces"] for row in shown.data["invoice"]["lines"]), pieces)
                self.assertEqual(Decimal(shown.data["invoice"]["tax"]), line.item_price * pieces * Decimal("0.05"))
                drafts.append({**selections, "quantities": quantities, "preview_digest": shown.data["preview_digest"]})

            barrier = Barrier(2)

            def attempt(draft):
                close_old_connections()
                try:
                    barrier.wait(10)
                    return self.admin_api().post(prepare, draft, format="json", **request_headers)
                finally:
                    close_old_connections()

            with ThreadPoolExecutor(max_workers=2) as pool:
                first, second = pool.submit(attempt, drafts[0]), pool.submit(attempt, drafts[1])
                results = [first.result(timeout=20), second.result(timeout=20)]
            self.assertEqual(sorted(response.status_code for response in results), [201, 409],
                             [response.data for response in results])
            winner = next(index for index, response in enumerate(results) if response.status_code == 201)
            first_invoice = DispatchInvoice.objects.get(pk=results[winner].data["invoice_id"])
            used = winner + 1
            retry = api.post(prepare, drafts[winner], format="json", **request_headers)
            self.assertEqual((retry.status_code, retry.data["invoice_id"]), (200, first_invoice.pk))
            self.assertEqual(first_invoice.item_snapshot[0]["quantity"], used)
            self.assertEqual(self.approve(first_invoice).status_code, 200)
            self.assertEqual(first_invoice.tally_sync_jobs.get().invoice_snapshot["grouped_lines"][0]["quantity_pieces"], used)

            remainder = api.get(prepare, selections, **request_headers)
            self.assertTrue(remainder.data["ready"], remainder.data)
            self.assertEqual(next(row["remaining_quantity"] for row in remainder.data["invoiceable_items"]
                                  if row["order_item_id"] == line.pk), line.packed_quantity - used)
            rest = api.post(prepare, {**selections, "preview_digest": remainder.data["preview_digest"]},
                            format="json", **request_headers)
            self.assertEqual(rest.status_code, 201, rest.data)
            second_invoice = DispatchInvoice.objects.get(pk=rest.data["invoice_id"])
            self.assertEqual(self.approve(second_invoice).status_code, 200)
            self.assertNotEqual(first_invoice.tally_sync_jobs.get().idempotency_key,
                                second_invoice.tally_sync_jobs.get().idempotency_key)
            final_order = api.get(order_path, **request_headers).data
            self.assertFalse(final_order["can_prepare_dispatched_invoice"])
            self.assertEqual([row["id"] for row in final_order["dispatch_invoices"]], [first_invoice.pk, second_invoice.pk])
            after = self.dispatch_state()
            for part in ("orders", "items", "stock", "logs"):
                self.assertEqual(after[part], before[part])

    def test_stale_evidence_blocks_dispatch(self):
        self.fresh_order()
        stale = dict.fromkeys(self.freshness, timedelta(seconds=1))
        self.assert_dispatch_blocked("verification_stale", policy=stale)

    def test_invoice_failure_rolls_back_dispatch(self):
        self.fresh_order()
        before = self.dispatch_state()
        with mock.patch("apps.orders.views.create_dispatch_invoice", side_effect=RuntimeError("invoice failed")):
            response = self.dispatch_api()
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.dispatch_state(), before)

    def test_history_failure_rolls_back_stock_and_order(self):
        self.fresh_order()
        before = self.dispatch_state()
        with mock.patch("apps.orders.views.OrderLog.objects.create", side_effect=RuntimeError("history failed")):
            response = self.dispatch_api()
        self.assertEqual(response.status_code, 500)
        self.assertEqual(self.dispatch_state(), before)

    def test_workspace_revision_change_blocks_dispatch(self):
        self.fresh_order()
        stale_headers = headers(self.brand)
        before = self.dispatch_state()
        advance_workspace_revision(tenant=self.brand, expected_revision=1)
        with override_settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            response = self.admin_api().post(
                f"/api/orders/{self.order.pk}/dispatch/", {}, format="json", **stale_headers,
            )
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(response.data["code"], "workspace_revision_mismatch")
        self.assertEqual(self.dispatch_state(), before)

    def test_concurrent_dispatch_creates_one_invoice_and_no_duplicate_history(self):
        overlap_mode = os.environ.get("STOCKFLOW_PHASE10C_BENCHMARK")
        if overlap_mode in ("cross", "phase12-overlap"):
            from .test_scheduler_performance import measure_overlap

            shared_reader = overlap_mode == "phase12-overlap"
            dashboard = lambda: self.admin_api().get("/api/tally/outstanding/summary/", {"report": "financial"},
                                                     **headers(self.brand))
            line = self.lines[2]
            OrderItem.objects.filter(pk=line.pk).update(packed_quantity=0)
            packed = measure_overlap(self.brand.pk, dashboard, lambda: self.admin_api().patch(
                f"/api/orders/order-items/{line.pk}/", {"packed_quantity": line.packed_quantity},
                format="json", **headers(self.brand)), shared_reader=shared_reader)
            self.assertEqual(packed["status"], 200)
            self.fresh_order()
            dispatched = measure_overlap(self.brand.pk, dashboard, self.dispatch_api, shared_reader=shared_reader)
            self.assertEqual(dispatched["status"], 200)
            label = "PHASE12A_DISPATCH_OVERLAP" if shared_reader else "PHASE10C_DISPATCH_OVERLAP"
            print(label + " " + json.dumps({"packing": packed, "dispatch": dispatched}), flush=True)
        self.fresh_order()
        barrier = Barrier(2)

        def attempt():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return self.dispatch_api().status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(attempt) for _ in range(2)]
            codes = [future.result(timeout=20) for future in futures]
        self.assertEqual(sorted(codes), [200, 400], codes)
        self.assertEqual(DispatchInvoice.objects.filter(dispatch_order=self.order).count(), 1)
        self.assertEqual(OrderLog.objects.filter(order=self.order, action="DISPATCHED").count(), 1)

    def optional_policy(self, *, approval_policy="MANUAL", auto_sync=True):
        voucher = TallyVoucherType.objects.create(
            company=self.brand, connection=self.first, external_id=str(uuid4()),
            name="Synthetic Optional Sales", is_inventory_voucher=True,
            numbering_method="Automatic", last_seen_at=self.observed,
        )
        self.config = {
            **self.config,
            "invoice_approval_policy": approval_policy,
            "sync_intent": "OPTIONAL",
            "optional_voucher_enabled": True,
            "optional_voucher_type_id": voucher.pk,
            "optional_voucher_name": voucher.name,
        }
        self.save_config()
        self.first.is_test_company = True
        self.first.verified_company_identifier = self.first.external_id
        self.first.test_connector_identifier = str(self.first.agent.identifier)
        self.first.auto_invoice_sync_enabled = auto_sync
        self.first.save(update_fields=[
            "accounting_config", "accounting_config_state", "is_test_company",
            "verified_company_identifier", "test_connector_identifier",
            "auto_invoice_sync_enabled", "updated_at",
        ])
        return voucher

    def optional_settings(self):
        return self.settings(
            TALLY_OPTIONAL_VOUCHER_ENABLED=True,
            TALLY_TEST_IMPORT_ENABLED=True,
            TALLY_TEST_COMPANY_IDENTIFIERS=frozenset({self.first.external_id}),
        )

    def approve(self, invoice):
        with self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            return self.admin_api().post(
                f"/api/orders/invoices/{invoice.pk}/", {}, format="json", **headers(self.brand)
            )

    def use_native_accounting_master_ids(self):
        company_guid = self.first.dataset_observed_guid
        for model in (TallyLedgerGroup, TallyLedger, TallyVoucherType):
            for pk in model.objects.filter(connection=self.first).values_list("pk", flat=True):
                model.objects.filter(pk=pk).update(external_id=f"{company_guid}-{pk:08x}")

    def test_dispatch_and_optional_preparation_accept_bound_native_master_ids(self):
        self.optional_policy()
        self.use_native_accounting_master_ids()

        ledger_id = TallyLedger.objects.get(pk=self.ledger.pk).external_id
        TallyLedger.objects.filter(pk=self.ledger.pk).update(external_id=f"{uuid4()}-00000010")
        self.assert_blocked("customer_ledger_not_verified")
        TallyLedger.objects.filter(pk=self.ledger.pk).update(external_id=ledger_id)
        self.fresh_order()

        with self.optional_settings():
            dispatch = self.dispatch_api()
            self.assertEqual(dispatch.status_code, 200, dispatch.data)
            invoice = DispatchInvoice.objects.get(pk=dispatch.data["invoice_id"])
            approval = self.approve(invoice)
            self.assertEqual(approval.status_code, 200, approval.data)

        job = invoice.tally_sync_jobs.get()
        self.assertEqual((job.sync_intent, job.status), ("OPTIONAL", "VALIDATION_ONLY"))
        self.assertEqual(job.invoice_snapshot["approval_facts"]["ledger_guid"], ledger_id)
        self.assertEqual(job.invoice_snapshot["accounting_config"]["voucher_type_id"], self.config["voucher_type_id"])

    def test_phase7a_optional_approval_prepares_durable_optional_job(self):
        self.fresh_order()
        self.assertEqual(self.dispatch_api().status_code, 200)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        history = list(DispatchInvoice.objects.filter(pk=self.invoice.pk).values("approved_tally_snapshot"))
        stock = self.dispatch_state()["stock"]
        sale_type = self.config["voucher_type"]
        self.optional_policy()
        with self.optional_settings():
            response = self.approve(invoice)
            duplicate = self.admin_api().post("/api/tally/invoice-sync/", {"invoice": invoice.pk},
                                             format="json", **headers(self.brand))
            rejected = self.admin_api().post("/api/tally/invoice-sync/", {
                "invoice": invoice.pk, "sync_intent": "REGULAR",
            }, format="json", **headers(self.brand))
            claim = self.connector_api(self.token).get(
                "/api/tally/connector/invoice-sync/",
                {"tally_company_identifier": self.first.external_id, "supports_invoice_reconciliation": "true"},
                **headers(self.brand),
            )
        self.assertEqual(response.status_code, 200, response.data)
        invoice.refresh_from_db()
        self.assertEqual(invoice.review_status, "APPROVED")
        self.assertEqual(invoice.approved_tally_snapshot["sync_intent"], "OPTIONAL")
        self.assertEqual(invoice.approved_tally_snapshot["voucher_state"], "OPTIONAL_PENDING")
        job = TallyInvoiceSyncJob.objects.get(invoice=invoice)
        self.assertEqual(job.sync_intent, "OPTIONAL")
        self.assertEqual(job.job_type, "TEST_IMPORT")
        self.assertEqual(job.invoice_snapshot["sync_intent"], "OPTIONAL")
        self.assertFalse(job.reconciliation_only)
        self.assertEqual(job.status, "VALIDATION_ONLY")
        self.assertEqual(job.voucher_state, "UNKNOWN")
        snapshot = invoice.approved_tally_snapshot
        self.assertEqual(job.invoice_snapshot, snapshot)
        self.assertEqual(snapshot["accounting_config"]["voucher_type"], sale_type)
        self.assertEqual(snapshot["approval_sha256"], canonical_hash({
            k: v for k, v in snapshot.items() if k != "approval_sha256"
        }))
        self.assertEqual(duplicate.status_code, 200, duplicate.data)
        self.assertEqual(duplicate.data["id"], job.pk)
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(claim.status_code, 200, claim.data)
        self.assertIsNone(claim.data["job"], claim.data)
        self.assertEqual(self.dispatch_state()["stock"], stock)
        self.assertEqual(list(DispatchInvoice.objects.filter(pk=self.invoice.pk)
                              .values("approved_tally_snapshot")), history)
        grouped = [{key: row[key] for key in ("quantity_pieces", "rate", "amount")} for row in snapshot["grouped_lines"]]
        self.assertEqual([(row["quantity_pieces"], Decimal(row["amount"])) for row in grouped],
                         [(30, 9900), (15, 5250), (5, 1850)])
        self.assertEqual(Decimal(snapshot["total"]), Decimal("17850"))
        print("PHASE7A_INTENT " + json.dumps({
            "synthetic": True, "phase": "7A", "approval_sha256": snapshot["approval_sha256"],
            "company_id": self.brand.pk, "dataset_id": invoice.dataset_id, "connection_id": job.connection_id,
            "workspace_revision": job.workspace_revision, "invoice_id": invoice.pk, "shipment_id": job.order_id,
            "job_id": job.pk, "idempotency_key": job.idempotency_key, "operation": snapshot["operation"],
            "job_status": job.status, "voucher_state": job.voucher_state, "voucher_type": sale_type,
            "approval_source": snapshot["approval_source"], "approval_policy": snapshot["approval_policy"],
            "import_policy": snapshot["import_policy"], "grouped_lines": grouped, "subtotal": snapshot["subtotal"],
            "tax": snapshot["tax"], "tax_allocations": snapshot["tax_allocations"], "total": snapshot["total"],
            "duplicate_job_id": duplicate.data["id"], "regular_sales_rejection": str(rejected.data["invoice"][0]),
            "physical_stock_before": stock[0]["stock"], "physical_stock_after": self.dispatch_state()["stock"][0]["stock"],
            "historical_invoice_sha256_before_and_after": canonical_hash(history),
            "outbound_claim_authorized": False, "outbound_writes_enabled": False,
        }, sort_keys=True))

    def test_phase7a_manual_import_and_concurrent_idempotency(self):
        self.optional_policy(approval_policy="AUTO", auto_sync=False)
        self.fresh_order()
        with self.optional_settings():
            self.assertEqual(self.dispatch_api().status_code, 200)
            invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
            self.assertEqual(invoice.approved_tally_snapshot["approval_source"], "AUTO")
            self.assertEqual(invoice.approved_tally_snapshot["import_policy"], "MANUAL")
            self.assertFalse(TallyInvoiceSyncJob.objects.filter(invoice=invoice).exists())

            def prepare():
                return self.admin_api().post("/api/tally/invoice-sync/", {"invoice": invoice.pk},
                                             format="json", **headers(self.brand))

            with self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
                first, second = self.race(prepare, prepare)
            self.assertEqual(first.status_code, 200, first.data)
            self.assertEqual(second.status_code, 200, second.data)
            self.assertEqual(first.data["id"], second.data["id"])
            self.assertEqual(TallyInvoiceSyncJob.objects.filter(invoice=invoice).count(), 1)

    def test_phase7a_stale_manual_preparation_and_failed_auto_job_roll_back(self):
        self.optional_policy(auto_sync=False)
        self.fresh_order()
        with self.optional_settings():
            self.assertEqual(self.dispatch_api().status_code, 200)
            invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
            self.assertEqual(self.approve(invoice).status_code, 200)
            stale_policy = {**self.freshness, "stock_master": timedelta(microseconds=1)}
            with self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=stale_policy):
                rejected = self.admin_api().post("/api/tally/invoice-sync/", {"invoice": invoice.pk},
                                                 format="json", **headers(self.brand))
            self.assertEqual(rejected.status_code, 400, rejected.data)
            self.assertIn("verification_stale", rejected.data["invoice"])
            self.assertFalse(TallyInvoiceSyncJob.objects.filter(invoice=invoice).exists())
            earlier = TallyInvoiceSyncJob.objects.create(
                company=self.brand, connection=self.first, workspace_revision=1, order=self.order,
                customer=self.customer, invoice_number="Historical format", idempotency_key="phase7a-unknown-fixture",
                status="NEEDS_REVIEW", error_code="OUTCOME_UNKNOWN", sync_intent="REGULAR",
            )
            with self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
                unknown = self.admin_api().post("/api/tally/invoice-sync/", {"invoice": invoice.pk},
                                                format="json", **headers(self.brand))
            self.assertEqual(unknown.status_code, 400, unknown.data)
            self.assertIn("earlier_invoice_job_requires_review", unknown.data["invoice"])
            earlier.refresh_from_db()
            self.assertEqual(earlier.status, "NEEDS_REVIEW")
            self.assertFalse(TallyInvoiceSyncJob.objects.filter(invoice=invoice).exists())
            self.optional_policy(auto_sync=True)
            self.fresh_order()
            self.assertEqual(self.dispatch_api().status_code, 200)
            invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
            with mock.patch("apps.tally.services.TallyInvoiceSyncAction.objects.create", side_effect=RuntimeError("fixture")):
                response = self.approve(invoice)
            self.assertEqual(response.status_code, 500)
            invoice.refresh_from_db()
            self.assertEqual(invoice.review_status, "AWAITING_REVIEW")
            self.assertFalse(invoice.approved_tally_snapshot)
            self.assertFalse(TallyInvoiceSyncJob.objects.filter(invoice=invoice).exists())
            self.assertFalse(DispatchInvoiceAudit.objects.filter(invoice=invoice, action="INVOICE_APPROVED").exists())
            self.assertEqual(Order.objects.get(pk=invoice.dispatch_order_id).status, "DISPATCHED")
        print("PHASE7A_STALE " + json.dumps({"rejection": str(rejected.data["invoice"][0]),
              "jobs_created": 0, "approval_and_job_rollback": True, "shipment_status": "DISPATCHED",
              "earlier_unknown_outcome_rejection": str(unknown.data["invoice"][0])}))

    def test_phase7a_manual_import_rejects_regular_sales_snapshot(self):
        self.optional_policy()
        with self.optional_settings():
            response = self.admin_api().post(
                "/api/tally/invoice-sync/", {"invoice": self.invoice.pk},
                format="json", **headers(self.brand),
            )
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("regular_sales_intent_rejected", str(response.data))
        self.assertFalse(TallyInvoiceSyncJob.objects.filter(invoice=self.invoice).exclude(pk=self.job.pk).exists())

    def test_phase7a_automatic_approval_is_explicit_and_not_retroactive(self):
        self.optional_policy(approval_policy="MANUAL")
        self.fresh_order()
        self.assertEqual(self.dispatch_api().status_code, 200)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        self.assertEqual(invoice.review_status, "AWAITING_REVIEW")
        self.optional_policy(approval_policy="AUTO")
        invoice.refresh_from_db()
        self.assertEqual(invoice.review_status, "AWAITING_REVIEW")
        self.fresh_order()
        with self.optional_settings():
            self.assertEqual(self.dispatch_api().status_code, 200)
        approved = DispatchInvoice.objects.get(dispatch_order=self.order)
        self.assertEqual(approved.review_status, "APPROVED")
        self.assertEqual(approved.approved_tally_snapshot["approval_source"], "AUTO")
        self.assertTrue(TallyInvoiceSyncJob.objects.filter(invoice=approved, sync_intent="OPTIONAL").exists())

    def test_phase7a_missing_dispatch_evidence_blocks_approval(self):
        self.fresh_order()
        self.assertEqual(self.dispatch_api().status_code, 200)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        self.optional_policy()
        invoice.item_snapshot = [
            {key: value for key, value in row.items() if key != "dispatch_evidence"}
            for row in invoice.item_snapshot
        ]
        invoice.save(update_fields=["item_snapshot"])
        with self.optional_settings():
            response = self.approve(invoice)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("dispatch_evidence_missing", str(response.data))

    def test_phase7a_master_change_under_same_identity_blocks_approval(self):
        self.fresh_order()
        self.assertEqual(self.dispatch_api().status_code, 200)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        self.optional_policy()
        line = invoice.item_snapshot[0]["dispatch_evidence"]["line"]
        TallyStockMaster.objects.filter(pk=line["stock_master_id"]).update(hsn="9999")
        with self.optional_settings():
            response = self.approve(invoice)
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("dispatch_evidence_hsn_changed", str(response.data))

    def _prepare_rehearsal_invoice(self, *, inventory=False, use_packed_order=False):
        if inventory:
            self.config.update(invoice_representation="INVENTORY", unit="pcs", tally_stock_deduction_allowed=True)
            TallyStockDeductionAuthorization.objects.create(
                company=self.brand, connection=self.first, is_authorized=True, risk_acknowledged=True,
                authorized_at=self.now, authorized_by=self.admin,
            )
        self.optional_policy()
        if not use_packed_order:
            self.fresh_order()
        dispatch = self.dispatch_api()
        self.assertEqual(dispatch.status_code, 200, dispatch.data)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        approved = self.approve(invoice)
        self.assertEqual(approved.status_code, 200, approved.data)
        invoice.refresh_from_db()
        return invoice, TallyInvoiceSyncJob.objects.get(invoice=invoice)

    def _optional_readback(self, claim, *, identity=None):
        company = claim["scope"]["company_guid"]
        snapshot = json.loads(claim["approved_payload"])
        return {
            "scope": claim["scope"], "status": "OPTIONAL_PENDING",
            "receipt": {"company_guid": company, "master_id": 73, "created": 1, "altered": 0,
                        "deleted": 0, "exceptions": 0, "errors": 0},
            "readback": {"company_guid": company, "master_id": 73, "voucher_guid": str(identity or uuid4()),
                         "voucher_number": "MOCK-52", "optional": True, "accounting": approved_accounting(snapshot)},
        }

    def test_admin_queues_one_installed_optional_send_and_connector_claims_it_once(self):
        from apps.sync.models import SyncChange
        from . import fleet
        from .models import TallyFleetState

        self.optional_policy(auto_sync=False)
        self.fresh_order()
        TallyCompanyConnection.objects.filter(pk=self.first.pk).update(status="CONNECTED", connector_last_seen_at=self.now)
        brand_headers = headers(self.brand)
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            dispatched = self.dispatch_api()
            self.assertEqual(dispatched.status_code, 200, dispatched.data)
            invoice = DispatchInvoice.objects.get(pk=dispatched.data["invoice_id"])
            self.assertEqual(self.approve(invoice).status_code, 200)
        scope = fleet.scope_for(self.first, self.first.agent)
        state = TallyFleetState.objects.create(connection=self.first, workspace_revision=scope["revision"], scope=scope)
        invitation = fleet.enrollment(state, None)
        device = fleet.enroll(state, self.first.agent, {**invitation, "installation": str(uuid4()), "protocol": 1})
        device_headers = {
            **brand_headers, "HTTP_X_TALLY_INSTALLATION": device["installation"],
            "HTTP_X_TALLY_INSTALLATION_KEY": device["secret"],
        }
        baseline = {
            "connection": self.first.pk, "dataset": self.a.pk, "company_guid": str(self.first.dataset_observed_guid),
            "agent": self.first.agent.pk,
            "workspace_revision": scope["revision"], "endpoint": "http://127.0.0.1:9000/",
            "optional_sales": {"prepare": True, "manual_execution": True},
            "manual_customer_refresh": {"installation": device["installation"], "data_directory": r"C:\isolated\tally",
                                        "provider_version": "1.1.7.1"},
        }
        with (self.optional_settings(), self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True,
                    TALLY_ACTUAL_MASTER_BASELINE=baseline, TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness),
                mock.patch("apps.tally.master_sync.require_actual_database", return_value=baseline),
                mock.patch("apps.tally.master_sync.require_actual", return_value=baseline)):
            def request_send(**fields):
                return self.admin_api().post("/api/tally/invoice-sync/", {"invoice": invoice.pk, **fields},
                                             format="json", **brand_headers)

            def device_call(action, window=None, proof=None, **fields):
                if action == "close":
                    fields["window"] = window
                return self.connector_api(self.token).post(
                    "/api/tally/connector/fleet/", {"action": action, **({"proof": proof} if proof else {}), **fields},
                    format="json", **device_headers, **({"HTTP_X_TALLY_PROVIDER_WINDOW": window} if window else {}),
                )

            ready = self.admin_api().get(f"/api/orders/invoices/{invoice.pk}/", **brand_headers)
            self.assertTrue(ready.data["tally_mapping"]["can_send_optional"])
            self.assertEqual(request_send(execute="true").status_code, 400)
            prepared = request_send()
            self.assertEqual(prepared.data["status"], "VALIDATION_ONLY", prepared.data)
            opened = device_call("open")
            self.assertEqual(opened.status_code, 200, opened.data)
            window = opened.data["window"]
            self.assertEqual(device_call("claim_optional_invoice", window).data, {"claim": None})
            for _ in range(2):
                queued = request_send(execute=True)
                self.assertEqual(queued.status_code, 200, queued.data)
                self.assertEqual((queued.data["id"], queued.data["status"]), (prepared.data["id"], "QUEUED"))
            claimed = device_call("claim_optional_invoice", window)
            self.assertEqual(claimed.status_code, 200, claimed.data)
            claim = claimed.data["claim"]
            self.assertEqual(claim["scope"]["job_id"], prepared.data["id"])
            self.assertEqual(device_call("recheck_optional_invoice", window, claim["scope"]).data, {"authorized": True})
            self.assertGreaterEqual(device_call("recheck_optional_invoice", window, claim["scope"]).status_code, 400)
            financial_changes = SyncChange.objects.filter(company_id=self.brand.pk, entity="financial", action="invalidated")
            start_count = financial_changes.count()
            proof = self._optional_readback(claim, identity=f"{self.first.dataset_observed_guid}-00000049")
            with mock.patch("apps.tally.invoice_rehearsal._current_dispatch_approval",
                            side_effect=ValidationError({"invoice": ["verification_stale"]})):
                result = device_call("report_optional_invoice", window, proof)
                self.assertEqual(device_call("report_optional_invoice", window, proof).data, result.data)
            self.assertEqual(result.data, {"status": "OPTIONAL_PENDING"})
            self.assertEqual(financial_changes.count(), start_count + 1)
            self.assertEqual(request_send(execute=True).data["status"], "OPTIONAL_PENDING")
            statement_url = f"/api/tally/ledgers/{self.ledger.pk}/statement/"
            invoice_day = json.loads(claim["approved_payload"])["invoice_date"]
            statement_dates = {"from": invoice_day, "to": invoice_day}
            statement = self.admin_api().get(statement_url, statement_dates, **brand_headers)
            self.assertEqual(statement.status_code, 200, statement.data)
            [optional_row] = statement.data["results"]
            self.assertEqual((optional_row["kind"], optional_row["state"]), ("installed", "OPTIONAL"))
            optional_index = self.admin_api().get(statement_url, {**statement_dates, "mirror": "index"}, **brand_headers)
            self.assertEqual(optional_index.status_code, 200, optional_index.data)
            document_url = f"/api/tally/ledgers/{self.ledger.pk}/vouchers/{optional_row['id']}/"
            optional_version = {"kind": "installed", "version": optional_row["version"]}
            optional_document = self.admin_api().get(document_url, optional_version, **brand_headers)
            self.assertEqual(optional_document.status_code, 200, optional_document.data)
            self.assertEqual(optional_document.data["invoice_reference"], invoice.invoice_number)
            terminal = {"provider_idle": True, "ledger": "CLEAR", "invoice": "CLEAR"}
            self.assertEqual(device_call("close", window=window, completion=terminal).status_code, 200)
            job_id = prepared.data["id"]
            TallyInvoiceSyncJob.objects.filter(pk=job_id).update(updated_at=timezone.now() - timedelta(minutes=2))
            read_window = device_call("open").data["window"]
            read_claim = device_call("claim_optional_regularization", read_window)
            self.assertEqual(read_claim.status_code, 200, read_claim.data)
            self.assertEqual(read_claim.data["master_id"], 73)
            self.assertEqual(read_claim.data["claim"]["scope"]["job_id"], job_id)
            self.assertEqual(read_claim.data["claim"]["scope"]["provider_window"], read_window)
            workspace = "/api/tally/connector/workspace/"
            owner_status = self.connector_api(self.token).get(workspace, **device_headers)
            self.assertIs(owner_status.data["interrupted_optional_observation"], True)
            self.assertFalse(self.connector_api(self.token).get(workspace, **brand_headers).data.get(
                "interrupted_optional_observation",
            ))
            retained = device_call("status").data["unclosed_optional_regularization_window"]
            self.assertEqual(retained["window"], read_window)
            self.assertEqual(device_call("claim_optional_invoice", read_window).status_code, 409)
            self.assertEqual(device_call("close", window=retained["window"], completion=terminal).status_code, 200)
            recovered = self.connector_api(self.token).get(workspace, **device_headers)
            self.assertIs(recovered.data["interrupted_optional_observation"], False)
            read_window = device_call("open").data["window"]
            read_claim = device_call("claim_optional_regularization", read_window)
            self.assertEqual(read_claim.status_code, 200, read_claim.data)
            readback = self._optional_readback(claim, identity=read_claim.data["voucher_guid"])["readback"]
            readback.update(optional=False, voucher_number="REG-73")
            wrong = {**readback, "master_id": 74}
            self.assertEqual(device_call("report_optional_regularization", read_window, job=job_id, readback=wrong).status_code, 400)
            self.assertEqual(TallyInvoiceSyncJob.objects.get(pk=job_id).status, "OPTIONAL_PENDING")
            with mock.patch("apps.tally.installed_regularization.TallyInvoiceSyncAction.objects.create", side_effect=RuntimeError):
                failed = device_call("report_optional_regularization", read_window, job=job_id, readback=readback)
                self.assertEqual(failed.status_code, 500)
            self.assertEqual(TallyInvoiceSyncJob.objects.get(pk=job_id).status, "OPTIONAL_PENDING")
            self.assertTrue(TallyVoucher.objects.get(connection=self.first, external_id=readback["voucher_guid"]).is_optional)
            self.assertEqual(financial_changes.count(), start_count + 1)
            for _ in range(2):
                result = device_call("report_optional_regularization", read_window, job=job_id, readback=readback)
                self.assertEqual(result.data, {"status": "REGULAR_VERIFIED"})
            self.assertEqual(financial_changes.count(), start_count + 2)
            details = self.admin_api().get(f"/api/orders/invoices/{invoice.pk}/", **brand_headers).data["tally_mapping"]
            self.assertEqual((details["status"], details["tally_voucher_number"]), ("SYNCED", "REG-73"))
            stale_document = self.admin_api().get(document_url, optional_version, **brand_headers)
            self.assertEqual(stale_document.status_code, 409, stale_document.data)
            statement = self.admin_api().get(statement_url, statement_dates, **brand_headers)
            self.assertEqual(statement.status_code, 200, statement.data)
            [regular_row] = statement.data["results"]
            self.assertEqual((regular_row["id"], regular_row["state"], regular_row["voucher_number"]),
                             (optional_row["id"], "REGULAR", "REG-73"))
            regular_index = self.admin_api().get(statement_url, {**statement_dates, "mirror": "index",
                "known": optional_index.data["marker"]}, **brand_headers)
            self.assertEqual(regular_index.status_code, 200, regular_index.data)
            self.assertEqual(regular_index.data["index"][0]["key"], optional_index.data["index"][0]["key"])
            self.assertNotEqual(regular_index.data["index"][0]["revision"], optional_index.data["index"][0]["revision"])
            ledger = self.admin_api().get(f"/api/tally/ledgers/{self.ledger.pk}/", {"part": "vouchers"}, **brand_headers)
            self.assertEqual(ledger.status_code, 200, ledger.data)
            self.assertEqual([row["invoice_id"] for row in ledger.data["recent_regularized_invoices"]], [invoice.pk])
            approved = json.loads(claim["approved_payload"])
            sales_id = next(row["id"] for row in approved["approval_facts"]["ledgers"]
                            if row["name"] == approved["accounting_config"]["sales_ledger"])
            other_ledger = self.admin_api().get(f"/api/tally/ledgers/{sales_id}/", {"part": "vouchers"}, **brand_headers)
            self.assertEqual(other_ledger.status_code, 200, other_ledger.data)
            self.assertEqual(other_ledger.data["recent_regularized_invoices"], [])
            self.assertEqual(device_call("close", window=read_window, completion=terminal).status_code, 200)
        job = invoice.tally_sync_jobs.get()
        self.assertEqual(job.attempt_count, 1)
        self.assertEqual(job.actions.filter(action="OPTIONAL_SEND_REQUESTED").count(), 1)
        self.assertEqual(job.actions.filter(action="INSTALLED_REGULAR_VERIFIED").count(), 1)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the disposable fleet fixture")
    def test_installed_optional_sales_requires_the_exact_job_and_single_fleet_window(self):
        self.check_installed_optional_sales()

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the disposable fleet fixture")
    def test_original_company_unavailable_holds_the_unsent_invoice(self):
        self.check_installed_optional_sales(company_unavailable=True)

    def check_installed_optional_sales(self, *, company_unavailable=False):
        fleet_url = "/api/tally/connector/fleet/"
        connector = self.connector_api(self.token)
        scope_headers = {**headers(self.brand), "HTTP_HOST": "127.0.0.1:8014"}
        https_headers = {"HTTP_HOST": "backendtest.xlapparals.in", "HTTP_X_FORWARDED_PROTO": "https",
                         "HTTP_CF_RAY": "fixture"}

        def fleet_call(action, proof=None, *, window=None, device=None, hosted=False):
            device_headers = {} if not device else {
                "HTTP_X_TALLY_INSTALLATION": device["installation"],
                "HTTP_X_TALLY_INSTALLATION_KEY": device["secret"],
            }
            if window:
                device_headers["HTTP_X_TALLY_PROVIDER_WINDOW"] = window
            return connector.post(fleet_url, {"action": action, **(proof or {})}, format="json",
                                  **{**scope_headers, **(https_headers if hosted else {}), **device_headers})

        self.optional_policy(auto_sync=False)
        self.fresh_order()
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            response = self.dispatch_api()
            self.assertEqual(response.status_code, 200, response.data)
            invoice = DispatchInvoice.objects.get(pk=response.data["invoice_id"])
            self.assertEqual(self.approve(invoice).status_code, 200)
            prepared = self.admin_api().post("/api/tally/invoice-sync/", {"invoice": invoice.pk},
                                              format="json", **scope_headers)
            self.assertIn(prepared.status_code, (200, 201), prepared.data)
        job = invoice.tally_sync_jobs.get()
        fleet_admin = f"/api/tally/connections/{self.first.pk}/fleet/"
        with self.settings(TALLY_SYNTHETIC_FLEET_ENABLED=True):
            created = self.admin_api().post(fleet_admin, {"action": "initialize", "isolated_fixture": True},
                                            format="json", **scope_headers)
            self.assertEqual(created.status_code, 200, created.data)
            invitation = self.admin_api().post(fleet_admin, {"action": "invite"}, format="json", **scope_headers)
            self.assertEqual(invitation.status_code, 201, invitation.data)
            enrolled = fleet_call("enroll", {**invitation.data, "installation": str(uuid4()), "protocol": 1})
            self.assertEqual(enrolled.status_code, 201, enrolled.data)
            device = enrolled.data
            opened = fleet_call("open", device=device)
            self.assertEqual(opened.status_code, 200, opened.data)
            window = opened.data["window"]
            held = fleet_call("claim_optional_invoice", device=device, window=window)
            self.assertEqual(held.data, {"claim": None})

        company = str(self.first.dataset_observed_guid)
        TallyCompanyConnection.objects.filter(pk=self.first.pk).update(verified_company_identifier="")
        approval = {"connection": self.first.pk, "dataset": self.a.pk, "company_guid": company,
                    "agent": self.first.agent.pk, "workspace_revision": operating_context(self.brand.pk).provenance,
                    "company": self.first.name, "components": {"ledgers": {"count": 1}},
                    "endpoint": "http://127.0.0.1:9000/", "optional_sales": {
                        "prepare": True, "job_id": job.pk, "approval_sha256": job.invoice_snapshot["approval_sha256"],
                        "installation": device["installation"], "data_directory": r"C:\isolated\tally",
                        "provider_version": "1.1.7.1",
                    }}
        middleware = ["apps.tally.qualification_http.local_qualification_only", *settings.MIDDLEWARE]
        preparation = {**approval, "optional_sales": {"prepare": True}}
        with (self.settings(TALLY_ACTUAL_DOCKER_QUALIFICATION=True, TALLY_ACTUAL_MASTER_BASELINE=approval,
                            TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness, MIDDLEWARE=middleware,
                            TALLY_ACTUAL_HTTPS_HOST=https_headers["HTTP_HOST"],
                            ALLOWED_HOSTS=["127.0.0.1", https_headers["HTTP_HOST"]]),
              mock.patch("apps.tally.qualification_http.require_actual_database", return_value=approval) as database,
              mock.patch("apps.tally.master_sync.require_actual_database", return_value=approval),
              mock.patch("apps.tally.master_sync.require_actual", return_value=approval)):
            connector = self.connector_api(self.token)
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE=preparation):
                database.return_value = preparation
                overview = self.admin_api().get("/api/tally/overview/", **scope_headers)
                self.assertEqual(overview.status_code, 200, overview.data)
                current = next(row for row in overview.data["connections"] if row["id"] == self.first.pk)
                self.assertTrue(current["installed_optional_preparation"])
                readiness = self.admin_api().get(f"/api/tally/connections/{self.first.pk}/accounting-readiness/",
                                                 {"preview": "true"}, **scope_headers)
                self.assertEqual(readiness.status_code, 200, readiness.data)
                self.assertNotIn("company_identity_not_verified", {issue["code"] for issue in readiness.data["issues"]})
                lookups = self.admin_api().get("/api/tally/ledgers/", {
                    "connection": self.first.pk, "purpose": "invoice_setup", "page_size": 500,
                }, **scope_headers)
                self.assertEqual(lookups.status_code, 200, lookups.data)
                self.assertIn(self.config["sales_ledger"], {row["name"] for row in lookups.data["results"]})
                self.assertTrue(all(not row["is_customer"] for row in lookups.data["results"]))
                forwarded = self.admin_api().get("/api/tally/overview/", HTTP_X_FORWARDED_FOR="127.0.0.1", **scope_headers)
                self.assertEqual(forwarded.status_code, 403)
                held = fleet_call("claim_optional_invoice", device=device, window=window)
                self.assertEqual(held.status_code, 403)
                held = fleet_call("claim_optional_invoice", device=device, window=window, hosted=True)
                self.assertEqual(held.status_code, 403)
                self.assertEqual(self.admin_api().post(f"/api/tally/invoice-sync/{job.pk}/test-import/",
                                                      {}, format="json", **scope_headers).status_code, 403)
                replay = self.admin_api().post("/api/tally/invoice-sync/", {"invoice": invoice.pk},
                                               format="json", **scope_headers)
                self.assertEqual(replay.status_code, 200, replay.data)
                self.assertEqual(replay.data["id"], job.pk)
            database.return_value = approval
            approved = self.admin_api().get(f"/api/orders/invoices/{invoice.pk}/", **scope_headers)
            self.assertTrue(approved.data["tally_mapping"]["optional_execution_approved"])
            workspace = connector.get("/api/tally/connector/workspace/", **{**scope_headers, **https_headers},
                HTTP_X_TALLY_INSTALLATION=device["installation"], HTTP_X_TALLY_INSTALLATION_KEY=device["secret"])
            self.assertTrue(workspace.data["installed_optional_sales"])
            self.assertEqual(workspace.data["connector_id"], str(self.first.agent.identifier))
            unaffiliated = connector.get("/api/tally/connector/workspace/", **{**scope_headers, **https_headers})
            self.assertFalse(unaffiliated.data.get("installed_optional_sales", False))
            denied = fleet_call("claim_optional_invoice", device=device, window=str(uuid4()), hosted=True)
            self.assertTrue(400 <= denied.status_code < 500, denied.data)
            denied = fleet_call("claim_optional_invoice", device={**device, "secret": "0" * 48}, window=window, hosted=True)
            self.assertEqual(denied.status_code, 403)
            denied = fleet_call("claim_optional_invoice", device={**device, "installation": str(uuid4())}, window=window, hosted=True)
            self.assertEqual(denied.status_code, 403)
            unapproved = {**approval, "optional_sales": {**approval["optional_sales"], "approval_sha256": "0" * 64}}
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE=unapproved):
                wrong_digest = fleet_call("claim_optional_invoice", device=device, window=window, hosted=True)
                self.assertTrue(400 <= wrong_digest.status_code < 500, wrong_digest.data)
            claimed = fleet_call("claim_optional_invoice", device=device, window=window, hosted=True)
            self.assertEqual(claimed.status_code, 200, claimed.data)
            claim = claimed.data["claim"]
            self.assertEqual(claim["scope"]["provider_window"], window)
            state = fleet_call("status", device=device, hosted=True)
            self.assertEqual(state.data["unstarted_optional_window"], window)
            reissued = fleet_call("claim_optional_invoice", device=device, window=window, hosted=True)
            self.assertEqual(reissued.status_code, 200, reissued.data)
            self.assertEqual(reissued.data["claim"], claim)
            unavailable = {"scope": claim["scope"], "status": "NEEDS_REVIEW", "company_unavailable": True}
            if company_unavailable:
                existing_vouchers = TallyVoucher.objects.filter(connection=self.first).count()
                for _ in range(2):
                    held = fleet_call("report_optional_invoice", {"proof": unavailable}, device=device, window=window, hosted=True)
                    self.assertEqual(held.data, {"status": "NEEDS_REVIEW"})
                job.refresh_from_db()
                self.assertEqual(job.error_code, "REHEARSAL_STOPPED")
                self.assertIn("original Tally company", job.error_message)
                self.assertEqual(TallyVoucher.objects.filter(connection=self.first).count(), existing_vouchers)
                self.assertEqual(job.attempt_count, 1)
                return
            authorized = fleet_call("recheck_optional_invoice", {"proof": claim["scope"]}, device=device, window=window, hosted=True)
            self.assertEqual(authorized.data, {"authorized": True})
            rejected = fleet_call("report_optional_invoice", {"proof": unavailable}, device=device, window=window, hosted=True)
            self.assertEqual(rejected.status_code, 400, rejected.data)
            self.assertNotIn("unstarted_optional_window", fleet_call("status", device=device, hosted=True).data)
            claimed_after_recheck = fleet_call("claim_optional_invoice", device=device, window=window, hosted=True)
            self.assertGreaterEqual(claimed_after_recheck.status_code, 400)
            second_send = fleet_call("recheck_optional_invoice", {"proof": claim["scope"]}, device=device, window=window, hosted=True)
            self.assertGreaterEqual(second_send.status_code, 400)
            foreign = self._optional_readback(claim, identity=f"{uuid4()}-00000049")
            rejected = fleet_call("report_optional_invoice", {"proof": foreign}, device=device, window=window, hosted=True)
            self.assertGreaterEqual(rejected.status_code, 400)
            report = self._optional_readback(claim, identity=f"{company}-00000049")
            for _ in range(2):
                completed = fleet_call("report_optional_invoice", {"proof": report}, device=device, window=window, hosted=True)
                self.assertEqual(completed.data, {"status": "OPTIONAL_PENDING"})
            no_second_claim = fleet_call("claim_optional_invoice", device=device, window=window, hosted=True)
            self.assertEqual(no_second_claim.data, {"claim": None})
        self.assertEqual(TallyVoucher.objects.filter(connection=self.first, external_id=f"{company}-00000049",
                                                    is_optional=True, source_transport="XML").count(), 1)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase7b_exact_readback_replay_conflict_and_atomic_rollback(self):
        connector = self.first.agent
        installation = uuid4()
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            invoice, job = self._prepare_rehearsal_invoice()
            snapshot = invoice.approved_tally_snapshot
            stock = self.dispatch_state()["stock"]
            history = canonical_hash(self.invoice.approved_tally_snapshot)
            claim = claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=installation)
            scope = claim["scope"]
            with self.assertRaisesMessage(ValidationError, "first untouched"):
                claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=installation)
            with self.assertRaisesMessage(ValidationError, "original rehearsal claim"):
                recheck_optional_invoice(job_id=job.pk, connector=connector, scope={**scope, "installation_id": str(uuid4())})
            recheck_optional_invoice(job_id=job.pk, connector=connector, scope=scope)
            with self.assertRaisesMessage(ValidationError, "already been authorized"):
                recheck_optional_invoice(job_id=job.pk, connector=connector, scope=scope)
            ordinary = self.connector_api(self.token).post(
                f"/api/tally/connector/invoice-sync/{job.pk}/report/",
                {"status": "OPTIONAL_PENDING", "tally_company_identifier": self.first.external_id},
                format="json", **headers(self.brand),
            )
            self.assertEqual(ordinary.status_code, 403, ordinary.data)
            report = self._optional_readback(claim)
            for change in ({"optional": False}, {"voucher_guid": str(UUID(int=0))},
                           {"company_guid": str(uuid4())}, {"master_id": 74}, {"accounting": {"total": "17849"}}):
                with self.subTest(change=change), self.assertRaisesMessage(ValidationError, "single acknowledged"):
                    report_optional_invoice(job_id=job.pk, connector=connector,
                                            report={**report, "readback": {**report["readback"], **change}})
            with mock.patch("apps.tally.invoice_rehearsal.TallyInvoiceSyncAction.objects.create", side_effect=RuntimeError("audit")):
                with self.assertRaisesMessage(RuntimeError, "audit"):
                    report_optional_invoice(job_id=job.pk, connector=connector, report=report)
            self.assertFalse(TallyVoucher.objects.filter(external_id=report["readback"]["voucher_guid"]).exists())
            job.refresh_from_db()
            self.assertEqual(job.status, "PROCESSING")
            with transaction.atomic():
                TallyVoucher.objects.create(company=self.brand, connection=self.first,
                    external_id=report["readback"]["voucher_guid"].upper(), reference_number="prior-outcome")
                with self.assertRaisesMessage(ValidationError, "already belongs"):
                    report_optional_invoice(job_id=job.pk, connector=connector, report=report)
                transaction.set_rollback(True)
            def associate():
                return report_optional_invoice(job_id=job.pk, connector=connector, report=report)
            result, replay = self.race(associate, associate)
            self.assertEqual(replay.verified_at, result.verified_at)
            self.assertEqual(result.status, "OPTIONAL_PENDING")
            self.assertEqual(result.voucher_state, "OPTIONAL_PENDING")
            with self.assertRaises(ValidationError):
                report_optional_invoice(job_id=job.pk, connector=connector, report={
                    **report, "readback": {**report["readback"], "voucher_number": "OTHER"},
                })
            voucher = TallyVoucher.objects.get(pk=result.reconciliation_details["voucher_id"])
            self.assertTrue(voucher.is_optional)
            self.assertEqual(voucher.voucher_number, "MOCK-52")
            self.assertEqual(job.actions.filter(action="SYNTHETIC_OPTIONAL_READBACK").count(), 1)
            repeated = self.admin_api().post("/api/tally/invoice-sync/", {"invoice": invoice.pk},
                format="json", **headers(self.brand))
            self.assertEqual(repeated.status_code, 200, repeated.data)
            self.assertEqual(repeated.data["id"], job.pk)
            self.assertEqual(repeated.data["status"], "OPTIONAL_PENDING")
            self.assertEqual(self.dispatch_state()["stock"], stock)
            self.assertEqual(DispatchInvoice.objects.filter(dispatch_order=self.order).count(), 1)
            self.assertEqual(self.order.pk, result.order_id)
            invoice.refresh_from_db()
            self.invoice.refresh_from_db()
            self.assertEqual(invoice.approved_tally_snapshot, snapshot)
            self.assertEqual(canonical_hash(self.invoice.approved_tally_snapshot), history)
            print("PHASE7B_ASSOCIATION " + json.dumps({
                "scope": scope, "report": report, "voucher_projection_id": voucher.pk, "job_status": result.status,
                "committed_verifications": 1, "exact_report_replay": True, "conflicting_readback_rejected": True,
                "verification_audit_rollback": True, "physical_stock_before": stock[0]["stock"],
                "physical_stock_after": self.dispatch_state()["stock"][0]["stock"],
                "historical_invoice_sha256_before_and_after": history,
            }), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase7b_competing_claim_expiry_and_holds(self):
        connector = self.first.agent
        installation = uuid4()
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            invoice, job = self._prepare_rehearsal_invoice()
            held = self.connector_api(self.token).get("/api/tally/connector/invoice-sync/",
                {"tally_company_identifier": self.first.external_id, "supports_invoice_reconciliation": "true"},
                **headers(self.brand))
            self.assertIsNone(held.data["job"])
            foreign = TallyCompanyConnection.objects.create(
                company=Brand.objects.create(name="Foreign rehearsal fixture"), external_id=str(uuid4()),
            )
            foreign_connector = TallyAgent(connection=foreign)
            foreign_connector.issue_token()
            foreign_connector.save()
            with self.assertRaises(ValidationError):
                claim_optional_invoice(job_id=job.pk, connector=foreign_connector, installation_id=installation)
            with transaction.atomic():
                TallyCompanyConnection.objects.filter(pk=self.first.pk).update(is_enabled=False, retired_at=self.now)
                with self.assertRaises(ValidationError):
                    claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=installation)
                transaction.set_rollback(True)
            with transaction.atomic():
                advance_workspace_revision(tenant=self.brand, expected_revision=1)
                with self.assertRaises(ValidationError):
                    claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=installation)
                transaction.set_rollback(True)
            for changes in ({"sync_intent": "REGULAR"}, {"status": "NEEDS_REVIEW"},
                            {"invoice_snapshot": {**job.invoice_snapshot, "total": "0"}}):
                TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(**changes)
                with self.assertRaises(ValidationError):
                    claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=installation)
                TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(**{key: getattr(job, key) for key in changes})

            def claim():
                try:
                    return claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=installation)
                except ValidationError:
                    return None

            first, second = self.race(claim, claim)
            self.assertIsNotNone(first)
            self.assertIsNone(second)
            scope = first["scope"]
            recheck_optional_invoice(job_id=job.pk, connector=connector, scope=scope)
            TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(claim_expires_at=self.now - timedelta(seconds=1))
            with self.assertRaisesMessage(ValidationError, "lease expired"):
                report_optional_invoice(job_id=job.pk, connector=connector, report={"scope": scope, "status": "NEEDS_REVIEW"})
            self.connector_api(self.token).get("/api/tally/connector/invoice-sync/",
                {"tally_company_identifier": self.first.external_id, "supports_invoice_reconciliation": "true"},
                **headers(self.brand))
            job.refresh_from_db()
            self.assertEqual(job.status, "NEEDS_REVIEW")
            self.assertEqual(job.error_code, "OUTCOME_UNKNOWN")
            self.assertFalse(TallyVoucher.objects.filter(reference_number=invoice.approved_tally_snapshot["external_reference"]).exists())
            with self.assertRaises(ValidationError):
                claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=installation)
            print("PHASE7B_EXPIRED " + json.dumps({
                "job_id": job.pk, "status": job.status, "error_code": job.error_code,
                "attempt_count": job.attempt_count, "further_claim_rejected": True,
            }), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE7B_DOTNET_ROUNDTRIP"), "requires the explicit Windows fixture round trip")
    def test_phase7b_windows_report_matches_the_actual_sealed_backend_snapshot(self):
        connector = self.first.agent
        self.use_native_accounting_master_ids()
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            invoice, job = self._prepare_rehearsal_invoice(inventory=True)
            scope = claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=uuid4())
            root = Path(__file__).resolve().parents[3]
            project = root / "tally-agent/tests/StockFlowTallyAgent.Tests/StockFlowTallyAgent.Tests.csproj"
            with TemporaryDirectory(prefix="stockflow-phase7b-roundtrip-") as directory:
                claim_path, report_path = Path(directory) / "claim.json", Path(directory) / "report.json"
                claim_path.write_text(json.dumps(scope), encoding="utf-8")
                env = {**os.environ, "STOCKFLOW_RUN_LOCAL_TALLY_READONLY": "0",
                       "STOCKFLOW_PHASE7B_CLAIM_PATH": str(claim_path), "STOCKFLOW_PHASE7B_REPORT_PATH": str(report_path)}
                recheck_optional_invoice(job_id=job.pk, connector=connector, scope=scope["scope"])
                completed = subprocess.run(["dotnet", "test", str(project), "--no-build", "--verbosity", "quiet",
                    "--filter", "FullyQualifiedName~OptionalInvoiceRecoveryTests.ActualBackendContractRoundTrip"],
                    env=env, capture_output=True, text=True, timeout=90, check=False)
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
                report = json.loads(report_path.read_text(encoding="utf-8"))
            applied = report_optional_invoice(job_id=job.pk, connector=connector, report=report)
            self.assertEqual(applied.status, "OPTIONAL_PENDING")
            self.assertEqual(report["readback"]["accounting"], approved_accounting(invoice.approved_tally_snapshot))
            print("PHASE7B_ROUNDTRIP " + json.dumps({"scope": scope["scope"], "report": report,
                  "voucher_projection_id": applied.reconciliation_details["voucher_id"]}), flush=True)

    def _phase7c_packed_order(self, lots):
        self.config["ledger_group"] = self.group.name
        self.save_config()
        api = self.admin_api()
        scope_headers = headers(self.brand)

        def request(method, url, data=None, expected=200, client=api):
            response = getattr(client, method)(url, data or {}, format="json", **scope_headers)
            self.assertEqual(response.status_code, expected, response.data)
            return response.data

        customer_id = request("post", "/api/customers/", {
            "name": f"Phase 7C buyer {uuid4().hex[:8]}", "agent": self.agent.pk, "state": "Maharashtra", "state_code": "27",
            "gst_registration_type": "UNREGISTERED",
        }, 201)["id"]
        customer = Customer.objects.get(pk=customer_id)
        ledger_job = customer.tally_ledger_jobs.get()
        request("post", f"/api/tally/ledger-sync/{ledger_job.pk}/approve/")
        response = self.connector_api(self.token).get("/api/tally/connector/ledger-sync/",
            {"tally_company_identifier": self.first.external_id}, **scope_headers)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["job"]["id"], ledger_job.pk)
        ledger_job.refresh_from_db()
        ledger_job = apply_verified_ledger_readback(job_id=ledger_job.pk, connector=self.first.agent, evidence={
            **ledger_job.ledger_snapshot, "job_id": ledger_job.pk, "claim_attempt": ledger_job.attempt_count,
            "ledger_guid": str(uuid4()), "import_master_id": 55, "ledger_master_id": 55,
        })
        self.assertEqual(ledger_job.status, "SYNCED_VERIFIED")
        order_id = request("post", "/api/orders/", {"customer": customer_id, "agent": self.agent.pk}, 201)["id"]
        self.order = Order.objects.get(pk=order_id)
        stock_weights = {}
        for index, (rate, pieces, initial) in enumerate(lots):
            item = Item.objects.create(brand=self.brand, name=f"Phase 7C garment {index}", item_type=size_chart(self.brand, 'Shirts'),
                                       type="gents", price=rate)
            variant = ItemVariant.objects.create(item=item)
            sizes = {"S": 1, "M,L,XL": 3, "XXL": 1} if pieces % 5 == 0 and initial % 5 == 0 else {"M,L,XL": 3}
            pieces_per_set = sum(sizes.values())
            self.assertEqual((pieces % pieces_per_set, initial % pieces_per_set), (0, 0))
            for size, weight in sizes.items():
                stock = ItemVariantSize.objects.create(item_variant=variant, size=size, stock=initial // pieces_per_set)
                stock_weights[stock.pk] = weight
            request("post", f"/api/orders/{order_id}/add-item/", {
                "qr_code": str(variant.qr_code), "size_group": "S,M,L,XL,XXL" if pieces_per_set == 5 else "M,L,XL",
                "quantity": pieces // pieces_per_set,
            }, 201)
        request("post", f"/api/orders/{order_id}/place-order/")
        for line in self.order.items.all():
            request("patch", f"/api/orders/order-items/{line.pk}/", {
                "packed_quantity": line.quantity * get_piece_count(line.size_group, line.item_type),
            })
        request("patch", f"/api/orders/{order_id}/", {"status": "PACKED"})
        self.order.refresh_from_db()
        self.lines = list(self.order.items.all())
        self.selected = {line.pk: line.quantity for line in self.lines}
        return ledger_job, stock_weights

    def _phase7c_committed_optional(self):
        invoice, job = self._prepare_rehearsal_invoice()
        installation = uuid4()
        claim = claim_optional_invoice(job_id=job.pk, connector=self.first.agent, installation_id=installation)
        recheck_optional_invoice(job_id=job.pk, connector=self.first.agent, scope=claim["scope"])
        return invoice, report_optional_invoice(job_id=job.pk, connector=self.first.agent,
                                               report=self._optional_readback(claim)), installation

    def _phase7c_report(self, job, installation, *, complete=True, candidate_changes=None, empty=False, duplicate=False):
        ticket = issue_optional_observation(job_id=job.pk, connector=self.first.agent, installation_id=installation)
        scope = ticket["scope"]
        snapshot = job.invoice_snapshot
        row = {"voucher_guid": scope["voucher_guid"], "master_id": scope["master_id"], "optional": False,
               "cancelled": False, "deleted": False, "voucher_number": "MOCK-REGULAR-89",
               "accounting": observation_accounting(snapshot), **(candidate_changes or {})}
        return {"scope": scope, "observed_at": timezone.now().isoformat(), "capture": {
            "company_guid": scope["company_guid"], "company_name": snapshot["tally_company_name"],
            "complete": complete, "ambiguous": False, "candidates": [] if empty else [row] * (2 if duplicate else 1),
        }}

    def _phase7c_apply(self, job, report):
        return report_optional_observation(job_id=job.pk, connector=self.first.agent, report=report)

    def _switch_findings(self, job):
        result = switching_readiness(actor_id=self.admin.pk, brand_id=self.brand.pk)
        refs = [["tally.TallyInvoiceSyncJob", job.pk], ["tally.TallyVoucher", job.reconciliation_details.get("voucher_id")]]
        return sorted(finding["code"] for finding in result["operational"] if finding["record"] in refs)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE7C_DOTNET_ROUNDTRIP"), "requires the explicit Windows fixture round trip")
    def test_phase7c_complete_windows_lifecycle(self):
        connector = self.first.agent
        root = Path(__file__).resolve().parents[3]
        project = root / "tally-agent/tests/StockFlowTallyAgent.Tests/StockFlowTallyAgent.Tests.csproj"
        history = canonical_hash(self.invoice.approved_tally_snapshot)
        for inventory in (False, True):
            with self.subTest(inventory=inventory), self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
                ledger_job, stock_weights = self._phase7c_packed_order([(330, 10, 55), (330, 20, 55), (350, 15, 54), (370, 5, 55)])
                invoice, job = self._prepare_rehearsal_invoice(inventory=inventory, use_packed_order=True)
                snapshot = deepcopy(invoice.approved_tally_snapshot)
                stock = self.dispatch_state()["stock"]
                balances = list(current_outstanding(self.brand, self.first).values_list("pk", "signed_balance"))
                self.assertEqual(balances, [])
                retained_legacy_balance = type(self.balance).objects.values().get(pk=self.balance.pk)
                self.assertEqual(retained_legacy_balance["signed_balance"], Decimal(37))
                self.assertIn("UNRESOLVED_INVOICE_JOB", self._switch_findings(job))
                installation = uuid4()
                creation = claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=installation)
                recheck_optional_invoice(job_id=job.pk, connector=connector, scope=creation["scope"])
                with TemporaryDirectory(prefix="stockflow-phase7c-roundtrip-") as directory:
                    claim_path, report_path, provider_path, ticket_path, observation_path = (
                        Path(directory) / name for name in ("claim.json", "creation.json", "provider.xml", "ticket.json", "observations.json"))
                    env = {**os.environ, "STOCKFLOW_RUN_LOCAL_TALLY_READONLY": "0",
                           "STOCKFLOW_PHASE7B_CLAIM_PATH": str(claim_path), "STOCKFLOW_PHASE7B_REPORT_PATH": str(report_path),
                           "STOCKFLOW_PHASE7C_PROVIDER_PATH": str(provider_path), "STOCKFLOW_PHASE7C_TICKET_PATH": str(ticket_path),
                           "STOCKFLOW_PHASE7C_OBSERVATION_PATH": str(observation_path)}

                    def windows(test):
                        completed = subprocess.run(["dotnet", "test", str(project), "--no-build", "--verbosity", "quiet",
                            "--filter", f"FullyQualifiedName~OptionalInvoiceRecoveryTests.{test}"], env=env,
                            capture_output=True, text=True, timeout=90, check=False)
                        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

                    claim_path.write_text(json.dumps(creation), encoding="utf-8")
                    windows("ActualBackendContractRoundTrip")
                    report = json.loads(report_path.read_text(encoding="utf-8"))
                    optional = report_optional_invoice(job_id=job.pk, connector=connector, report=report)
                    self.assertEqual(optional.status, "OPTIONAL_PENDING")
                    self.assertEqual(optional.tally_voucher_number, "MOCK-52")
                    blockers_before = self._switch_findings(optional)
                    self.assertIn("OPTIONAL_VOUCHER_REVIEW", blockers_before)
                    old = self._phase7c_report(optional, installation, candidate_changes={"optional": True})
                    TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(reconciliation_details={
                        **TallyInvoiceSyncJob.objects.get(pk=job.pk).reconciliation_details,
                        "observation_window": {**old["scope"], "expires_at": timezone.now().isoformat()},
                    })
                    ticket = issue_optional_observation(job_id=job.pk, connector=connector, installation_id=installation)
                    ticket_path.write_text(json.dumps(ticket), encoding="utf-8")
                    windows("ActualBackendObservationRoundTrip")
                    result = json.loads(observation_path.read_text(encoding="utf-8"))
                capture = result["reports"]["regular"]
                observed = self._phase7c_apply(job, capture)
                self.assertEqual(self._phase7c_apply(job, capture), observed)
                with self.assertRaisesMessage(ValidationError, "stale"):
                    self._phase7c_apply(job, old)
                job.refresh_from_db()
                voucher = TallyVoucher.objects.get(pk=job.reconciliation_details["voucher_id"])
                self.assertEqual((job.status, job.voucher_state, voucher.is_optional), ("SYNCED", "REGULAR_VERIFIED", False))
                self.assertEqual(job.verified_at, optional.verified_at)
                self.assertEqual(job.tally_voucher_number, "MOCK-REGULAR-89")
                self.assertEqual(job.reconciliation_details["creation_receipt"], report["receipt"])
                self.assertEqual(job.reconciliation_details["creation_readback"], report["readback"])
                self.assertEqual(capture["capture"]["candidates"][0]["accounting"], observation_accounting(snapshot))
                blockers_after = self._switch_findings(job)
                self.assertEqual(blockers_after, [])
                invoice.refresh_from_db()
                self.invoice.refresh_from_db()
                self.assertEqual(invoice.approved_tally_snapshot, snapshot)
                self.assertEqual(canonical_hash(self.invoice.approved_tally_snapshot), history)
                self.assertEqual(DispatchInvoice.objects.filter(dispatch_order_id=job.order_id).count(), 1)
                self.assertEqual(TallyInvoiceSyncJob.objects.filter(invoice=invoice).count(), 1)
                self.assertEqual(job.actions.filter(action="SYNTHETIC_VOUCHER_OBSERVATION").count(), 1)
                self.assertEqual(self.dispatch_state()["stock"], stock)
                self.assertEqual(list(current_outstanding(self.brand, self.first).values_list("pk", "signed_balance")), balances)
                self.assertEqual(type(self.balance).objects.values().get(pk=self.balance.pk), retained_legacy_balance)
                self.assertEqual(result["additional_create_requests"], 0)
                self.assertEqual(result["alter_requests"], 0)
                print("PHASE7C_LIFECYCLE " + json.dumps({
                    "invoice_id": invoice.pk, "original_order_id": invoice.original_order_id, "shipment_id": job.order_id,
                    "local_invoice_number": invoice.invoice_number, "approval_sha256": snapshot["approval_sha256"],
                    "customer_id": job.customer_id, "verified_ledger_guid": str(ledger_job.tally_ledger_identifier),
                    "grouped_accounting": approved_accounting(snapshot), "original_receipt_and_readback": report,
                    "voucher_projection_id": voucher.pk, "observation": capture, "result": observed,
                    "idempotent_replay": True, "stale_optional_rejected": True,
                    "switching_blockers_before": blockers_before, "switching_blockers_after": blockers_after,
                    "physical_stock_before_and_after": sum(row["stock"] * stock_weights.get(row["id"], 0) for row in stock),
                    "historical_invoice_digest_before_and_after": history,
                    **{key: value for key, value in result.items() if key != "reports"},
                }), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase7c_stock_missing_discrepancy_and_duplicates(self):
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            _, stock_weights = self._phase7c_packed_order([(330, 100, 500)])
            TallyStockMaster.objects.filter(pk=self.stock_master.pk).update(closing_balance=0)
            invoice, job = self._prepare_rehearsal_invoice(use_packed_order=True)
            def stock_pieces():
                return sum(row.stock * stock_weights[row.pk] for row in ItemVariantSize.objects.filter(pk__in=stock_weights))
            self.assertEqual(stock_pieces(), 400)
            lines = list(self.order.items.values("quantity", "packed_quantity", "stock_reserved", "item_price"))
            price = Item.objects.get(pk=self.lines[0].item_id).price
            installation = uuid4()
            claim = claim_optional_invoice(job_id=job.pk, connector=self.first.agent, installation_id=installation)
            recheck_optional_invoice(job_id=job.pk, connector=self.first.agent, scope=claim["scope"])
            job = report_optional_invoice(job_id=job.pk, connector=self.first.agent, report=self._optional_readback(claim))
            optional = self._phase7c_apply(job, self._phase7c_report(job, installation, candidate_changes={"optional": True}))
            self.assertEqual(optional["outcome"], "OPTIONAL_VERIFIED")
            self.stock_master.refresh_from_db()
            self.assertEqual(self.stock_master.closing_balance, 0)
            partial = self._phase7c_apply(job, self._phase7c_report(job, installation, complete=False, empty=True))
            self.assertEqual(partial["outcome"], "INCOMPLETE_CAPTURE")
            job.refresh_from_db()
            self.assertEqual(job.status, "OPTIONAL_PENDING")
            regular_report = self._phase7c_report(job, installation, candidate_changes={"voucher_number": ""})
            regular = self._phase7c_apply(job, regular_report)
            self.assertEqual(self._phase7c_apply(job, regular_report), regular)
            self.assertEqual(regular["outcome"], "REGULAR_VERIFIED")
            self.assertFalse(regular["number_verified"])
            job.refresh_from_db()
            self.assertEqual(self._switch_findings(job), [])
            self.assertEqual(self._phase8a_scope(job).data["classification"], "NUMBER_UNVERIFIED")
            original = observation_accounting(invoice.approved_tally_snapshot)
            discrepancy = self._phase7c_apply(job, self._phase7c_report(job, installation,
                candidate_changes={"accounting": {**original, "rounding": "0.01"}}))
            self.assertEqual(discrepancy["outcome"], "ACCOUNTING_DISCREPANCY")
            self.assertFalse(discrepancy["observed_optional"])
            self.assertEqual(discrepancy["fields"], ["rounding"])
            missing = self._phase7c_apply(job, self._phase7c_report(job, installation, empty=True))
            duplicate = self._phase7c_apply(job, self._phase7c_report(job, installation, duplicate=True))
            self.assertEqual(missing["outcome"], "VOUCHER_MISSING")
            self.assertEqual(duplicate["outcome"], "DUPLICATE_VOUCHER")
            job.refresh_from_db()
            self.assertEqual((job.status, job.voucher_state), ("NEEDS_REVIEW", "REGULAR_VERIFIED"))
            self.assertIn("VOUCHER_OBSERVATION_REVIEW", self._switch_findings(job))
            voucher = TallyVoucher.objects.get(pk=job.reconciliation_details["voucher_id"])
            running = TallySyncRun.objects.create(company=self.brand, connection=self.first, status="RUNNING",
                source_snapshot_at=timezone.now(), workspace_revision=1, expected_voucher_batches=1)
            with self.assertRaisesMessage(SyncConflict, "scoped read-only"):
                upload_vouchers(running, 0, [{"external_id": "{" + voucher.external_id.upper() + "}",
                                             "voucher_number": "Unverified", "is_optional": True}])
            upsert_stock_masters(running, [{"external_id": self.stock_master.external_id, "guid": self.stock_master.guid,
                "name": self.stock_master.name, "closing_balance": -100, "unit": "pcs", "hsn": "6105"}])
            self.stock_master.refresh_from_db()
            self.assertEqual(self.stock_master.closing_balance, Decimal(-100))
            self.assertEqual(stock_pieces(), 400)
            self.assertEqual(list(self.order.items.values("quantity", "packed_quantity", "stock_reserved", "item_price")), lines)
            self.assertEqual(Item.objects.get(pk=self.lines[0].item_id).price, price)
            print("PHASE7C_REVIEW " + json.dumps({"invoice_id": invoice.pk, "order_id": job.order_id,
                "physical_stock_fixture_initial": 500, "physical_stock_after_shipment_and_observation": stock_pieces(),
                "tally_stock_fixture_optional": 0, "observed_synthetic_tally_stock_regular": str(self.stock_master.closing_balance),
                "switched_back_to_review": self._switch_findings(job), "partial_capture": partial,
                "regular_without_number": regular, "discrepancy": discrepancy, "missing": missing, "duplicate": duplicate,
            }), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase7c_identity_and_atomic_observation(self):
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            invoice, job, installation = self._phase7c_committed_optional()
            report = self._phase7c_report(job, installation, candidate_changes={
                "voucher_guid": "{" + job.tally_voucher_identifier.upper() + "}", "voucher_number": "MOCK-52",
            })
            self.assertEqual(self._phase7c_apply(job, report)["outcome"], "REGULAR_VERIFIED")
            for change, expected in (
                ({"voucher_guid": str(uuid4()), "voucher_number": "MOCK-52"}, "VOUCHER_IDENTITY_UNVERIFIED"),
                ({"voucher_guid": None}, "VOUCHER_IDENTITY_UNVERIFIED"),
                ({"voucher_guid": str(UUID(int=0))}, "VOUCHER_IDENTITY_UNVERIFIED"),
                ({"voucher_guid": "73"}, "VOUCHER_IDENTITY_UNVERIFIED"),
                ({"voucher_guid": "invalid-id"}, "VOUCHER_IDENTITY_UNVERIFIED"),
                ({"master_id": 74}, "MASTER_ID_UNVERIFIED"),
                ({"cancelled": True}, "VOUCHER_CANCELLED"),
                ({"deleted": True}, "VOUCHER_DELETED"),
                ({"optional": True}, "UNEXPECTED_OPTIONAL"),
            ):
                with self.subTest(change=change):
                    evidence = self._phase7c_report(job, installation, candidate_changes=change)
                    observed = self._phase7c_apply(job, evidence)
                    self.assertEqual(observed["outcome"], expected)
                    self.assertEqual(self._phase7c_apply(job, evidence), observed)
            job.refresh_from_db()
            self.assertEqual((job.status, job.voucher_state), ("NEEDS_REVIEW", "REGULAR_VERIFIED"))
            self.assertEqual(job.attempt_count, 1)

            pending = self._phase7c_report(job, installation)

            def replace_credential():
                with commercial_operation(self.brand.pk):
                    current = TallyAgent.objects.get(pk=self.first.agent.pk)
                    current.issue_token()
                    current.save(update_fields=["token_hash"])

            def stale_credential():
                with self.assertRaisesMessage(ValidationError, "current registered"):
                    self._phase7c_apply(job, pending)

            self.race(replace_credential, stale_credential)
            self.assertEqual(job.actions.filter(action="SYNTHETIC_VOUCHER_OBSERVATION").count(), 10)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase7c_scope_rollback_and_duplicate_report_race(self):
        connector = self.first.agent
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            _, job, installation = self._phase7c_committed_optional()
            report = self._phase7c_report(job, installation)
            with self.assertRaisesMessage(ValidationError, "already in progress"):
                self._phase7c_report(job, installation)
            with self.assertRaisesMessage(ValidationError, "company evidence"):
                self._phase7c_apply(job, {**report, "capture": {**report["capture"], "company_guid": str(uuid4())}})
            for changes in ({"workspace_revision": 2}, {"connection_id": 99999}, {"approval_sha256": "0" * 64},
                            {"job_id": job.pk + 1}, {"installation_id": str(uuid4())}):
                with self.subTest(changes=changes), self.assertRaises(ValidationError):
                    self._phase7c_apply(job, {**report, "scope": {**report["scope"], **changes}})
            with transaction.atomic():
                advance_workspace_revision(tenant=self.brand, expected_revision=1)
                with self.assertRaises(ValidationError):
                    self._phase7c_apply(job, report)
                transaction.set_rollback(True)
            with transaction.atomic():
                TallyAgent.objects.filter(pk=connector.pk).update(revoked_at=timezone.now())
                with self.assertRaises(ValidationError):
                    self._phase7c_apply(job, report)
                transaction.set_rollback(True)
            identity = UUID(self.first.external_id)
            weaker = TallyCompanyConnection.objects.create(company=self.brand, external_id=identity.hex,
                name="Retired technical fixture", is_enabled=False)
            previous_connector = TallyAgent.objects.create(connection=weaker)
            fixtures.bind(self.brand, self.a, weaker, VerifiedConnectionObservation(
                self.brand.pk, weaker.pk, identity, timezone.now(), "CONNECTOR_XML", previous_connector.identifier,
            ))
            TallyCompanyConnection.objects.filter(pk=weaker.pk).update(retired_at=timezone.now())
            with transaction.atomic():
                TallyVoucher.objects.create(company=self.brand, connection=weaker,
                    external_id=job.tally_voucher_identifier.upper(), reference_number="other-local-reference")
                self.assertEqual(self._phase7c_apply(job, report)["outcome"], "DUPLICATE_VOUCHER")
                transaction.set_rollback(True)
            with transaction.atomic():
                TallyInvoiceSyncJob.objects.filter(pk=self.job.pk).update(tally_voucher_identifier=job.tally_voucher_identifier)
                self.assertEqual(self._phase7c_apply(job, report)["outcome"], "DUPLICATE_VOUCHER")
                transaction.set_rollback(True)
            voucher = TallyVoucher.objects.get(pk=job.reconciliation_details["voucher_id"])
            for path in ("TallyVoucher.save", "TallyInvoiceSyncJob.save", "TallyInvoiceSyncAction.objects.create"):
                with self.subTest(path=path), mock.patch(f"apps.tally.invoice_rehearsal.{path}", side_effect=RuntimeError("injected")):
                    with self.assertRaisesMessage(RuntimeError, "injected"):
                        self._phase7c_apply(job, report)
                    voucher.refresh_from_db()
                    job.refresh_from_db()
                    self.assertTrue(voucher.is_optional)
                    self.assertEqual(job.status, "OPTIONAL_PENDING")
                    self.assertFalse(job.actions.filter(action="SYNTHETIC_VOUCHER_OBSERVATION").exists())
            first, second = self.race(lambda: self._phase7c_apply(job, report), lambda: self._phase7c_apply(job, report))
            self.assertEqual(first, second)
            self.assertEqual(first["outcome"], "REGULAR_VERIFIED")
            self.assertEqual(job.actions.filter(action="SYNTHETIC_VOUCHER_OBSERVATION").count(), 1)
            conflict = deepcopy(report)
            conflict["capture"]["candidates"][0]["accounting"]["total"] = "0.00"
            self.assertEqual(self._phase7c_apply(job, conflict)["outcome"], "CONFLICTING_OBSERVATION")
            self._phase7c_apply(job, conflict)
            self.assertEqual(job.actions.filter(action="SYNTHETIC_OBSERVATION_CONFLICT").count(), 1)
            voucher.refresh_from_db()
            self.assertFalse(voucher.is_optional)

            refreshed = self._phase7c_report(job, installation)
            run = TallySyncRun.objects.create(company=self.brand, connection=self.first, status="RUNNING",
                workspace_revision=1, source_snapshot_at=timezone.now())

            def master_publication():
                with commercial_operation(self.brand.pk):
                    upsert_stock_masters(run, [{"external_id": self.stock_master.external_id, "guid": self.stock_master.guid,
                        "name": self.stock_master.name, "closing_balance": -99}])

            _, captured = self.race(master_publication, lambda: self._phase7c_apply(job, refreshed))
            self.assertEqual(captured["outcome"], "REGULAR_VERIFIED")
            self.assertTrue(captured["review_required"])
            pending = self._phase7c_report(job, installation)

            def stale_workspace():
                with self.assertRaisesMessage(ValidationError, "outside the current workspace"):
                    self._phase7c_apply(job, pending)

            self.race(lambda: advance_workspace_revision(tenant=self.brand, expected_revision=1), stale_workspace)
            self.assertEqual(job.actions.filter(action="SYNTHETIC_VOUCHER_OBSERVATION").count(), 2)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "disposable voucher history rehearsal")
    def test_phase9b_verified_history_correlates_optional_invoice_without_replacing_it(self):
        from .test_voucher_history import VoucherHistoryTests
        from .models import TallyVoucherVersion

        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            invoice, job, installation = self._phase7c_committed_optional()
            projection = TallyVoucher.objects.get(pk=job.reconciliation_details["voucher_id"])
            before = TallyVoucher.objects.values().get(pk=projection.pk)
            claim = deepcopy(job.reconciliation_details)
            self.company = self.first.external_id
            self.counter = self.imported_ledger("Synthetic party counterposting", "Sales Accounts")
            self.master = 100
            self.as_of = timezone.now() - timedelta(seconds=30)
            self.accounting_date = projection.voucher_date
            voucher = VoucherHistoryTests.make_voucher(self, projection.voucher_number, "SALES",
                observation_accounting(job.invoice_snapshot)["total"], [], ledger=job.ledger,
                voucher_guid=projection.external_id, master_id=claim["master_id"], state="OPTIONAL",
                voucher_type=projection.voucher_type, voucher_date=projection.voucher_date.isoformat(),
                reference_number=projection.reference_number)
            def stage():
                payload = VoucherHistoryTests.capture(self, [voucher], [], period_start=projection.voucher_date.isoformat(),
                                                      period_end=projection.voucher_date.isoformat())
                api = self.connector_api(self.token)
                started = api.post("/api/tally/sync/start/", payload, format="json", **headers(self.brand))
                self.assertEqual(started.status_code, 201, started.data)
                url = f"/api/tally/sync/{started.data['sync_id']}/"
                staged = api.post(url + "vouchers/", {"batch_index": 0, "company_guid": self.company,
                    "envelope_sha256": payload["financial_capture"]["envelope_sha256"], "vouchers": [voucher], "bills": []},
                    format="json", **headers(self.brand))
                self.assertEqual(staged.status_code, 200, staged.data)
                return started.data["sync_id"]

            def publish(sync_id):
                return self.connector_api(self.token).post(f"/api/tally/sync/{sync_id}/finalize/", {}, format="json", **headers(self.brand))

            finalized = publish(stage())
            self.assertEqual(finalized.status_code, 200, finalized.data)
            version = TallyVoucherVersion.objects.get(voucher=projection)
            self.assertEqual((version.disposition, version.evidence["protected_job_id"]), ("VERIFIED", job.pk))
            self.assertEqual(TallyVoucher.objects.values().get(pk=projection.pk), before)
            job.refresh_from_db()
            self.assertEqual((job.invoice_id, job.reconciliation_details), (invoice.pk, claim))

            sync_id = stage()
            observed_accounting = observation_accounting(job.invoice_snapshot)
            observed_accounting["rounding"] = "0.01"
            observation = self._phase7c_report(job, installation, candidate_changes={"accounting": observed_accounting})

            def publish_under_brand_lock():
                return finalize_sync(TallySyncRun.objects.get(sync_id=sync_id), actor=self.first.agent)

            finding, finalized = self.race(lambda: self._phase7c_apply(job, observation), publish_under_brand_lock)
            self.assertTrue(finding["review_required"])
            self.assertEqual(finalized.status, "COMPLETED")
            self.assertEqual(TallyVoucherVersion.objects.get(run__sync_id=sync_id).evidence["problem"], "protected_invoice_conflict")
            scope = self._phase8a_scope(job).data
            decision = self._phase8a_decision_body(scope["evidence"])
            sync_id = stage()
            finalized, recorded = self.race(publish_under_brand_lock, lambda: self._phase8a_decide(job, decision))
            self.assertEqual(finalized.status, "COMPLETED")
            self.assertEqual(recorded.status_code, 200, recorded.data)
            self.assertEqual(TallyVoucherVersion.objects.get(run__sync_id=sync_id).disposition, "HELD")
            self.assertEqual(self._phase8a_scope(job).data["decision"]["id"], recorded.data["id"])
            self.assertEqual(TallyVoucher.objects.filter(company=self.brand, external_id=projection.external_id).count(), 1)

    def _phase8a_establish_finding(self, *, inventory=False):
        if inventory:
            _, stock_weights = self._phase7c_packed_order([(350, 50, 100)])
            invoice, job = self._prepare_rehearsal_invoice(inventory=True, use_packed_order=True)
            installation = uuid4()
            claim = claim_optional_invoice(job_id=job.pk, connector=self.first.agent, installation_id=installation)
            recheck_optional_invoice(job_id=job.pk, connector=self.first.agent, scope=claim["scope"])
            job = report_optional_invoice(job_id=job.pk, connector=self.first.agent, report=self._optional_readback(claim))
        else:
            invoice, job, installation = self._phase7c_committed_optional()
            stock_weights = {}
        original = observation_accounting(invoice.approved_tally_snapshot)
        observed = deepcopy(original)
        if inventory:
            line = original["lines"][0]
            fields = {"STOCKITEMNAME": line["tally_stock_item_name"], "STOCKITEMGUID": line["verified_tally_stock_identity"],
                      "ACTUALQTY": "45 pcs", "BILLEDQTY": "45 pcs", "RATE": "350.00/pcs", "AMOUNT": "15750.00",
                      "GSTHSNNAME": line["hsn"], "GSTRATE": line["gst_rate"], "LEDGERNAME": original["sales_ledger"]}
            observed.update(lines=[[{"field": key, "value": value} for key, value in fields.items()]], subtotal="15750.00",
                            tax="787.50", total="16537.50")
            for row in observed["tax_allocations"]:
                row["amount"] = "393.75"
        else:
            observed["rounding"] = "0.01"
        return invoice, job, installation, original, observed, stock_weights

    def _phase8a_scope(self, job, *, client=None, scope=None):
        return (client or self.admin_api()).get(f"/api/tally/invoice-sync/{job.pk}/reconcile/", **(scope or headers(self.brand)))

    def _phase8a_decide(self, job, body, *, client=None, scope=None):
        return (client or self.admin_api()).post(f"/api/tally/invoice-sync/{job.pk}/reconcile/", body, format="json",
                                                **(scope or headers(self.brand)))

    def _phase8a_decision_body(self, evidence, *, choice="KEEP_INVESTIGATING", reason="Review the retained evidence"):
        return {**{key: evidence[key] for key in ("finding_audit_id", "approval_sha256", "observation_id", "observation_sha256")},
                "decision": choice, "reason": reason}

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase8a_capture_exact_quantity_and_review_preserves_stock(self):
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            history = canonical_hash(self.invoice.approved_tally_snapshot)
            invoice, job, installation, approved, observed, weights = self._phase8a_establish_finding(inventory=True)
            previous = self.dispatch_state()
            field_state = list(Item.objects.order_by("pk").values_list("pk", "price"))
            stock_pieces = sum(row["stock"] * weights.get(row["id"], 0) for row in previous["stock"])
            self.assertEqual(stock_pieces, 50)
            original_digest = invoice.approved_tally_snapshot["approval_sha256"]
            first = self._phase7c_report(job, installation, candidate_changes={"accounting": observed})
            with mock.patch("apps.tally.invoice_rehearsal.notify_user_safely") as notify:
                finding = self._phase7c_apply(job, first)
                self.assertEqual(self._phase7c_apply(job, first), finding)
                notify.assert_called_once()
                self.assertEqual(notify.call_args.args[0], self.admin.pk)
                self.assertEqual(notify.call_args.kwargs["commercial_notice"]["dataset_id"], self.a.pk)
            result = self._phase8a_scope(job)
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(result.data["observed_number"], "MOCK-REGULAR-89")
            evidence = result.data["evidence"]
            self.assertEqual(evidence["approval_sha256"], original_digest)
            self.assertEqual(evidence["observation_sha256"], canonical_hash(first))
            self.assertTrue(result.data["shipment_quantities_observed"])
            diffs = {row["field"]: row for row in result.data["differences"]}
            self.assertEqual((diffs["inventory.quantity_pieces"]["approved"], diffs["inventory.quantity_pieces"]["observed"]), (50, "45"))
            self.assertEqual((diffs["subtotal"]["approved"], diffs["subtotal"]["observed"]), ("17500.00", "15750.00"))
            self.assertNotIn("inventory.rate", diffs)
            job.refresh_from_db()
            before = self._switch_findings(job)
            self.assertIn("VOUCHER_OBSERVATION_REVIEW", before)
            request = self._phase8a_decision_body(evidence, choice="REQUEST_TALLY_CORRECTION", reason="Confirm why 45 of the 50 pieces were posted")
            response = self._phase8a_decide(job, request)
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["outcome"], "UNRESOLVED")
            replay = self._phase8a_decide(job, request)
            self.assertEqual(replay.data, response.data)
            self.assertEqual(job.actions.filter(action=REVIEW_ACTION).count(), 1)
            blocked = self._phase8a_decide(job, {**request, "decision": "ACCEPT_ACCOUNTING_DIFFERENCE"})
            self.assertEqual(blocked.status_code, 400, blocked.data)
            self.assertEqual(blocked.data["code"], "acceptance_policy_required")
            clean = self._phase7c_report(job, installation)
            self.assertTrue(self._phase7c_apply(job, clean)["review_required"])
            self.assertEqual(self._phase8a_scope(job).data["decision"]["id"], response.data["id"])
            changed = self._phase7c_report(job, installation, candidate_changes={"accounting": {**observed, "rounding": "0.01"}})
            self._phase7c_apply(job, changed)
            stale = self._phase8a_decide(job, {**request, "reason": "A new decision using old evidence"})
            self.assertEqual(stale.status_code, 409, stale.data)
            self.assertEqual(self._phase8a_decide(job, request).data, response.data)
            self.assertIsNone(self._phase8a_scope(job).data["decision"])
            job.refresh_from_db()
            self.assertEqual(self._switch_findings(job), before)
            self.assertEqual(job.attempt_count, 1)
            invoice.refresh_from_db()
            self.invoice.refresh_from_db()
            self.assertEqual(invoice.approved_tally_snapshot["approval_sha256"], original_digest)
            self.assertEqual(canonical_hash(self.invoice.approved_tally_snapshot), history)
            after = self.dispatch_state()
            for key in ("orders", "items", "stock", "invoices", "logs"):
                self.assertEqual(previous[key], after[key])
            self.assertEqual(list(Item.objects.order_by("pk").values_list("pk", "price")), field_state)
            self.assertEqual(list(self.order.items.values_list("packed_quantity", flat=True)), [50])
            self.assertEqual(TallyVoucher.objects.filter(company=self.brand, external_id=job.tally_voucher_identifier).count(), 1)
            self.assertEqual(job.actions.filter(action="SYNTHETIC_OPTIONAL_READBACK").count(), 1)
            hold = self.connector_api(self.token).get("/api/tally/connector/invoice-sync/",
                {"tally_company_identifier": self.first.external_id, "supports_invoice_reconciliation": "true"}, **headers(self.brand))
            self.assertIsNone(hold.data["job"])
            print("PHASE8A_REVIEW " + json.dumps({"evidence": evidence, "local_invoice_number": invoice.invoice_number,
                "approved_accounting": approved, "observed_accounting": observed, "structured_differences": result.data["differences"],
                "decision": response.data, "replay_decision_id": replay.data["id"], "stale_decision_http": stale.status_code,
                "unsupported_acceptance_code": str(blocked.data["code"]), "stock_pieces_before_and_after_review": stock_pieces,
                "shipped_pieces": self.order.items.first().packed_quantity, "historical_digest_before_and_after": history,
                "switching_blockers_before_and_after": before, "additional_connector_jobs": 0,
                "outbound_accounting_operations_during_review": 0}, default=str), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase8a_scopes_missing_policy_and_legacy_fences(self):
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            _, job, installation, _, observed, _ = self._phase8a_establish_finding()
            self._phase7c_apply(job, self._phase7c_report(job, installation, candidate_changes={"accounting": observed}))
            review = self._phase8a_scope(job)
            self.assertEqual(review.status_code, 200, review.data)
            self.assertFalse(review.data["shipment_quantities_observed"])
            evidence = review.data["evidence"]
            body = self._phase8a_decision_body(evidence)
            agent = self.admin_api(self.agent.user)
            self.assertEqual(self._phase8a_scope(job, client=agent).status_code, 403)
            self.assertEqual(self._phase8a_decide(job, body, client=agent).status_code, 403)
            foreign = Brand.objects.create(name="Other synthetic review tenant")
            user = fixtures.user(foreign, "foreign-reviewer")
            self.assertIn(self._phase8a_scope(job, client=self.admin_api(user), scope=headers(foreign)).status_code, (403, 404))
            self.assertNotEqual(self._phase8a_decide(job, body, client=self.admin_api(user), scope=headers(foreign)).status_code, 200)
            stale = {**headers(self.brand), "HTTP_X_STOCKFLOW_WORKSPACE": f"{self.brand.pk}:dataset:{self.a.pk}@0"}
            self.assertEqual(self._phase8a_scope(job, scope=stale).status_code, 409)
            self.assertEqual(self._phase8a_decide(job, body, scope=stale).status_code, 409)
            self.assertEqual(self._phase8a_decide(job, {**body, "reason": "  "}).status_code, 400)
            self.assertEqual(self._phase8a_decide(job, {**body, "approval_sha256": "0" * 64}).status_code, 409)
            self.assertEqual(self._phase8a_decide(job, {**body, "decision": "RESOLVE_VERIFIED_CORRECTION"}).status_code, 400)
            with transaction.atomic():
                TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(reconciliation_details={})
                self.assertEqual(self._phase8a_decide(job, {"request_readback": True}).status_code, 400)
                retry = self.admin_api().post(f"/api/tally/invoice-sync/{job.pk}/retry/", {"reconcile_only": True},
                                              format="json", **headers(self.brand))
                self.assertEqual(retry.status_code, 400, retry.data)
                denied = self.connector_api(self.token).post(f"/api/tally/connector/invoice-sync/{job.pk}/report/",
                    {"status": "VALIDATION_ONLY", "tally_company_identifier": self.first.external_id}, format="json", **headers(self.brand))
                self.assertEqual(denied.status_code, 403, denied.data)
                transaction.set_rollback(True)
            with transaction.atomic():
                TallyCompanyConnection.objects.filter(pk=self.first.pk).update(is_enabled=False, retired_at=timezone.now())
                self.assertEqual(self._phase8a_scope(job).status_code, 404)
                transaction.set_rollback(True)
            missing = self._phase7c_report(job, installation, empty=True)
            self._phase7c_apply(job, missing)
            now = self._phase8a_scope(job).data
            self.assertEqual(now["classification"], "VOUCHER_MISSING")
            self.assertEqual(now["available_decisions"], ["KEEP_INVESTIGATING"])
            keep = self._phase8a_decision_body(now["evidence"])
            cannot_correct = self._phase8a_decide(job, {**keep, "decision": "REQUEST_TALLY_CORRECTION"})
            self.assertEqual(cannot_correct.status_code, 400, cannot_correct.data)
            self.assertEqual(self._phase8a_decide(job, keep).status_code, 200)
            job.refresh_from_db()
            self.assertIn("VOUCHER_OBSERVATION_REVIEW", self._switch_findings(job))
            api = self.admin_api().get("/api/tally/invoice-sync/", **headers(self.brand))
            safe_job = next(row for row in api.data["results"] if row["id"] == job.pk)
            self.assertNotIn("credential_fingerprint", safe_job["reconciliation_details"])
            self.assertNotIn("synthetic_claim", safe_job["reconciliation_details"])
            self.assertTrue(all("observation" not in row["details"] for row in safe_job["actions"]))

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase8a_decision_and_observation_rollback_and_review_races(self):
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            _, job, installation, _, observed, _ = self._phase8a_establish_finding()
            report = self._phase7c_report(job, installation, candidate_changes={"accounting": observed})
            with mock.patch("apps.tally.invoice_rehearsal.transaction.on_commit", side_effect=RuntimeError("alert registration")), \
                    mock.patch("apps.tally.invoice_rehearsal.notify_user_safely") as send:
                with self.assertRaisesMessage(RuntimeError, "alert registration"):
                    self._phase7c_apply(job, report)
                send.assert_not_called()
            self.assertFalse(job.actions.filter(action="SYNTHETIC_VOUCHER_OBSERVATION").exists())
            job.refresh_from_db()
            self.assertEqual(job.status, "OPTIONAL_PENDING")
            self._phase7c_apply(job, report)
            details = self._phase8a_scope(job).data
            body = self._phase8a_decision_body(details["evidence"])
            for target in ("TallyInvoiceSyncAction.save", "TallyInvoiceSyncJob.save"):
                with self.subTest(target=target), mock.patch(f"apps.tally.models.{target}", side_effect=RuntimeError("review write")):
                    failure = self._phase8a_decide(job, body)
                    self.assertEqual(failure.status_code, 500, failure.data)
                job.refresh_from_db()
                self.assertNotIn("review_decision_id", job.reconciliation_details)
                self.assertFalse(job.actions.filter(action=REVIEW_ACTION).exists())
            second_reviewer = fixtures.user(self.brand, "second-invoice-reviewer")
            accepted, rejected = self.race(lambda: self._phase8a_decide(job, body),
                lambda: self._phase8a_decide(job, {**body, "decision": "REQUEST_TALLY_CORRECTION"}, client=self.admin_api(second_reviewer)))
            self.assertEqual((accepted.status_code, rejected.status_code), (200, 409))
            self.assertEqual(job.actions.filter(action=REVIEW_ACTION).count(), 1)
            fresh_report = self._phase7c_report(job, installation, candidate_changes={"accounting": {**observed, "rounding": "0.02"}})
            _, stale = self.race(lambda: self._phase7c_apply(job, fresh_report),
                lambda: self._phase8a_decide(job, {**body, "reason": "new decision on old evidence"}))
            self.assertEqual(stale.status_code, 409, stale.data)
            new_evidence = self._phase8a_scope(job).data["evidence"]
            fresh_body = self._phase8a_decision_body(new_evidence)

            def revoke_reviewer():
                with commercial_operation(self.brand.pk):
                    get_user_model().objects.filter(pk=second_reviewer.pk).update(is_active=False)

            _, unauthorized = self.race(revoke_reviewer,
                lambda: self._phase8a_decide(job, fresh_body, client=self.admin_api(second_reviewer)))
            self.assertEqual(unauthorized.status_code, 403, unauthorized.data)
            first_result, duplicate = self.race(lambda: self._phase8a_decide(job, fresh_body),
                                               lambda: self._phase8a_decide(job, fresh_body))
            self.assertEqual((first_result.status_code, duplicate.status_code), (200, 200))
            self.assertEqual(first_result.data, duplicate.data)
            self.assertEqual(job.actions.filter(action=REVIEW_ACTION).count(), 2)
            run = TallySyncRun.objects.create(company=self.brand, connection=self.first, status="RUNNING",
                workspace_revision=1, source_snapshot_at=timezone.now(), expected_voucher_batches=1)

            def generic_upload():
                with commercial_operation(self.brand.pk), self.assertRaises(SyncConflict):
                    upload_vouchers(run, 0, [{"external_id": job.tally_voucher_identifier, "is_optional": False}])

            _, replay = self.race(generic_upload, lambda: self._phase8a_decide(job, fresh_body))
            self.assertEqual(replay.data, first_result.data)
            old_scope = headers(self.brand)
            _, stale_workspace = self.race(lambda: advance_workspace_revision(tenant=self.brand, expected_revision=1),
                lambda: self._phase8a_decide(job, fresh_body, scope=old_scope))
            self.assertEqual(stale_workspace.status_code, 409, stale_workspace.data)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase8a_unrelated_tenant_can_review_without_crossing_brand_lock(self):
        other = type(self)()
        make_user = fixtures.user
        make_invoice = DispatchInvoice.objects.create
        with (mock.patch.object(fixtures, "user", side_effect=lambda tenant, name, **kwargs: make_user(tenant, name + "-other", **kwargs)),
              mock.patch.object(DispatchInvoice.objects, "create", side_effect=lambda **kwargs:
                                make_invoice(**{**kwargs, "invoice_number": "SYNTHETIC-8A-OTHER"}))):
            other.setUp()
        with other.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=other.freshness):
            _, job, installation, _, observed, _ = other._phase8a_establish_finding()
            other._phase7c_apply(job, other._phase7c_report(job, installation, candidate_changes={"accounting": observed}))
        body = other._phase8a_decision_body(other._phase8a_scope(job).data["evidence"])

        def independent_review():
            close_old_connections()
            try:
                return other._phase8a_decide(job, body).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as worker, commercial_operation(self.brand.pk):
            self.assertEqual(worker.submit(independent_review).result(timeout=20), 200)
        self.assertEqual(job.actions.filter(action=REVIEW_ACTION).count(), 1)
        self.assertNotEqual(self._phase8a_decide(job, body).status_code, 200)

    def _phase8b_reviewed_finding(self, *, inventory=False, optional=False):
        invoice, job, installation, approved, discrepant, stocks = self._phase8a_establish_finding(inventory=inventory)
        report = self._phase7c_report(job, installation, candidate_changes={"accounting": discrepant, "optional": optional})
        self.assertEqual(self._phase7c_apply(job, report)["outcome"], "ACCOUNTING_DISCREPANCY")
        finding = self._phase8a_scope(job).data["evidence"]
        review = self._phase8a_decide(job, self._phase8a_decision_body(finding, choice="REQUEST_TALLY_CORRECTION"))
        self.assertEqual(review.status_code, 200, review.data)
        return invoice, job, installation, approved, discrepant, stocks, finding, review.data

    def _phase8b_grant(self, job, approver):
        return authorize_invoice_settlement(brand_id=self.brand.pk, job_id=job.pk, approver_id=approver.pk, reviewer_id=self.admin.pk)

    def _phase8b_settlement(self, finding, authorization=None):
        return {**self._phase8a_decision_body(finding, choice="RESOLVE_VERIFIED_CORRECTION", reason="Verified the accountant's correction"),
                **({"authorization": authorization} if authorization else {})}

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase8c_reconciliation_journal_and_new_cycle(self):
        verify_incidents = os.environ.get("STOCKFLOW_PHASE11B_REHEARSAL") == "1"
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness,
                                                     TALLY_SYNTHETIC_INCIDENTS_ENABLED=verify_incidents):
            invoice, job, installation, approved, discrepant, weights = self._phase8a_establish_finding(inventory=True)
            verify_health = os.environ.get("STOCKFLOW_PHASE11A_REHEARSAL") == "1"
            if verify_incidents:
                from .incident_models import DiagnosticIncident, DiagnosticWork
                from .incidents import consume_work

                def evaluate_invoice():
                    work = DiagnosticWork.objects.get(brand=self.brand, lane="invoice", entity_key=str(invoice.pk))
                    self.assertTrue(consume_work(work.pk))

            def diagnostics(finding_id=None):
                path = "/api/tally/diagnostics/" + (f"{finding_id}/" if finding_id else "")
                return self.admin_api().get(path, {"feature": "invoice", "entity_type": "invoice",
                                                   "entity_id": invoice.pk}, **headers(self.brand))
            before = self.dispatch_state()
            history = canonical_hash(self.invoice.approved_tally_snapshot)
            original = deepcopy(job.reconciliation_details)
            unknown_job = self.job
            TallyInvoiceSyncJob.objects.filter(pk=unknown_job.pk).update(status="NEEDS_REVIEW", error_code="OUTCOME_UNKNOWN")
            Customer.objects.filter(pk=self.customer.pk).update(import_status="REVIEW")
            customer_blocker = {"code": "CUSTOMER_SYNC_REVIEW_REQUIRED", "record": ["customers.Customer", self.customer.pk]}
            customer_before = Customer.objects.values().get(pk=self.customer.pk)
            approver = fixtures.user(self.brand, "phase8c-settlement-approver")
            adverse = self._phase7c_report(job, installation, candidate_changes={"accounting": discrepant})
            self.assertEqual(self._phase7c_apply(job, adverse)["outcome"], "ACCOUNTING_DISCREPANCY")
            finding = self._phase8a_scope(job).data["evidence"]
            before_review = self._phase7c_report(job, installation)
            self.assertTrue(self._phase7c_apply(job, before_review)["review_required"])
            body = self._phase8a_decision_body(finding, choice="REQUEST_TALLY_CORRECTION")
            requested = self._phase8a_decide(job, body)
            self.assertEqual(requested.status_code, 200, requested.data)
            with self.assertRaises(SyncConflict):
                self._phase8b_grant(job, approver)
            rejected_acceptance = self._phase8a_decide(job, {**body, "decision": "ACCEPT_ACCOUNTING_DIFFERENCE"})
            self.assertEqual(rejected_acceptance.data["code"], "acceptance_policy_required")
            self.assertEqual(rejected_acceptance.status_code, 400)
            job.refresh_from_db()
            before_settlement = self._switch_findings(job)
            self.assertIn("VOUCHER_OBSERVATION_REVIEW", before_settlement)
            unrelated = self._switch_findings(unknown_job)
            self.assertIn("UNKNOWN_VOUCHER_OUTCOME", unrelated)
            corrected = self._phase7c_report(job, installation)
            self.assertTrue(self._phase7c_apply(job, corrected)["review_required"])
            grant = self._phase8b_grant(job, approver)
            pending = self._phase7c_report(job, installation, complete=False)
            stale_body = self._phase8b_settlement(finding, grant)
            in_progress = self._phase8a_decide(job, stale_body)
            self.assertEqual(in_progress.status_code, 409, in_progress.data)
            with transaction.atomic():
                pending_job = TallyInvoiceSyncJob.objects.get(pk=job.pk)
                expired = {**pending["scope"], "expires_at": (timezone.now() - timedelta(seconds=1)).isoformat()}
                TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(reconciliation_details={
                    **pending_job.reconciliation_details, "observation_window": expired,
                })
                expired_window = self._phase8a_decide(job, stale_body)
                self.assertEqual(expired_window.status_code, 409, expired_window.data)
                transaction.set_rollback(True)
            self.assertEqual(self._phase7c_apply(job, pending)["outcome"], "INCOMPLETE_CAPTURE")
            incomplete = self._phase8a_decide(job, stale_body)
            self.assertEqual(incomplete.status_code, 409, incomplete.data)
            corrected = self._phase7c_report(job, installation, candidate_changes={"accounting": {
                **approved, "tax_allocations": list(reversed(approved["tax_allocations"])),
            }})
            self.assertTrue(self._phase7c_apply(job, corrected)["review_required"])
            self.assertEqual(self._switch_findings(job), before_settlement)
            grant = self._phase8b_grant(job, approver)
            settlement_body = self._phase8b_settlement(finding, grant)
            grant_payload = signing.loads(grant, salt=SALT)
            with self.assertRaisesMessage(ValidationError, "separate authorized approver"):
                self._phase8b_grant(job, self.admin)
            for invalid in (f"x{grant}", signing.dumps({**grant_payload, "purpose": "OTHER"}, salt=SALT),
                            signing.dumps({**grant_payload, "approver_id": self.agent.user_id}, salt=SALT)):
                self.assertEqual(self._phase8a_decide(job, self._phase8b_settlement(finding, invalid)).status_code, 403)
            operational_before = switching_readiness(actor_id=self.admin.pk, brand_id=self.brand.pk)["operational"]
            self.assertTrue(any(all(entry.get(key) == value for key, value in customer_blocker.items())
                                for entry in operational_before))
            if verify_incidents:
                evaluate_invoice()
                gap = DiagnosticIncident.objects.get(reason="ACCOUNTING_DISCREPANCY", entity_key=str(invoice.pk), state="OPEN")
                ready_incident = DiagnosticIncident.objects.get(reason="correction_evidence_reported", entity_key=str(invoice.pk))
                source = ready_incident.revisions.get(number=ready_incident.revision).finding["source_assessment"]
                self.assertEqual(source["reason"], "settlement_authorization_required")
            if verify_health:
                from .test_admin_health import read_during_change

                findings = diagnostics()
                self.assertEqual(findings.status_code, 200, findings.data)
                rows = {row["reason"]: row for row in findings.data["results"]}
                diagnostic = rows["ACCOUNTING_DISCREPANCY"]
                self.assertEqual((diagnostic["entity_id"], diagnostic["severity"], diagnostic["destination"],
                                  diagnostic["operational_effect"]), (invoice.pk, "blocking", "invoice", "invoice_reconciliation"))
                self.assertEqual(diagnostic["evidence"]["reference"]["observation_audit_id"], finding["finding_audit_id"])
                corrected_diagnostic = diagnostics(rows["correction_evidence_reported"]["id"])
                self.assertEqual(corrected_diagnostic.status_code, 200, corrected_diagnostic.data)
                correction_view = corrected_diagnostic.data["finding"]
                self.assertEqual((correction_view["entity_id"], correction_view["severity"], correction_view["destination"],
                                  correction_view["operational_effect"]), (invoice.pk, "warning", "invoice", "invoice_reconciliation"))
                self.assertEqual(correction_view["source_assessment"]["reason"], "settlement_authorization_required")
                self.assertEqual(correction_view["source_assessment"]["verification"], "VERIFIED")
                self.assertEqual(correction_view["evidence_fingerprint"],
                                 rows["correction_evidence_reported"]["evidence_fingerprint"])
                scoped_before, settled, diagnostic_overlap = read_during_change(
                    self, diagnostics, lambda: self._phase8a_decide(job, settlement_body), brand_id=self.brand.pk)
                self.assertIn(diagnostic["id"], {row["id"] for row in scoped_before.data["results"]})
                self.assertEqual(diagnostics(diagnostic["id"]).status_code, 404)
            else:
                settled = self._phase8a_decide(job, settlement_body)
            self.assertEqual(settled.status_code, 200, settled.data)
            if verify_incidents:
                evaluate_invoice()
                gap.refresh_from_db()
                self.assertEqual(gap.state, "RESOLVED")
                resolved_proof = gap.revisions.get(number=gap.revision).finding["transition_evidence"]
                self.assertEqual(resolved_proof["settlement_audit_id"], settled.data["id"])
            self.assertEqual(job.actions.get(pk=settled.data["id"]).details["review_decision_id"], requested.data["id"])
            exact_replay = self._phase8a_decide(job, settlement_body)
            self.assertEqual(exact_replay.data, settled.data)
            self.assertEqual(job.actions.filter(action=SETTLEMENT_ACTION).count(), 1)
            after_settlement = self._switch_findings(job)
            self.assertEqual(after_settlement, [])
            self.assertEqual(self._switch_findings(unknown_job), unrelated)
            operational_after = switching_readiness(actor_id=self.admin.pk, brand_id=self.brand.pk)["operational"]
            self.assertTrue(any(all(entry.get(key) == value for key, value in customer_blocker.items())
                                for entry in operational_after))
            self.assertEqual(Customer.objects.values().get(pk=self.customer.pk), customer_before)

            reopened = self._phase7c_report(job, installation, candidate_changes={"accounting": discrepant})
            self.assertEqual(self._phase7c_apply(job, reopened)["outcome"], "ACCOUNTING_DISCREPANCY")
            current = self._phase8a_scope(job).data["evidence"]
            job.refresh_from_db()
            reopened_blockers = self._switch_findings(job)
            self.assertIn("VOUCHER_OBSERVATION_REVIEW", reopened_blockers)
            self.assertNotIn("OPTIONAL_VOUCHER_REVIEW", reopened_blockers)
            self.assertEqual(self._phase8a_decide(job, settlement_body).data, settled.data)
            self.assertEqual(self._switch_findings(job), reopened_blockers)
            if verify_incidents:
                evaluate_invoice()
                next_gap = DiagnosticIncident.objects.get(reason="ACCOUNTING_DISCREPANCY", entity_key=str(invoice.pk), state="OPEN")
                self.assertNotEqual((gap.pk, gap.identity), (next_gap.pk, next_gap.identity))
                print("PHASE11B_RECONCILIATION " + json.dumps({
                    "original_incident": str(gap.pk), "separate_correction_source": source,
                    "verified_settlement": resolved_proof, "reopened_incident": str(next_gap.pk),
                    "original_approval_hash": history, "real_push": 0, "outbound_accounting_operations": 0,
                }, default=str), flush=True)
            if verify_health:
                later = {row["reason"]: row for row in diagnostics().data["results"]}
                self.assertNotEqual(later["ACCOUNTING_DISCREPANCY"]["id"], diagnostic["id"])
                self.assertIn("reconciliation_reopened", later)
                print("PHASE11A_RECONCILIATION " + json.dumps({"discrepancy": diagnostic, "correction": correction_view,
                    "settlement_overlap": {**diagnostic_overlap, "snapshot_kept_finding": True, "fresh_detail": 404},
                    "reopened": later["ACCOUNTING_DISCREPANCY"], "reopened_status": later["reconciliation_reopened"],
                    "ordinary_snapshot_hash": history, "additional_accounting_jobs": 0,
                    "outbound_accounting_operations": 0}, default=str), flush=True)
            with transaction.atomic():
                previous_result = job.actions.get(pk=finding["finding_audit_id"]).details["result"]
                TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(reconciliation_details={**job.reconciliation_details,
                    "review_observation": previous_result, "review_observation_audit_id": finding["finding_audit_id"]})
                self.assertEqual(self._phase8a_scope(job).status_code, 409)
                transaction.set_rollback(True)
            next_review = self._phase8a_decide(job, self._phase8a_decision_body(current))
            self.assertEqual(next_review.status_code, 200, next_review.data)
            next_correction = self._phase7c_report(job, installation)
            self._phase7c_apply(job, next_correction)
            new_grant = self._phase8b_grant(job, approver)
            decoded = signing.loads(new_grant, salt=SALT)
            substituted = signing.dumps({**decoded, "operation_id": signing.loads(grant, salt=SALT)["operation_id"]}, salt=SALT)
            conflict = self._phase8a_decide(job, self._phase8b_settlement(current, substituted))
            self.assertEqual(conflict.status_code, 409, conflict.data)
            next_settled = self._phase8a_decide(job, self._phase8b_settlement(current, new_grant))
            self.assertEqual(next_settled.status_code, 200, next_settled.data)
            self.assertEqual(job.actions.get(pk=next_settled.data["id"]).details["review_decision_id"], next_review.data["id"])
            self.assertEqual(job.actions.filter(action=SETTLEMENT_ACTION).count(), 2)
            self.assertEqual(self._phase8a_decide(job, settlement_body).data, settled.data)
            after = self.dispatch_state()
            for key in ("orders", "items", "stock", "invoices", "logs"):
                self.assertEqual(before[key], after[key])
            job.refresh_from_db()
            self.invoice.refresh_from_db()
            self.assertEqual(canonical_hash(self.invoice.approved_tally_snapshot), history)
            self.assertEqual(job.attempt_count, 1)
            for key in ("synthetic_claim", "creation_receipt", "report_sha256"):
                self.assertEqual(job.reconciliation_details[key], original[key])
            poll = self.connector_api(self.token).get("/api/tally/connector/invoice-sync/",
                {"tally_company_identifier": self.first.external_id, "supports_invoice_reconciliation": "true"}, **headers(self.brand))
            self.assertIsNone(poll.data["job"])
            if os.environ.get("STOCKFLOW_PHASE10C_BENCHMARK") == "inspect":
                from .test_scheduler_performance import sizes

                print("PHASE10C_RECONCILIATION_STORAGE " + json.dumps({
                    "action_details": sizes(job.actions.all(), ("details",)),
                    "job_evidence": sizes(TallyInvoiceSyncJob.objects.filter(pk=job.pk), ("reconciliation_details",)),
                }), flush=True)
            print("PHASE8C_LIFECYCLE " + json.dumps({
                "invoice_id": invoice.pk, "invoice_number": invoice.invoice_number, "shipment_id": job.order_id,
                "customer_id": job.customer_id, "approval_sha256": finding["approval_sha256"],
                "approved_accounting": approved, "discrepancy": adverse, "correction_request": requested.data,
                "fresh_correction": corrected, "settlement": settled.data, "exact_settlement_replay": exact_replay.data,
                "reopened_observation": reopened, "reopened_finding": current, "new_investigation": next_review.data,
                "new_correction": next_correction, "new_settlement": next_settled.data,
                "in_progress_rejected_http": in_progress.status_code, "incomplete_rejected_http": incomplete.status_code,
                "expired_unreported_window_rejected_http": expired_window.status_code,
                "unsupported_acceptance_http": rejected_acceptance.status_code, "operation_reuse_http": conflict.status_code,
                "blockers": {"before": before_settlement, "settled": after_settlement, "reopened": reopened_blockers,
                             "unrelated_retained": unrelated, "customer_retained": customer_blocker},
                "stock_pieces_before_and_after": [sum(row["stock"] * weights.get(row["id"], 0) for row in state["stock"])
                                                 for state in (before, after)],
                "historical_invoice_sha256": history, "original_claim": original["synthetic_claim"],
                "original_receipt": original["creation_receipt"], "original_report_sha256": original["report_sha256"],
                "additional_outbound_jobs": 0,
            }, default=str), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase8b_complete_correction_and_explicit_settlement(self):
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            invoice, job, installation, approved, discrepant, stocks, finding, review = self._phase8b_reviewed_finding(inventory=True)
            approver = fixtures.user(self.brand, "phase8b-settlement-approver")
            TallyInvoiceSyncJob.objects.filter(pk=self.job.pk).update(status="NEEDS_REVIEW", error_code="OUTCOME_UNKNOWN")
            unrelated = self._switch_findings(self.job)
            self.assertIn("UNKNOWN_VOUCHER_OUTCOME", unrelated)
            before = self._switch_findings(job)
            self.assertIn("VOUCHER_OBSERVATION_REVIEW", before)
            history = canonical_hash(self.invoice.approved_tally_snapshot)
            original = deepcopy(invoice.approved_tally_snapshot)
            before_stock = self.dispatch_state()
            with self.assertRaises(SyncConflict):
                self._phase8b_grant(job, approver)
            first_clean = self._phase7c_report(job, installation)
            with mock.patch("apps.tally.invoice_rehearsal.notify_user_safely") as notify:
                clean = self._phase7c_apply(job, first_clean)
                self.assertEqual(self._phase7c_apply(job, first_clean), clean)
                self.assertCountEqual([call.args[:2] for call in notify.call_args_list],
                    [(self.admin.pk, "Invoice correction evidence ready"), (approver.pk, "Invoice correction evidence ready")])
            self.assertTrue(clean["review_required"])
            self.assertEqual(self._switch_findings(job), before)
            unauthorized = self._phase8a_decide(job, self._phase8b_settlement(finding))
            self.assertEqual(unauthorized.status_code, 400, unauthorized.data)
            check = self._phase8a_scope(job).data
            self.assertEqual(check["correction"]["total"], "18375.00")
            old_grant = self._phase8b_grant(job, approver)
            next_finding_report = self._phase7c_report(job, installation, candidate_changes={"accounting": discrepant})
            _, stale = self.race(lambda: self._phase7c_apply(job, next_finding_report),
                                  lambda: self._phase8a_decide(job, self._phase8b_settlement(finding, old_grant)))
            self.assertEqual(stale.status_code, 409, stale.data)
            current = self._phase8a_scope(job).data["evidence"]
            second_review = self._phase8a_decide(job, self._phase8a_decision_body(current, choice="KEEP_INVESTIGATING"))
            self.assertEqual(second_review.status_code, 200, second_review.data)
            clean_report = self._phase7c_report(job, installation)
            self.assertEqual(self._phase7c_apply(job, clean_report)["outcome"], "REGULAR_VERIFIED")
            grant = self._phase8b_grant(job, approver)
            body = self._phase8b_settlement(current, grant)
            foreign_actor = self._phase8a_decide(job, body, client=self.admin_api(approver))
            self.assertEqual(foreign_actor.status_code, 403, foreign_actor.data)
            alternate = fixtures.user(self.brand, "phase8b-alternate-reviewer")
            alternate_grant = authorize_invoice_settlement(brand_id=self.brand.pk, job_id=job.pk,
                approver_id=approver.pk, reviewer_id=alternate.pk)
            settled, rival = self.race(lambda: self._phase8a_decide(job, body),
                lambda: self._phase8a_decide(job, self._phase8b_settlement(current, alternate_grant), client=self.admin_api(alternate)))
            self.assertEqual(settled.status_code, 200, settled.data)
            self.assertEqual(rival.status_code, 409, rival.data)
            self.assertEqual(self._phase8a_decide(job, body).data, settled.data)
            job.refresh_from_db()
            self.assertEqual((job.status, job.voucher_state, job.attempt_count), ("SYNCED", "REGULAR_VERIFIED", 1))
            self.assertEqual(self._switch_findings(job), [])
            self.assertEqual(self._switch_findings(self.job), unrelated)
            self.assertEqual(job.actions.filter(action=SETTLEMENT_ACTION).count(), 1)
            self.assertTrue(job.actions.filter(action=REVIEW_ACTION, pk=review["id"]).exists())
            after = self.dispatch_state()
            for key in ("orders", "items", "stock", "invoices", "logs"):
                self.assertEqual(before_stock[key], after[key])
            invoice.refresh_from_db()
            self.invoice.refresh_from_db()
            self.assertEqual(invoice.approved_tally_snapshot, original)
            self.assertEqual(canonical_hash(self.invoice.approved_tally_snapshot), history)
            reopened = self._phase7c_report(job, installation, candidate_changes={"accounting": discrepant})
            self.assertEqual(self._phase7c_apply(job, reopened)["outcome"], "ACCOUNTING_DISCREPANCY")
            self.assertEqual(self._phase8a_decide(job, body).data, settled.data)
            job.refresh_from_db()
            self.assertIn("VOUCHER_OBSERVATION_REVIEW", self._switch_findings(job))
            self.assertEqual(job.actions.filter(action=SETTLEMENT_ACTION).count(), 1)
            poll = self.connector_api(self.token).get("/api/tally/connector/invoice-sync/",
                {"tally_company_identifier": self.first.external_id, "supports_invoice_reconciliation": "true"}, **headers(self.brand))
            self.assertIsNone(poll.data["job"])
            print("PHASE8B_CORRECTION " + json.dumps({"original_finding": finding, "settled_finding": current,
                "original_review": review, "settlement_review": second_review.data, "approved_accounting": approved,
                "discrepant_accounting": discrepant, "corrected_observation": clean_report,
                "settlement": settled.data, "exact_replay": True, "stale_http": stale.status_code,
                "unauthorized_http": unauthorized.status_code, "wrong_reviewer_http": foreign_actor.status_code,
                "switching_before": before, "switching_after": [], "switching_reopened": self._switch_findings(job),
                "retained_unrelated_blockers": unrelated, "stock_pieces_before_and_after": sum(
                    row["stock"] * stocks.get(row["id"], 0) for row in after["stock"]),
                "historical_invoice_sha256": history, "original_receipt": job.reconciliation_details["creation_receipt"],
                "original_attempt_count_unchanged": job.attempt_count, "additional_outbound_jobs": 0}, default=str), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase8b_replacement_authority_and_unknown_outcomes(self):
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            _, job, original_install, _, discrepant, _, _, _ = self._phase8b_reviewed_finding()
            job.refresh_from_db()
            original = deepcopy(job.reconciliation_details)
            old_connector = self.first.agent
            current = TallyAgent.objects.get(pk=old_connector.pk)
            current.issue_token()
            current.save()
            replacement_install = uuid4()
            proof = self.observe(self.first, self.admin, current, UUID(self.first.external_id))
            args = {"job_id": job.pk, "actor_id": self.admin.pk, "connector": current, "installation_id": replacement_install}
            with self.assertRaises(ValidationError):
                issue_optional_observation(job_id=job.pk, connector=current, installation_id=original_install)
            foreign = Brand.objects.create(name="Foreign recovery authority")
            foreign_admin = fixtures.user(foreign, "phase8b-foreign-recovery")
            with self.assertRaises(PermissionDenied):
                authorize_invoice_recovery(**{**args, "actor_id": foreign_admin.pk}, challenge_id=proof)
            grant = authorize_invoice_recovery(**args, challenge_id=proof)
            decoded = signing.loads(grant, salt=SALT)
            wrong_purpose = signing.dumps({**decoded, "purpose": "OTHER"}, salt=SALT)
            with self.assertRaises(PermissionDenied):
                issue_recovery_observation(**args, authorization=wrong_purpose)
            with mock.patch("django.core.signing.time.time", return_value=timezone.now().timestamp() - 700):
                expired = signing.dumps(decoded, salt=SALT)
            with self.assertRaises(PermissionDenied):
                issue_recovery_observation(**args, authorization=expired)
            with self.assertRaises(ValidationError):
                issue_recovery_observation(**{**args, "installation_id": uuid4()}, authorization=grant)
            with mock.patch("apps.tally.models.TallyInvoiceSyncAction.save", side_effect=RuntimeError("recovery consumption")):
                with self.assertRaisesMessage(RuntimeError, "recovery consumption"):
                    issue_recovery_observation(**args, authorization=grant)
            def competing_recovery():
                with self.assertRaisesMessage(ValidationError, "already consumed"):
                    issue_recovery_observation(**args, authorization=grant)

            ticket, _ = self.race(lambda: issue_recovery_observation(**args, authorization=grant), competing_recovery)
            with self.assertRaisesMessage(ValidationError, "already consumed"):
                issue_recovery_observation(**args, authorization=grant)
            scope = ticket["scope"]
            row = {"voucher_guid": scope["voucher_guid"], "master_id": scope["master_id"], "voucher_number": "RECOVERED-53",
                   "optional": False, "cancelled": False, "deleted": False, "accounting": observation_accounting(job.invoice_snapshot)}
            capture = {"scope": scope, "observed_at": timezone.now().isoformat(), "capture": {
                "company_guid": scope["company_guid"], "company_name": self.first.name, "complete": True,
                "ambiguous": False, "candidates": [row],
            }}
            conflicting = {**capture, "capture": {**capture["capture"], "candidates": [row, {
                **row, "voucher_guid": str(uuid4()), "master_id": row["master_id"] + 1, "accounting": None,
            }]}}
            with self.assertRaises(ValidationError):
                report_optional_observation(job_id=job.pk, connector=old_connector, report=capture)
            with self.assertRaises(ValidationError):
                report_optional_observation(job_id=job.pk, connector=current,
                    report={**capture, "capture": {**capture["capture"], "company_guid": str(uuid4())}})
            with mock.patch("apps.tally.invoice_rehearsal.transaction.on_commit", side_effect=RuntimeError("capture registration")):
                with self.assertRaisesMessage(RuntimeError, "capture registration"):
                    report_optional_observation(job_id=job.pk, connector=current, report=capture)
            with transaction.atomic():
                refused = report_optional_observation(job_id=job.pk, connector=current, report=conflicting)
                self.assertEqual(refused["outcome"], "DUPLICATE_VOUCHER")
                transaction.set_rollback(True)
            corrected = report_optional_observation(job_id=job.pk, connector=current, report=capture)
            self.assertEqual(corrected, report_optional_observation(job_id=job.pk, connector=current, report=capture))
            self.assertEqual(corrected["outcome"], "REGULAR_VERIFIED")
            job.refresh_from_db()
            for key in ("synthetic_claim", "creation_receipt", "creation_readback", "credential_fingerprint", "report_sha256"):
                self.assertEqual(job.reconciliation_details[key], original[key])
            self.assertTrue(self._phase8a_scope(job).data["correction"])
            self.assertEqual(job.actions.filter(action=RECOVERY_WINDOW).count(), 1)
            with transaction.atomic():
                TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(reconciliation_details={
                    key: value for key, value in job.reconciliation_details.items() if key != "creation_receipt"})
                with self.assertRaisesMessage(ValidationError, "positively correlated receipt"):
                    authorize_invoice_recovery(**args, challenge_id=proof)
                transaction.set_rollback(True)
            _, unknown = self._prepare_rehearsal_invoice()
            unknown_claim = claim_optional_invoice(job_id=unknown.pk, connector=current, installation_id=replacement_install)
            recheck_optional_invoice(job_id=unknown.pk, connector=current, scope=unknown_claim["scope"])
            unknown = report_optional_invoice(job_id=unknown.pk, connector=current,
                report={"scope": unknown_claim["scope"], "status": "NEEDS_REVIEW", "receipt": None, "readback": None})
            self.assertEqual(unknown.error_code, "OUTCOME_UNKNOWN")
            for candidate_count in (0, 1, 2):
                with self.subTest(candidate_count=candidate_count), transaction.atomic():
                    for _ in range(candidate_count):
                        TallyVoucher.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
                            reference_number=unknown.invoice_snapshot["external_reference"], voucher_number="MATCHING-DISPLAY")
                    with self.assertRaisesMessage(ValidationError, "unknown outcome"):
                        authorize_invoice_recovery(**{**args, "job_id": unknown.pk}, challenge_id=proof)
                    transaction.set_rollback(True)
            with self.assertRaises(ValidationError):
                claim_optional_invoice(job_id=unknown.pk, connector=current, installation_id=replacement_install)
            print("PHASE8B_RECOVERY " + json.dumps({"operation_id": decoded["operation_id"], "replacement_scope": scope,
                "original_claim": original["synthetic_claim"], "original_receipt": original["creation_receipt"],
                "original_report_sha256": original["report_sha256"], "recovered_observation": capture,
                "result": corrected, "conflicting_candidate": conflicting, "conflicting_candidate_outcome": refused["outcome"],
                "consumed_once": True, "unknown_job_id": unknown.pk, "unknown_outcome": unknown.error_code,
                "no_replacement_claim": True}, default=str), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase8b_optional_settlement_and_atomic_races(self):
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            _, job, installation, _, _discrepant, _, finding, _ = self._phase8b_reviewed_finding(optional=True)
            other = fixtures.user(self.brand, "phase8b-race-approver")
            report = self._phase7c_report(job, installation, candidate_changes={"optional": True})
            self.assertEqual(self._phase7c_apply(job, report)["outcome"], "OPTIONAL_VERIFIED")
            grant = self._phase8b_grant(job, other)
            body = self._phase8b_settlement(finding, grant)
            with mock.patch("django.core.signing.time.time", return_value=timezone.now().timestamp() - 700):
                expired = signing.dumps(signing.loads(grant, salt=SALT), salt=SALT)
            self.assertEqual(self._phase8a_decide(job, self._phase8b_settlement(finding, expired)).status_code, 403)
            for target in ("apps.tally.models.TallyInvoiceSyncAction.save", "apps.tally.models.TallyInvoiceSyncJob.save",
                           "apps.tally.invoice_reconciliation.transaction.on_commit"):
                with self.subTest(target=target), mock.patch(target, side_effect=RuntimeError("injected settlement failure")), \
                        mock.patch("apps.tally.invoice_rehearsal.notify_user_safely") as notify:
                    failed = self._phase8a_decide(job, body)
                    self.assertEqual(failed.status_code, 500, failed.data)
                    notify.assert_not_called()
                job.refresh_from_db()
                self.assertEqual(job.status, "NEEDS_REVIEW")
                self.assertFalse(job.actions.filter(action=SETTLEMENT_ACTION).exists())
            first, duplicate = self.race(lambda: self._phase8a_decide(job, body), lambda: self._phase8a_decide(job, body))
            self.assertEqual(first.status_code, 200, first.data)
            self.assertEqual(duplicate.data, first.data)
            self.assertEqual(self._phase8a_decide(job, {**body, "reason": "Conflicting decision"}).status_code, 409)
            job.refresh_from_db()
            self.assertEqual(job.status, "OPTIONAL_PENDING")
            self.assertIn("OPTIONAL_VOUCHER_REVIEW", self._switch_findings(job))
            self.assertNotIn("VOUCHER_OBSERVATION_REVIEW", self._switch_findings(job))

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the isolated invoice rehearsals")
    def test_phase8b_credential_workspace_and_identity_races(self):
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness):
            _, job, installation, _, discrepant, _, finding, _ = self._phase8b_reviewed_finding()
            approver = fixtures.user(self.brand, "phase8b-continuity-approver")
            report = self._phase7c_report(job, installation)
            run = TallySyncRun.objects.create(company=self.brand, connection=self.first, status="RUNNING",
                workspace_revision=1, source_snapshot_at=timezone.now(), expected_voucher_batches=1)

            def upload_conflict():
                with commercial_operation(self.brand.pk), self.assertRaises(SyncConflict):
                    upload_vouchers(run, 0, [{"external_id": job.tally_voucher_identifier, "is_optional": False}])

            _, accepted = self.race(upload_conflict, lambda: self._phase7c_apply(job, report))
            self.assertEqual(accepted["outcome"], "REGULAR_VERIFIED")
            token = self._phase8b_grant(job, approver)
            actor = self.admin

            def revoke_approver():
                with commercial_operation(self.brand.pk):
                    get_user_model().objects.filter(pk=approver.pk).update(is_active=False)

            _, rejected = self.race(revoke_approver, lambda: self._phase8a_decide(job, self._phase8b_settlement(finding, token)))
            self.assertEqual(rejected.status_code, 403, rejected.data)
            get_user_model().objects.filter(pk=approver.pk).update(is_active=True)
            current = TallyAgent.objects.get(pk=self.first.agent.pk)
            proof = self.observe(self.first, actor, current, UUID(self.first.external_id))
            args = {"job_id": job.pk, "actor_id": actor.pk, "connector": current, "installation_id": uuid4()}

            def rotate():
                with commercial_operation(self.brand.pk):
                    changed = TallyAgent.objects.get(pk=current.pk)
                    changed.issue_token()
                    changed.save()

            def stale_recovery_grant():
                with self.assertRaises(ValidationError):
                    authorize_invoice_recovery(**args, challenge_id=proof)

            self.race(rotate, stale_recovery_grant)
            moved = self._phase8a_decide(job, self._phase8b_settlement(finding, token))
            self.assertEqual(moved.status_code, 409, moved.data)
            current.refresh_from_db()
            proof = self.observe(self.first, actor, current, UUID(self.first.external_id))
            for changes, expected in (({"voucher_guid": str(uuid4())}, "VOUCHER_IDENTITY_UNVERIFIED"),
                                      ({"master_id": 74}, "MASTER_ID_UNVERIFIED"),
                                      ({"cancelled": True}, "VOUCHER_CANCELLED"),
                                      ({"deleted": True}, "VOUCHER_DELETED"),
                                      ({"accounting": None}, "INCOMPLETE_VOUCHER_EVIDENCE")):
                with self.subTest(changes=changes):
                    grant = authorize_invoice_recovery(**args, challenge_id=proof)
                    scope = issue_recovery_observation(**args, authorization=grant)["scope"]
                    row = {"voucher_guid": scope["voucher_guid"], "master_id": scope["master_id"], "voucher_number": "READ-BACK",
                           "optional": False, "cancelled": False, "deleted": False, "accounting": observation_accounting(job.invoice_snapshot), **changes}
                    capture = {"scope": scope, "observed_at": timezone.now().isoformat(), "capture": {
                        "company_guid": scope["company_guid"], "company_name": self.first.name, "complete": True,
                        "ambiguous": False, "candidates": [row],
                    }}
                    self.assertEqual(report_optional_observation(job_id=job.pk, connector=current, report=capture)["outcome"], expected)
                    with self.assertRaises(SyncConflict):
                        self._phase8b_grant(job, approver)
            grant = authorize_invoice_recovery(**args, challenge_id=proof)
            scope = issue_recovery_observation(**args, authorization=grant)["scope"]
            capture = {**capture, "scope": scope, "observed_at": timezone.now().isoformat()}
            old_scope = headers(self.brand)

            def stale_report():
                with self.assertRaises(ValidationError):
                    report_optional_observation(job_id=job.pk, connector=current, report=capture)

            self.race(lambda: advance_workspace_revision(tenant=self.brand, expected_revision=1), stale_report)
            self.assertEqual(self._phase8a_decide(job, self._phase8b_settlement(finding, token), scope=old_scope).status_code, 409)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE8B_DOTNET_ROUNDTRIP"), "requires the explicit Windows replacement round trip")
    def test_phase8b_windows_replacement_connector_exports_only_the_original_voucher(self):
        with self.optional_settings(), self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness), TemporaryDirectory(prefix="stockflow-phase8b-") as path:
            _, job = self._prepare_rehearsal_invoice()
            connector = self.first.agent
            claim = claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=uuid4())
            recheck_optional_invoice(job_id=job.pk, connector=connector, scope=claim["scope"])
            fixture = Path(path)
            keys = {"STOCKFLOW_PHASE7B_CLAIM_PATH": "claim.json", "STOCKFLOW_PHASE7B_REPORT_PATH": "report.json",
                    "STOCKFLOW_PHASE7C_PROVIDER_PATH": "provider.xml", "STOCKFLOW_PHASE7C_TICKET_PATH": "ticket.json",
                    "STOCKFLOW_PHASE7C_OBSERVATION_PATH": "observations.json"}
            env = {**os.environ, "STOCKFLOW_RUN_LOCAL_TALLY_READONLY": "0", **{key: str(fixture / file) for key, file in keys.items()}}
            project = Path(__file__).resolve().parents[3] / "tally-agent/tests/StockFlowTallyAgent.Tests/StockFlowTallyAgent.Tests.csproj"

            def windows(test):
                completed = subprocess.run(["dotnet", "test", str(project), "--no-build", "--verbosity", "quiet",
                    "--filter", f"FullyQualifiedName~OptionalInvoiceRecoveryTests.{test}"], env=env,
                    capture_output=True, text=True, timeout=120, check=False)
                self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)

            (fixture / "claim.json").write_text(json.dumps(claim), encoding="utf-8")
            windows("ActualBackendContractRoundTrip")
            creation = json.loads((fixture / "report.json").read_text(encoding="utf-8"))
            report_optional_invoice(job_id=job.pk, connector=connector, report=creation)
            replacement = TallyAgent.objects.get(pk=connector.pk)
            replacement.issue_token()
            replacement.save()
            proof = self.observe(self.first, self.admin, replacement, UUID(self.first.external_id))
            args = {"job_id": job.pk, "actor_id": self.admin.pk, "connector": replacement, "installation_id": uuid4()}
            token = authorize_invoice_recovery(**args, challenge_id=proof)
            ticket = issue_recovery_observation(**args, authorization=token)
            (fixture / "ticket.json").write_text(json.dumps(ticket), encoding="utf-8")
            windows("ActualBackendObservationRoundTrip")
            captures = json.loads((fixture / "observations.json").read_text(encoding="utf-8"))
            actual = captures.pop("reports")["regular"]
            verified = report_optional_observation(job_id=job.pk, connector=replacement, report=actual)
            self.assertEqual(verified["outcome"], "REGULAR_VERIFIED")
            self.assertEqual(captures["scoped_recovery_exports"], 5)
            self.assertEqual(captures["additional_create_requests"], 0)
            self.assertEqual(captures["alter_requests"], 0)
            self.assertEqual(captures["delete_requests"], 0)
            job.refresh_from_db()
            self.assertEqual(job.reconciliation_details["synthetic_claim"], claim["scope"])
            self.assertEqual(job.reconciliation_details["creation_receipt"], creation["receipt"])
            self.assertNotEqual(ticket["scope"]["installation_id"], claim["scope"]["installation_id"])
            print("PHASE8B_WINDOWS " + json.dumps({"original_scope": claim["scope"], "recovery_scope": ticket["scope"],
                "verified_observation": actual, "verification_result": verified, **captures}, default=str), flush=True)

    def test_phase7a_approval_serializes_with_config_change(self):
        if db_connection.vendor != "postgresql":
            self.skipTest("PostgreSQL row locks required")
        self.fresh_order()
        self.assertEqual(self.dispatch_api().status_code, 200)
        invoice = DispatchInvoice.objects.get(dispatch_order=self.order)
        self.optional_policy()
        held = Event()
        waiting = Event()
        release = Event()

        def approve():
            close_old_connections()
            try:
                with transaction.atomic():
                    result = self.approve(invoice)
                    held.set()
                    if not release.wait(15):
                        raise TimeoutError("The config writer never reached its lock.")
                    return result
            finally:
                close_old_connections()

        def change_config():
            close_old_connections()

            def trace(execute, sql, params, many, context):
                if "tally_tallycompanyconnection" in sql and "FOR UPDATE" in sql:
                    waiting.set()
                return execute(sql, params, many, context)

            try:
                with db_connection.execute_wrapper(trace):
                    with transaction.atomic():
                        row = TallyCompanyConnection.objects.select_for_update().get(pk=self.first.pk)
                        config = dict(row.accounting_config)
                        config["sales_ledger"] = ""
                        row.accounting_config = config
                        row.save(update_fields=["accounting_config"])
            finally:
                close_old_connections()

        with self.optional_settings():
            with ThreadPoolExecutor(max_workers=2) as workers:
                first = workers.submit(approve)
                try:
                    if not held.wait(10):
                        first.result(timeout=5)
                    second = workers.submit(change_config)
                    self.assertTrue(waiting.wait(10))
                    self.assertFalse(second.done())
                finally:
                    release.set()
                response = first.result(timeout=10)
                second.result(timeout=10)
        self.assertEqual(response.status_code, 200, response.data)
        invoice.refresh_from_db()
        self.assertEqual(invoice.review_status, "APPROVED")


class DispatchGroupingTests(SimpleTestCase):
    def test_invoice_amount_in_words_preserves_rupees_and_paise(self):
        from .invoicing import invoice_amount_in_words

        self.assertEqual(invoice_amount_in_words("630.00"), "Six Hundred and Thirty Rupees Only")
        self.assertEqual(invoice_amount_in_words("110001.05"), "One Lakh Ten Thousand One Rupees and Five Paise Only")

    def test_state_cess_evidence_is_never_merged_across_different_rates(self):
        from apps.tally.invoicing import group_invoice_items
        from apps.tally.services import invoice_validation_errors

        base = {"item_price": "100", "quantity": 1, "gst_rate": "5", "cess_rate": "0"}
        grouped = group_invoice_items([{**base, "state_cess_rate": value} for value in (None, "0", "1")])
        self.assertEqual([line["state_cess_rate"] for line in grouped], [None, "0", "1"])
        self.assertEqual([line["quantity_pieces"] for line in grouped], [1, 1, 1])
        self.assertNotIn("state_cess_unsupported", invoice_validation_errors({"grouped_lines": grouped[:2]}))
        self.assertIn("state_cess_unsupported", invoice_validation_errors({"grouped_lines": grouped}))

    def test_phase8a_field_comparison_respects_precision_and_accounting_representation(self):
        ledger_guid, sales_guid, tax_guid, stock_guid = (str(uuid4()) for _ in range(4))
        snapshot = {"approval_facts": {"ledgers": [{"name": "Sales", "guid": sales_guid}, {"name": "CGST", "guid": tax_guid}]}}
        original = {"reference": "INV-3", "invoice_date": "2026-11-30", "voucher_type": "Configured Sales", "voucher_type_guid": str(uuid4()),
            "ledger_name": "Buyer", "ledger_guid": ledger_guid, "representation": "INVENTORY", "sales_ledger": "Sales",
            "subtotal": "17500.00", "tax": "437.50", "discount": "0.00", "rounding": "0.00", "total": "17937.50",
            "party_classification": {"customer_gstin": "27ABCDE1234F1Z5", "customer_gst_registration_type": "REGULAR", "place_of_supply_code": "27"},
            "lines": [{"verified_tally_stock_identity": stock_guid, "tally_stock_item_name": "Shirts", "quantity_pieces": 50,
                       "rate": "350.00", "unit": "pcs", "hsn": "6105", "gst_rate": "5.00", "amount": "17500.00", "sales_ledger": "Sales"}],
            "tax_allocations": [{"ledger": "CGST", "rate": "2.50", "amount": "437.50"}]}
        normalized = deepcopy(original)
        normalized["invoice_date"] = "20261130"
        normalized["ledger_guid"] = "{" + ledger_guid.upper() + "}"
        normalized["lines"][0].update(quantity_pieces="50.00", rate="350.000")
        normalized["voucher_number"] = "PROVIDER-89"
        self.assertEqual(invoice_accounting_differences(original, normalized, snapshot), [])
        changed = deepcopy(original)
        changed.update(ledger_name="Another buyer", ledger_guid=str(uuid4()), voucher_type="Different Sales", discount="0.01", rounding="0.01",
                       sales_ledger=[{"name": "Sales", "guid": str(uuid4())}])
        del changed["invoice_date"]
        changed["party_classification"].update(customer_gstin="29ABCDE1234F1Z5", customer_gst_registration_type="COMPOSITION", place_of_supply_code="29")
        changed["lines"][0].update(quantity_pieces=45, rate="388.888", unit="box", hsn="9999", gst_rate="12.00", sales_ledger="Other sales")
        changed["tax_allocations"] = [[{"field": "LEDGERNAME", "value": "Incorrect tax"},
                                       {"field": "LEDGERGUID", "value": tax_guid}, {"field": "TAXRATE", "value": "4.00"},
                                       {"field": "AMOUNT", "value": "438.00"}]]
        self.assertEqual(original["total"], changed["total"])
        differences = {row["field"]: row for row in invoice_accounting_differences(original, changed, snapshot)}
        self.assertTrue({"ledger_name", "ledger_guid", "voucher_type", "invoice_date", "discount", "rounding", "sales_ledger_guid",
                         "party.customer_gstin", "party.customer_gst_registration_type", "party.place_of_supply_code", "inventory.quantity_pieces",
                         "inventory.rate", "inventory.unit", "inventory.hsn", "inventory.gst_rate", "inventory.sales_ledger", "tax_allocation.ledger",
                         "tax_allocation.rate", "tax_allocation.amount"}.issubset(differences))
        self.assertIsNone(differences["invoice_date"]["observed"])
        self.assertEqual(differences["inventory.rate"]["observed"], "388.888")
        self.assertEqual(differences["inventory.rate"]["identity"], stock_guid)
        replacement_tax_guid = str(uuid4())
        changed_tax_identity = {**original, "sales_ledger": [
            {"name": "Sales", "guid": sales_guid}, {"name": "CGST", "guid": replacement_tax_guid},
        ]}
        self.assertEqual([(row["field"], row["approved"], row["observed"])
                          for row in invoice_accounting_differences(original, changed_tax_identity, snapshot)],
                         [("tax_allocation.ledger_guid", tax_guid, replacement_tax_guid)])
        accounting = {**original, "representation": "ACCOUNTING", "lines": []}
        actual = {**accounting, "tax_allocations": [*accounting["tax_allocations"], [
            {"field": "LEDGERNAME", "value": "Sales"}, {"field": "LEDGERGUID", "value": sales_guid}, {"field": "AMOUNT", "value": "15750.00"},
        ], [
            {"field": "LEDGERNAME", "value": "Buyer"}, {"field": "LEDGERGUID", "value": ledger_guid}, {"field": "AMOUNT", "value": "-17937.50"},
        ]]}
        differences = invoice_accounting_differences(accounting, actual, snapshot)
        self.assertEqual([row["field"] for row in differences], ["sales_allocation.amount"])
        repeated = {**actual, "tax_allocations": [*actual["tax_allocations"], actual["tax_allocations"][1],
                                                  actual["tax_allocations"][2]]}
        self.assertCountEqual([row["field"] for row in invoice_accounting_differences(accounting, repeated, snapshot)],
                              ["party_allocation.row_count", "sales_allocation.row_count"])
        zero_tax = {**accounting, "tax_allocations": []}
        absent = {**zero_tax, "posting_rows_unverified": True}
        self.assertCountEqual([row["field"] for row in invoice_accounting_differences(zero_tax, absent, snapshot)],
                              ["party_allocation.row_count", "party_allocation.amount",
                               "sales_allocation.row_count", "sales_allocation.amount"])

        two_rates = deepcopy(original)
        two_rates["lines"].append({**original["lines"][0], "rate": "300.00", "amount": "15000.00"})
        reordered = {**two_rates, "lines": list(reversed(two_rates["lines"]))}
        self.assertEqual(invoice_accounting_differences(two_rates, reordered, snapshot), [])
        reordered["lines"][0] = {**reordered["lines"][0], "quantity_pieces": 45}
        self.assertEqual([row["field"] for row in invoice_accounting_differences(two_rates, reordered, snapshot)],
                         ["inventory.quantity_pieces"])
        ambiguous = {**original, "lines": [original["lines"][0], {**original["lines"][0], "quantity_pieces": 30}]}
        changed_ambiguous = {**ambiguous, "lines": [{**line, "quantity_pieces": 40} for line in ambiguous["lines"]]}
        quantities = [row for row in invoice_accounting_differences(ambiguous, changed_ambiguous, snapshot)
                      if row["field"] == "inventory.quantity_pieces"]
        self.assertCountEqual([(row["approved"], row["observed"]) for row in quantities],
                              [(50, None), (30, None), (None, 40), (None, 40)])

    def test_grouping_preserves_accounting_dimensions_and_decimal_totals(self):
        base = {
            "item_price": "8.25", "quantity": 1, "piece_count": 3, "discount": ".14", "tax": "1.11",
            "unit": "pcs", "hsn": "6105", "verified_tally_stock_identity": "synthetic", "gst_rate": "5.00",
            "sales_ledger": "Synthetic sales", "sales_ledger_id": 7, "stock_mapping_status": "VERIFIED",
            "accounting_allocations": [{"ledger": 7}], "gst_treatment": "TAXABLE",
        }
        variants = [
            {}, {}, {"hsn": "6205"}, {"unit": "nos"}, {"gst_rate": "12"},
            {"gst_treatment": "COMPOSITION"}, {"sales_ledger_id": 8},
            {"accounting_allocations": [{"ledger": 8}]}, {"inventory_group_id": 5}, {"discount_treatment": "other"},
        ]
        lines = group_invoice_items([dict(base, **variant) for variant in variants])
        self.assertEqual(len(lines), 9)
        self.assertEqual(sum(line["quantity_pieces"] for line in lines), 30)
        self.assertEqual(sum(Decimal(line["amount"]) for line in lines), Decimal("247.50"))
        self.assertEqual(sum(Decimal(line["discount"]) for line in lines), Decimal("1.40"))
        self.assertEqual(sum(Decimal(line["tax"]) for line in lines), Decimal("11.10"))
