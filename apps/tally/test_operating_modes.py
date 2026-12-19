import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agents.models import Agent
from apps.business.datasets import advance_workspace_revision, operating_context
from apps.business.historical_ownership import canonical_digest
from apps.business.models import Brand, CommercialDataset
from apps.business.test_dataset_operating_context import user
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import DispatchInvoice, Order

from . import test_activation as fixtures
from .activation import activate_destination, authorize_activation, authorize_activation_recovery, pause_activation_recovery
from .company_lifecycle import (
    RETIRED, STANDALONE_RETIREMENT, authorize_preparation, authorize_standalone_retirement,
    begin_preparation, cancel_disconnection, pause_disconnection, retire_connection,
)
from .models import TallyCompanyConnection, TallyConnectorApiKey, TallyInvoiceSyncJob, TallyLedgerSyncJob, TallyManagementAudit, TallySyncRun
from .operating_scope import accounting, operational_connections
from .services import fail_sync, start_sync
from .switching_readiness import switching_readiness


class OperatingModeTests(fixtures.ActivationFixture):
    def local_workspace(self):
        retired = self.retire_current(self.first, 1)
        prepared, _, _ = self.prepare(retired, name="Synthetic standalone")
        result = self.activate(authorize_activation(**self.scope(prepared)))
        return result["dataset_id"]

    def grant(self, dataset_id, **overrides):
        return authorize_standalone_retirement(**{
            "brand_id": self.brand.pk, "actor_id": self.admin.pk, "dataset_id": dataset_id,
            "expected_revision": operating_context(self.brand.pk).revision,
            "reason": "Synthetic mode transition", **overrides,
        })

    def pause(self, grant):
        return pause_disconnection(authorization=grant, actor_id=self.admin.pk, purpose=STANDALONE_RETIREMENT)

    def retire(self, grant):
        return retire_connection(authorization=grant, actor_id=self.admin.pk, purpose=STANDALONE_RETIREMENT)

    def request_ok(self, client, method, url, data=None, *, brand=None, expected=200, **extra):
        options = {**headers(brand or self.brand), **extra}
        if data is not None:
            options.update(data=data, format="json")
        response = getattr(client, method)(url, **options)
        self.assertEqual(response.status_code, expected, response.data)
        return response.data

    def local_sale(self, brand, admin, agent, variant):
        admin_api, agent_api = APIClient(), APIClient()
        admin_api.force_authenticate(user=admin)
        agent_api.force_authenticate(user=agent.user)

        def call(client, method, url, data=None, **options):
            return self.request_ok(client, method, url, data, brand=brand, **options)

        buyer = call(agent_api, "post", "/api/customers/", {"name": "A Buyer"}, expected=201)["id"]
        call(agent_api, "patch", f"/api/customers/{buyer}/", {"contact": "5550100"})
        call(admin_api, "patch", f"/api/customers/{buyer}/", {"agent": agent.pk, "address": "Synthetic"})
        order = call(admin_api, "post", "/api/orders/", {"customer": buyer, "agent": agent.pk}, expected=201)["id"]
        call(admin_api, "post", f"/api/orders/{order}/add-item/", {
            "qr_code": str(variant.qr_code), "quantity": 1, "size_group": "M,L,XL",
        }, expected=201)
        item = Order.objects.get(pk=order).items.get()
        call(admin_api, "patch", f"/api/orders/order-items/{item.pk}/", {"quantity": 2})
        call(admin_api, "post", f"/api/orders/{order}/place-order/", {})
        call(admin_api, "patch", f"/api/orders/order-items/{item.pk}/", {"packed_quantity": 3})
        partial = call(admin_api, "post", f"/api/orders/{order}/dispatch/", {"dispatch_type": "partial"})
        remainder = partial["remaining_order_id"]
        remaining_item = Order.objects.get(pk=remainder).items.get()
        call(admin_api, "patch", f"/api/orders/order-items/{remaining_item.pk}/", {"packed_quantity": 3})
        call(admin_api, "patch", f"/api/orders/{remainder}/", {"status": "PACKED"})
        call(admin_api, "post", f"/api/orders/{remainder}/dispatch/", {})
        invoices = list(DispatchInvoice.objects.filter(original_order_id=order).order_by("sequence"))
        self.assertEqual([row.dispatch_order_id for row in invoices], [order, remainder])
        self.assertEqual(Order.objects.get(pk=remainder).split_from_id, order)
        for invoice in invoices:
            detail = call(agent_api, "get", f"/api/orders/invoices/{invoice.pk}/")
            self.assertEqual(detail["operating_mode"], "STANDALONE")
            self.assertIsNone(detail["tally_mapping"])
            self.assertFalse(invoice.tally_sync_jobs.exists())
        self.assertFalse(TallyLedgerSyncJob.objects.filter(customer_id=buyer).exists())
        call(agent_api, "get", f"/api/orders/{remainder}/")
        summary = call(admin_api, "get", "/api/dashboard/")
        self.assertEqual(summary["order_summary"]["dispatched"], 2)
        self.assertEqual(summary["agents"][0]["customers"], 1)
        today = timezone.localdate().isoformat()
        analytics = call(admin_api, "get", f"/api/dashboard/analytics/?from={today}&to={today}")
        self.assertEqual(analytics["kpis"]["total_sets"], 2)
        return buyer, order, remainder, invoices

    def test_untouched_standalone_workflows_and_legacy_ambiguity(self):
        brand = Brand.objects.create(name="Untouched standalone")
        admin = user(brand, "untouched-admin")
        agent = Agent.objects.create(user=user(brand, "untouched-agent", role="AGENT"))
        item = Item.objects.create(brand=brand, name="Standalone item", type="gents", price="25")
        variant = ItemVariant.objects.create(item=item)
        stock = ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=12)
        self.assertEqual(operating_context(brand.pk).metadata()["operating_mode"], "STANDALONE")
        buyer, _, _, _ = self.local_sale(brand, admin, agent, variant)
        stock.refresh_from_db()
        self.assertEqual(stock.stock, 10)
        self.assertIsNone(Customer.objects.get(pk=buyer).dataset_id)
        with self.assertRaises(ValidationError):
            self.grant(None, brand_id=brand.pk, actor_id=admin.pk, expected_revision=0)
        for label in ("A", "B"):
            TallyCompanyConnection.objects.create(company=brand, external_id=label)
        self.assertEqual(operating_context(brand.pk).metadata()["operating_mode"], "TALLY")
        self.assertFalse(operational_connections(brand.pk).exists())

    def test_tally_mode_customer_create_queues_reviewable_ledger_intent(self):
        TallyCompanyConnection.objects.filter(pk=self.first.pk).update(
            accounting_config={"ledger_group": "Sundry Debtors"})
        created = self.request_ok(self.admin_api(), "post", "/api/customers/", {
            "name": "West Buyer",
            "address": "4 Market Road",
            "contact": "9876500001",
            "gst": "27AAPFU0939F1Z5",
            "state": "Maharashtra",
            "state_code": "27",
            "country": "IN",
            "pincode": "400001",
            "pan": "AAPFU0939F",
            "gst_registration_type": "REGULAR",
        }, expected=201)
        customer = Customer.objects.get(pk=created["id"])
        job = TallyLedgerSyncJob.objects.get(customer=customer)
        self.assertEqual(job.operation, "CREATE")
        self.assertEqual(job.status, "AWAITING_APPROVAL")
        self.assertEqual(job.workspace_revision, operating_context(self.brand.pk).provenance)
        self.assertEqual(job.customer_name, "West Buyer")
        self.assertEqual(job.ledger_snapshot["state"], "Maharashtra")
        self.assertEqual(job.ledger_snapshot["country"], "IN")
        self.assertEqual(job.ledger_snapshot["pincode"], "400001")
        self.assertEqual(job.ledger_snapshot["pan"], "AAPFU0939F")
        self.assertEqual(job.ledger_snapshot["gst_registration_type"], "Regular")
        self.assertTrue(job.ledger_snapshot["group"])
        self.assertIsNone(customer.tally_ledger_id)
        self.assertIsNone(customer.tally_synced_at)

    def test_tally_mode_offline_customer_create_is_explicit_and_recoverable(self):
        TallyCompanyConnection.objects.filter(pk=self.first.pk).update(
            accounting_config={"ledger_group": "Sundry Debtors"})
        with patch("apps.tally.services.operational_connections",
                   return_value=TallyCompanyConnection.objects.none()):
            created = self.request_ok(self.admin_api(), "post", "/api/customers/",
                                      {"name": "Offline Buyer"}, expected=201)
        customer = Customer.objects.get(pk=created["id"])
        self.assertEqual(customer.import_status, "REVIEW")
        self.assertFalse(TallyLedgerSyncJob.objects.filter(customer=customer).exists())
        self.request_ok(self.admin_api(), "post", "/api/tally/ledger-sync/",
                        {"customer": customer.pk})
        job = TallyLedgerSyncJob.objects.get(customer=customer)
        self.assertEqual(job.operation, "CREATE")
        self.assertEqual(job.status, "AWAITING_APPROVAL")

    def test_tally_mode_missing_destination_group_requires_review(self):
        TallyCompanyConnection.objects.filter(pk=self.first.pk).update(accounting_config={})
        created = self.request_ok(self.admin_api(), "post", "/api/customers/",
                                  {"name": "Groupless Buyer"}, expected=201)
        job = TallyLedgerSyncJob.objects.get(customer_id=created["id"])
        self.assertEqual(job.status, "VALIDATION_REQUIRED")
        self.assertIn("ledger_group", job.error_message)

    def test_round_trip_restores_the_exact_standalone_history(self):
        standalone = self.local_workspace()
        Item.objects.filter(pk=self.variant.item_id).update(type="gents")
        stock = ItemVariantSize.objects.create(item_variant=self.variant, size="M,L,XL", stock=12)
        buyer, order, remainder, invoices = self.local_sale(self.brand, self.admin, self.agent, self.variant)
        draft = Order.objects.create(customer_id=buyer, agent=self.agent, dataset_id=standalone,
                                     status="DRAFT", draft_workspace_revision=3, created_by=self.admin)
        before = [(row.pk, row.invoice_number, canonical_digest(row.item_snapshot),
                   canonical_digest(row.approved_tally_snapshot)) for row in [*invoices, self.invoice]]
        self.variant.refresh_from_db()
        setup = (self.stock.stock, self.variant.item.price, str(self.variant.qr_code), self.variant.image.name,
                 self.permanent.pk, self.agent.pk, self.agent.user_id)
        grant = self.grant(standalone)
        self.pause(grant)
        meta = self.request_ok(self.admin_api(), "get", "/api/sync/state/")
        self.assertTrue(meta["commercial_maintenance"])
        self.request_ok(self.admin_api(), "post", "/api/customers/", {"name": "Paused"}, expected=409)
        closed = self.retire(grant)
        self.assertEqual(self.retire(grant), closed)
        self.assertEqual((closed["source_connection_id"], closed["workspace_revision"]), (None, 4))
        self.assertEqual(TallyCompanyConnection.objects.filter(company=self.brand).count(), 1)
        self.assertEqual(operating_context(self.brand.pk).event_scope, "closed@4")
        self.request_ok(self.admin_api(), "post", "/api/customers/", {"name": "Closed"}, expected=403)
        self.request_ok(self.admin_api(), "get", f"/api/items/{self.variant.item_id}/")
        self.assertEqual(self.request_ok(self.admin_api(), "get", "/api/dashboard/")["order_summary"]["dispatched"], 0)

        prepared, _, _ = self.prepare(closed, uuid4())
        capture = self.projection(prepared)
        tally_id = prepared["destination_dataset_id"]
        self.assertEqual(self.request_ok(self.admin_api(), "get", "/api/customers/")["count"], 0)
        active = self.activate(authorize_activation(**self.scope(prepared, capture)), capture)
        technical = TallyCompanyConnection.objects.get(pk=active["destination_connection_id"])
        tally_buyer = Customer.objects.get(dataset_id=tally_id, name="A Buyer")
        self.assertNotEqual(tally_buyer.pk, buyer)
        self.assertEqual((active["workspace_revision"], operating_context(self.brand.pk).mode), (5, "TALLY"))
        self.assertTrue(active["invoice_findings"])
        balance = self.request_ok(self.admin_api(), "get", "/api/tally/outstanding/summary/")
        self.assertFalse(balance["has_current_snapshot"])
        self.assertIsNone(balance["is_stale"])
        self.register(technical)
        closed_again = self.retire_current(technical, 5)
        self.assertEqual(closed_again["workspace_revision"], 6)
        technical.refresh_from_db()
        self.assertIsNotNone(technical.retired_at)
        self.assertIsNotNone(technical.agent.revoked_at)

        target = dict(brand_id=self.brand.pk, actor_id=self.admin.pk, retirement_operation_id=closed_again["operation_id"],
                      expected_revision=6, mode="STANDALONE", standalone_dataset_id=standalone)
        for wrong in (self.a.pk, tally_id):
            with self.assertRaises(ValidationError):
                authorize_preparation(**{**target, "standalone_dataset_id": wrong})
        archived = begin_preparation(authorization=authorize_preparation(**target), actor_id=self.admin.pk)
        self.assertEqual(archived["outcome"], "ARCHIVED")
        scope = self.scope(archived)
        with self.assertRaises(ValidationError):
            authorize_activation(**{**scope, "purpose": "ACTIVATE"})
        restore = authorize_activation(**scope)
        competitor = authorize_activation(**scope)

        def reject_competitor():
            with self.assertRaises(ValidationError):
                self.activate(competitor, purpose="RESTORE")

        final, _ = self.race(lambda: self.activate(restore, purpose="RESTORE"), reject_competitor)
        self.assertEqual(self.activate(restore, purpose="RESTORE"), final)
        self.assertEqual((final["dataset_id"], final["workspace_revision"]), (standalone, 7))
        self.assertEqual(list(CommercialDataset.objects.filter(brand=self.brand, status="ACTIVE").values_list("pk", flat=True)),
                         [standalone])
        self.assertFalse(operational_connections(self.brand.pk).exists())
        self.assertFalse(accounting(type(self.balance).objects.all(), self.brand).exists())
        self.request_ok(self.admin_api(), "get", f"/api/orders/{draft.pk}/", expected=404)
        draft.refresh_from_db()
        self.assertEqual(draft.draft_workspace_revision, 3)
        self.assertEqual(Order.objects.get(pk=remainder).split_from_id, order)
        self.assertEqual(Customer.objects.get(pk=buyer).dataset_id, standalone)
        self.assertTrue(type(self.voucher).objects.filter(pk=self.voucher.pk, connection=self.first).exists())
        self.assertEqual(TallyInvoiceSyncJob.objects.get(pk=self.job.pk).status, "VALIDATION_ONLY")
        self.assertTrue(type(self.ledger).objects.filter(pk=self.ledger.pk, customer=self.customer).exists())
        for invoice, expected in zip([*invoices, self.invoice], before):
            invoice.refresh_from_db()
            self.assertEqual((invoice.pk, invoice.invoice_number, canonical_digest(invoice.item_snapshot),
                              canonical_digest(invoice.approved_tally_snapshot)), expected)
        stock.refresh_from_db()
        self.stock.refresh_from_db()
        self.variant.refresh_from_db()
        self.permanent.refresh_from_db()
        self.assertEqual(stock.stock, 10)
        self.assertEqual((self.stock.stock, self.variant.item.price, str(self.variant.qr_code), self.variant.image.name,
                          self.permanent.pk, self.permanent.agent_id, self.agent.user_id), setup)
        self.assertEqual(self.request_ok(self.admin_api(), "get", "/api/dashboard/")["order_summary"]["dispatched"], 2)
        print("PHASE4A_EVIDENCE " + json.dumps({
            "synthetic": True, "transitions": [{"revision": revision, "mode": mode, "dataset_id": dataset}
                for revision, mode, dataset in [(3, "STANDALONE", standalone), (4, None, None),
                    (5, "TALLY", tally_id), (6, None, None), (7, "STANDALONE", standalone)]],
            "standalone_customer_id": buyer, "tally_customer_id": tally_buyer.pk,
            "order_id": order, "split_order_id": remainder, "retained_draft_revision": draft.draft_workspace_revision,
            "invoices": [{"id": row[0], "number": row[1], "item_snapshot_sha256": row[2],
                          "approved_snapshot_sha256": row[3]} for row in before],
            "stock": {"id": stock.pk, "before_transition": 10, "after_restoration": stock.stock},
            "inventory": {"item_id": self.variant.item_id, "variant_id": self.variant.pk,
                          "price": str(setup[1]), "qr": setup[2], "image": setup[3], "assignment_id": setup[4]},
            "agent_id": self.agent.pk, "user_id": self.agent.user_id,
            "retired_tally_connection_id": technical.pk, "historical_voucher_id": self.voucher.pk,
        }, sort_keys=True))

    def test_standalone_retirement_authorization_readiness_and_rollback(self):
        standalone = self.local_workspace()
        buyer = Customer.objects.create(company=self.brand, dataset_id=standalone, name="Local")
        unfinished = Order.objects.create(customer=buyer, dataset_id=standalone, status="PENDING")
        with self.assertRaisesMessage(ValidationError, "PENDING_ORDER"):
            self.grant(standalone)
        Order.objects.filter(pk=unfinished.pk).update(status="DISPATCHED")
        self.assertTrue(switching_readiness(actor_id=self.admin.pk, brand_id=self.brand.pk)["eligible"])
        with self.assertRaises(ValidationError):
            self.grant(self.a.pk)
        other = Brand.objects.create(name="Other tenant")
        outsider = user(other, "foreign-admin")
        with self.assertRaises(PermissionDenied):
            self.grant(standalone, actor_id=outsider.pk)
        stale = self.grant(standalone)
        advance_workspace_revision(tenant=self.brand, expected_revision=3)
        with self.assertRaises(ValidationError):
            self.pause(stale)
        grant = self.grant(standalone)
        with self.assertRaises(PermissionDenied):
            pause_disconnection(authorization=grant, actor_id=self.admin.pk)
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 601):
            with self.assertRaises(PermissionDenied):
                self.pause(grant)
        operation = self.pause(grant)
        for target in ("apps.tally.company_lifecycle.Brand.refresh_from_db", "apps.tally.company_lifecycle._record"):
            with patch(target, side_effect=RuntimeError("Synthetic retirement fault")):
                with self.assertRaisesMessage(RuntimeError, "Synthetic retirement fault"):
                    self.retire(grant)
            self.brand.refresh_from_db()
            self.assertEqual(self.brand.commercial_pause_id, operation)
            self.assertEqual(operating_context(self.brand.pk).dataset_id, standalone)
            self.assertEqual(self.brand.workspace_revision, 4)
            self.assertFalse(TallyManagementAudit.objects.filter(action=RETIRED, details__operation_id=str(operation)).exists())
        cancel_disconnection(authorization=grant, actor_id=self.admin.pk, purpose=STANDALONE_RETIREMENT)
        with self.assertRaises(ValidationError):
            self.retire(grant)

    def test_retirement_serializes_against_commercial_writers(self):
        standalone = self.local_workspace()
        buyer = Customer.objects.create(company=self.brand, dataset_id=standalone, agent=self.agent, name="Local")
        other = Brand.objects.create(name="Unrelated standalone")
        other_admin = user(other, "unrelated-admin")
        grant = self.grant(standalone)

        def reject_stale_pause():
            with self.assertRaisesMessage(ValidationError, "readiness is stale"):
                self.pause(grant)

        self.race(lambda: self.request_ok(self.admin_api(), "post", "/api/customers/", {"name": "Concurrent"},
                                         expected=201), reject_stale_pause)
        grant = self.grant(standalone)

        def place_order():
            return self.request_ok(self.admin_api(), "post", "/api/orders/", {
                "customer": buyer.pk, "agent": self.agent.pk,
            }, expected=409)

        def pause():
            outcome = self.pause(grant)
            self.request_ok(self.admin_api(other_admin), "post", "/api/customers/", {"name": "Independent"},
                            brand=other, expected=201)
            return outcome

        self.race(pause, place_order)
        self.race(lambda: self.retire(grant), lambda: self.retire(grant))
        self.assertEqual(operating_context(self.brand.pk).revision, 4)
        self.assertEqual(TallyManagementAudit.objects.filter(company=self.brand, action=RETIRED).count(), 2)

    def test_completed_dispatch_invalidates_retirement_readiness(self):
        standalone = self.local_workspace()
        Item.objects.filter(pk=self.variant.item_id).update(type="gents")
        stock = ItemVariantSize.objects.create(item_variant=self.variant, size="M,L,XL", stock=12)
        grant = self.grant(standalone)

        def reject_stale_pause():
            with self.assertRaisesMessage(ValidationError, "readiness is stale"):
                self.pause(grant)

        self.race(lambda: self.local_sale(self.brand, self.admin, self.agent, self.variant), reject_stale_pause)
        stock.refresh_from_db()
        self.assertEqual(stock.stock, 10)
        self.assertFalse(operating_context(self.brand.pk).paused)

    def test_available_local_work_keeps_tally_mode_during_connector_failure(self):
        run, _ = start_sync(self.first, self.first.agent, {"tally_company_identifier": self.first.external_id,
            "source_snapshot_at": timezone.now(), "expected_batches": 1, "total_ledger_count": 0})
        fail_sync(run, ["Simulated local Tally unavailable and network interrupted"])
        key = TallyConnectorApiKey(company=self.brand, expires_at=timezone.now() - timedelta(seconds=1))
        expired = key.issue_key()
        key.save()
        connector = self.first.agent
        connector.revoke()
        connector.save(update_fields=["is_active", "revoked_at"])
        for credential in (expired, self.token):
            self.assertEqual(self.connector_api(credential).get("/api/tally/connector/workspace/").status_code, 401)
        self.assertEqual(operating_context(self.brand.pk).metadata()["operating_mode"], "TALLY")
        type(self.balance.snapshot).objects.filter(pk=self.balance.snapshot_id).update(
            snapshot_at=timezone.now() - timedelta(days=30),
        )
        balance = self.request_ok(self.admin_api(), "get", "/api/tally/outstanding/summary/")
        self.assertFalse(balance["has_current_snapshot"])
        self.assertIsNone(balance["is_stale"])
        buyer = self.request_ok(self.admin_api(), "post", "/api/customers/", {"name": "Pending mapping", "agent": self.agent.pk},
                                expected=201)["id"]
        created = self.request_ok(self.admin_api(), "post", "/api/orders/", {"customer": buyer, "agent": self.agent.pk},
                                  expected=201)["id"]
        self.assertEqual(Order.objects.get(pk=created).dataset_id, self.a.pk)
        self.assertIsNone(Customer.objects.get(pk=buyer).tally_ledger_id)
        self.assertTrue(TallyLedgerSyncJob.objects.filter(customer_id=buyer).exists())
        self.request_ok(self.admin_api(), "get", f"/api/items/{self.variant.item_id}/")
        self.first.refresh_from_db()
        self.assertIsNone(self.first.retired_at)
        self.assertEqual(operating_context(self.brand.pk).revision, 1)
        self.assertEqual(CommercialDataset.objects.filter(brand=self.brand).count(), 1)

    def test_verified_empty_capture_is_distinct_from_missing_snapshot(self):
        summary = self.request_ok(self.admin_api(), "get", "/api/tally/outstanding/summary/")
        self.assertFalse(summary["has_current_snapshot"])
        self.assertIsNone(summary["is_stale"])
        self.assertEqual(summary["availability"], "UNAVAILABLE")

        run = TallySyncRun.objects.create(company=self.brand, connection=self.first,
            source_snapshot_at=timezone.now(), status="COMPLETED", workspace_revision=1)
        snapshot = type(self.balance.snapshot).objects.create(company=self.brand, connection=self.first,
            sync_run=run, snapshot_at=timezone.now(), status="COMPLETE", reconciliation={
                "verified": True, "record_count": 0, "financial_capture": {"protocol": "SYNTHETIC_FINANCE_V1",
                    "capture_type": "OUTSTANDING", "dataset_id": self.a.pk, "transport": "XML", "completeness": "COMPLETE"},
            })
        summary = self.request_ok(self.admin_api(), "get", "/api/tally/outstanding/summary/")
        self.assertTrue(summary["has_current_snapshot"])
        self.assertIsNone(summary["is_stale"])
        self.assertIsNone(summary["total_receivable"])
        self.assertEqual(summary["availability"], "VERIFIED_EMPTY")
        self.assertEqual(summary["customer_count"], 0)

        type(self.balance).objects.all().delete()
        type(snapshot).objects.update(status="PENDING")
        summary = self.request_ok(self.admin_api(), "get", "/api/tally/outstanding/summary/")
        self.assertFalse(summary["has_current_snapshot"])
        self.assertIsNone(summary["is_stale"])
        self.assertIsNone(summary["total_receivable"])
        self.assertEqual(summary["availability"], "UNAVAILABLE")

    def test_activation_rollback_and_membership_revalidation(self):
        standalone = self.local_workspace()
        grant = self.grant(standalone)
        self.pause(grant)

        def revoked_actor():
            with self.assertRaises(PermissionDenied):
                self.retire(grant)

        self.race(lambda: type(self.admin).objects.filter(pk=self.admin.pk).update(is_active=False), revoked_actor)
        type(self.admin).objects.filter(pk=self.admin.pk).update(is_active=True)
        closed = self.retire(grant)
        local, _, _ = self.prepare(closed, name="Fresh standalone")
        tally, _, _ = self.prepare(closed, uuid4())
        capture = self.projection(tally)
        local_grant = authorize_activation(**self.scope(local))
        tally_grant = authorize_activation(**self.scope(tally, capture))
        with patch("apps.tally.activation._record", side_effect=RuntimeError("Synthetic audit fault")):
            with self.assertRaises(RuntimeError):
                self.activate(local_grant)
        self.assertEqual(operating_context(self.brand.pk).revision, 4)
        self.assertFalse(operating_context(self.brand.pk).available)

        def reject_tally():
            with self.assertRaises(ValidationError):
                activate_destination(authorization=tally_grant, actor_id=self.admin.pk, purpose="ACTIVATE", projection=capture)

        result, _ = self.race(lambda: self.activate(local_grant), reject_tally)
        recovery = authorize_activation_recovery(actor_id=self.admin.pk, brand_id=self.brand.pk,
                                                operation_id=result["operation_id"], reason="Synthetic recovery")
        self.assertEqual(pause_activation_recovery(authorization=recovery, actor_id=self.admin.pk)["workspace_revision"], 5)
        self.assertTrue(operating_context(self.brand.pk).paused)
