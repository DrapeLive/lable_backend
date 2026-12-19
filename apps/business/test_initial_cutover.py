import json
import os
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter, sleep
from unittest import skipUnless
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agents.models import Agent, AgentItem
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.notification.tasks import _eligible_recipient
from apps.orders.models import DispatchInvoice, Order
from apps.sync.events import record_change
from apps.sync.tickets import issue_ticket, resolve_ticket
from apps.tally.customer_workflow import authorized_customers
from apps.tally.dataset_identity import VerifiedConnectionObservation, bind_verified_connection
from apps.tally.models import TallyAgent, TallyCompanyConnection, TallyLedger, TallyLedgerGroup, TallyAgentGroupAssignment

from . import test_historical_ownership as phase2a
from . import test_synthetic_attribution as phase2b
from .datasets import operating_context
from .historical_execution import execute_synthetic_attribution, review_synthetic_attribution
from .historical_ownership import _manifest_in_snapshot, canonical_digest
from .initial_cutover import (
    execute_synthetic_initial_cutover, inspect_initial_cutover, plan_initial_cutover,
    tenant_checkpoint, verify_archived_history,
)
from .models import Brand, CommercialDataset


def admin_client(actor):
    client = APIClient()
    client.force_authenticate(actor)
    return client


class CommercialMaintenanceTests(TestCase):
    def test_pause_keeps_legacy_reads_and_fences_only_target_brand_writes(self):
        target = Brand.objects.create(name="Target", commercial_pause_id=uuid4())
        foreign = Brand.objects.create(name="Foreign")
        for brand in (target, foreign):
            user = phase2a.user(brand, f"cutover-admin-{brand.pk}")
            customer = Customer.objects.create(company=brand, name="Customer")
            client = admin_client(user)
            url = f"/api/customers/{customer.pk}/"
            self.assertEqual(client.get(url).status_code, 200)
            changed = client.patch(url, {"name": "Changed"}, format="json")
            if brand == target:
                self.assertEqual(changed.status_code, 409)
                self.assertEqual(changed.data["code"], "commercial_maintenance")
                self.assertEqual(operating_context(brand.pk).metadata()["workspace_revision"], 0)
            else:
                self.assertEqual(changed.status_code, 200, changed.data)

    def test_order_list_remains_readable_without_reaping_drafts_during_pause(self):
        from datetime import timedelta

        brand = Brand.objects.create(name="Paused order tenant", commercial_pause_id=uuid4())
        admin = phase2a.user(brand, "paused-order-admin")
        customer = Customer.objects.create(company=brand, name="Fixture customer")
        draft = Order.objects.create(customer=customer, created_by=admin, status="DRAFT")
        Order.objects.filter(pk=draft.pk).update(created_at=timezone.now() - timedelta(hours=2))
        client = admin_client(admin)
        self.assertEqual(client.get("/api/orders/").status_code, 200)
        self.assertTrue(Order.objects.filter(pk=draft.pk, status="DRAFT").exists())
        self.assertEqual(client.post(f"/api/orders/{draft.pk}/place-order/", {}, format="json").data["code"],
                         "commercial_maintenance")


@skipUnless(connection.vendor == "postgresql" and os.environ.get("STOCKFLOW_PHASE2C_REHEARSAL") == "1",
            "requires an opted-in disposable Phase 2C PostgreSQL cluster")
class InitialCutoverTests(TransactionTestCase):
    observe = phase2b.SyntheticAttributionTests.observe
    history = phase2b.SyntheticAttributionTests.history
    login = phase2b.SyntheticAttributionTests.login
    check_unchanged = phase2b.SyntheticAttributionTests.check_unchanged
    populate_split_population = phase2b.SyntheticAttributionTests.populate_split_population

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        connection.ensure_connection()
        cls.dsn = {key.lower(): connection.settings_dict[key] for key in ("HOST", "PORT")}
        cls.dsn["dbname"] = connection.settings_dict["NAME"]
        with connection.cursor() as cursor:
            phase2b.install_disposable_sql(cursor, initial_cutover=True)

    def setUp(self):
        phase2b.SyntheticAttributionTests.setUp(self)
        self.operation_id = uuid4()
        self.archive = CommercialDataset.objects.create(brand=self.brand, name="Standalone archive", mode="STANDALONE")
        self.historical = Customer.objects.create(company=self.brand, dataset=self.archive, name="Historical standalone")
        self.permanent_agent = Agent.objects.create(user=phase2a.user(self.brand, "permanent-agent", "AGENT"))
        AgentItem.objects.create(agent=self.permanent_agent, variant_id=self.stock.item_variant_id)
        self.plan = dict(active_id=self.dataset.pk, archive_ids=[self.archive.pk],
                         operation_id=self.operation_id, client_protocol=2)
        self.admin_api = admin_client(self.admin)
        self.foreign = Brand.objects.create(name="Independent standalone")
        self.foreign_admin = phase2a.user(self.foreign, "independent-admin")
        self.foreign_customer = Customer.objects.create(company=self.foreign, name="Independent fixture")

    def pause(self):
        # The disposable bootstrap operator owns this setup step. Ordinary
        # runtime identities have no grant on the pause field.
        with transaction.atomic():
            brand = Brand.objects.select_for_update().get(pk=self.brand.pk)
            self.assertIsNone(brand.commercial_pause_id)
            Brand.objects.filter(pk=brand.pk).update(commercial_pause_id=self.operation_id)

    def vote(self, reviewer):
        with self.login(reviewer):
            return review_synthetic_attribution(
                approval_id=self.approval_id, execution_id=self.execution_id,
                brand_id=self.brand.pk, executor=phase2b.EXECUTOR,
                expires_at=self.expiry, cutover=self.plan,
            )

    def approve(self):
        self.assertEqual(self.vote(phase2b.REVIEWERS[0]), "FIRST_REVIEW")
        self.assertEqual(self.vote(phase2b.REVIEWERS[1]), "APPROVED")

    def execute(self):
        with self.login(phase2b.EXECUTOR):
            return execute_synthetic_initial_cutover(approval_id=self.approval_id, execution_id=self.execution_id)

    def state(self):
        return {
            "workspace": operating_context(self.brand.pk).metadata(),
            "datasets": dict(CommercialDataset.objects.filter(brand=self.brand).values_list("pk", "status")),
            "active_customers": list(authorized_customers(self.admin).order_by("pk").values_list("pk", flat=True)),
            "customer_ownership": dict(Customer.objects.filter(company=self.brand).values_list("pk", "dataset_id")),
            "order_ownership": dict(Order.objects.filter(customer__company=self.brand).values_list("pk", "dataset_id")),
            "invoice_ownership": dict(DispatchInvoice.objects.filter(customer__company=self.brand).values_list("pk", "dataset_id")),
            "connection_ownership": dict(TallyCompanyConnection.objects.filter(company=self.brand).values_list("pk", "dataset_id")),
            "stock": ItemVariantSize.objects.get(pk=self.stock.pk).stock,
            "agent_ids": list(Agent.objects.filter(user__brand=self.brand).order_by("pk").values_list("pk", flat=True)),
            "agent_item_assignment_ids": list(AgentItem.objects.filter(agent__user__brand=self.brand)
                                              .order_by("pk").values_list("pk", flat=True)),
            "invoice_snapshot_sha256": canonical_digest(DispatchInvoice.objects.get(pk=self.invoice.pk).approved_tally_snapshot),
        }

    def test_atomic_same_company_cutover_preserves_customer_identity(self):
        before = self.state()
        ticket = issue_ticket(self.admin)
        connector = TallyAgent.objects.get(connection=self.accounting)
        token = connector.issue_token()
        connector.save()
        connector_client = APIClient()
        connector_client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}",
                                     HTTP_X_STOCKFLOW_COMMERCIAL_PROTOCOL="2",
                                     HTTP_X_STOCKFLOW_WORKSPACE=f"{self.brand.pk}:legacy")
        self.assertEqual(before["active_customers"], [self.customer.pk])
        self.assertEqual(self.admin_api.get(f"/api/customers/{self.historical.pk}/").status_code, 404)
        self.pause()
        paused = connector_client.get("/api/tally/connector/sync-requests/")
        self.assertEqual(paused.data["code"], "commercial_maintenance")
        started = perf_counter()
        self.approve()
        approved = perf_counter()
        result = self.execute()
        executed = perf_counter()
        self.assertEqual(self.execute(), result)
        after = self.state()
        self.assertEqual(after["active_customers"], before["active_customers"])
        self.assertEqual(after["datasets"], {self.archive.pk: "ARCHIVED", self.dataset.pk: "ACTIVE"})
        self.assertEqual(after["workspace"]["workspace_revision"], 1)
        self.assertEqual(after["workspace"]["dataset_id"], self.dataset.pk)
        self.assertEqual(after["stock"], before["stock"])
        self.assertEqual(after["agent_ids"], before["agent_ids"])
        self.assertEqual(after["agent_item_assignment_ids"], before["agent_item_assignment_ids"])
        self.assertEqual(after["invoice_snapshot_sha256"], before["invoice_snapshot_sha256"])
        self.assertEqual(result["before_preservation_digest"], result["after_preservation_digest"])
        self.assertIsNone(resolve_ticket(ticket))
        self.assertFalse(_eligible_recipient(
            self.admin.pk, {"brand_id": self.brand.pk, "dataset_id": None, "workspace_revision": None},
        ))
        stale = self.admin_api.patch(f"/api/customers/{self.customer.pk}/", {"name": "Stale"}, format="json",
                                     HTTP_X_STOCKFLOW_COMMERCIAL_PROTOCOL="2",
                                     HTTP_X_STOCKFLOW_WORKSPACE=f"{self.brand.pk}:legacy")
        self.assertEqual(stale.data["code"], "workspace_revision_mismatch")
        stale_claim = connector_client.get("/api/tally/connector/sync-requests/")
        self.assertEqual(stale_claim.data["code"], "workspace_revision_mismatch")
        self.assertEqual(self.admin_api.get(f"/api/items/{self.stock.item_variant.item_id}/").status_code, 200)
        print(f"PHASE2C_TIMING review_seconds={approved-started:.3f} execution_seconds={executed-approved:.3f}")
        if os.environ.get("STOCKFLOW_PHASE2C_EXPORT_EXAMPLE") == "1":
            print("PHASE2C_EXAMPLE " + json.dumps({"before": before, "after": after, "audit": result}, sort_keys=True))

    def prepare_mock_tally_destination(self):
        other = TallyCompanyConnection.objects.create(company=self.brand, name="Mock next books", external_id=str(phase2a.OTHER_GUID))
        evidence = self.observe(other, observed=phase2a.OTHER_GUID)
        active = CommercialDataset.objects.create(
            brand=self.brand, name="Mock verified destination", mode="TALLY",
            verified_tally_company_guid=phase2a.OTHER_GUID, tally_identity_verified_at=evidence.observed_at,
        )
        bind_verified_connection(
            tenant=self.brand, connection_id=other.pk, dataset_id=active.pk,
            observation=VerifiedConnectionObservation(
                self.brand.pk, other.pk, evidence.observed_guid, evidence.observed_at,
                "CONNECTOR_XML", evidence.challenge.connector_identifier,
            ),
        )
        group = TallyLedgerGroup.objects.create(company=self.brand, connection=other, external_id="mock-group", name="Mock group")
        ledger = TallyLedger.objects.create(company=self.brand, connection=other, parent_group=group,
                                           external_id="mock-ledger", name="Mock customer")
        agent = Agent.objects.create(user=phase2a.user(self.brand, "cutover-agent", "AGENT"))
        TallyAgentGroupAssignment.objects.create(company=self.brand, group=group, agent=agent)
        fresh = Customer.objects.create(company=self.brand, dataset=active, source="TALLY", tally_ledger=ledger,
                                        name="Mock customer", agent=agent)
        return active, fresh

    def test_preparing_mock_destination_only_appears_at_commit(self):
        active, fresh = self.prepare_mock_tally_destination()
        self.plan.update(active_id=active.pk, archive_ids=[self.archive.pk, self.dataset.pk])
        before = self.state()
        self.assertEqual(self.state()["active_customers"], [self.customer.pk])
        self.pause()
        self.approve()
        audit = self.execute()
        self.assertEqual(self.state()["active_customers"], [fresh.pk])
        self.assertEqual(self.admin_api.get(f"/api/customers/{self.customer.pk}/").status_code, 404)
        self.assertTrue(Order.objects.filter(pk=self.order.pk, dataset=self.dataset).exists())
        self.assertTrue(DispatchInvoice.objects.filter(pk=self.invoice.pk, dataset=self.dataset).exists())
        if os.environ.get("STOCKFLOW_PHASE2D_EXPORT_EXAMPLE") == "1":
            print("PHASE2D_OTHER_COMPANY " + json.dumps({
                "before": before, "after": self.state(), "audit": audit,
            }, sort_keys=True))

    def test_checkpoint_is_tenant_scoped_and_final_rehearsal_fence_stays_conservative(self):
        self.pause()
        with transaction.atomic():
            before = tenant_checkpoint(_manifest_in_snapshot(self.brand.pk))
        self.approve()

        def foreign_write():
            close_old_connections()
            try:
                user = get_user_model().objects.get(pk=self.foreign_admin.pk)
                return admin_client(user).patch(f"/api/customers/{self.foreign_customer.pk}/",
                                                {"name": "Other Brand change"}, format="json").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as pool:
            self.assertEqual(pool.submit(foreign_write).result(timeout=10), 200)
        with transaction.atomic():
            after = tenant_checkpoint(_manifest_in_snapshot(self.brand.pk))
        self.assertEqual(before, after)
        with self.assertRaisesRegex(Exception, "checkpoint changed"):
            self.execute()
        self.check_unchanged()

    def test_distinct_approval_and_rollback_after_managed_marker(self):
        self.pause()
        self.approve()
        with self.login(phase2b.EXECUTOR) as raw, raw.cursor() as cursor:
            args = (str(self.approval_id), str(self.execution_id))
            with self.assertRaisesRegex(Exception, "Approved execution identity"):
                cursor.execute("SELECT phase2b_api.execute(%s::uuid, %s::uuid)", args)
            raw.autocommit = False
            cursor.execute("SELECT phase2b_api.execute_initial_cutover(%s::uuid, %s::uuid)", args)
            self.assertEqual(cursor.fetchone()[0]["current_workspace_revision"], 1)

            def visible_from_another_session():
                close_old_connections()
                try:
                    return operating_context(self.brand.pk).event_scope
                finally:
                    close_old_connections()

            with ThreadPoolExecutor(max_workers=1) as pool:
                self.assertEqual(pool.submit(visible_from_another_session).result(timeout=10), "legacy")
            raw.rollback()
        self.check_unchanged()
        self.brand.refresh_from_db()
        self.assertIsNone(self.brand.first_managed_at)
        self.assertEqual(self.brand.commercial_pause_id, self.operation_id)
        self.assertEqual(self.state()["datasets"], {self.archive.pk: "PREPARING", self.dataset.pk: "PREPARING"})

    def test_independent_inventory_writer_waits_for_disposable_cutover_commit(self):
        other_item = Item.objects.create(brand=self.foreign, name="Unrelated stock", type="gents", price=9)
        other_variant = ItemVariant.objects.create(item=other_item)
        other_stock = ItemVariantSize.objects.create(item_variant=other_variant, size="M", stock=25)
        self.pause()
        self.approve()
        with self.login(phase2b.EXECUTOR) as raw, raw.cursor() as cursor:
            raw.autocommit = False
            cursor.execute("SELECT phase2b_api.execute_initial_cutover(%s::uuid, %s::uuid)",
                           (str(self.approval_id), str(self.execution_id)))
            self.assertEqual(cursor.fetchone()[0]["current_workspace_revision"], 1)

            def stock_write():
                with self.login(phase2b.APP) as other, other.cursor() as query:
                    query.execute("UPDATE public.items_itemvariantsize SET stock = 26 WHERE id = %s", [other_stock.pk])
                    return query.rowcount

            def replay():
                with self.login(phase2b.EXECUTOR) as other, other.cursor() as query:
                    query.execute("SELECT phase2b_api.execute_initial_cutover(%s::uuid, %s::uuid)",
                                  (str(self.approval_id), str(self.execution_id)))
                    return query.fetchone()[0]

            def inventory_event():
                close_old_connections()
                try:
                    return record_change(self.foreign.pk, "inventory", other_stock.pk, "updated").seq
                finally:
                    close_old_connections()

            with ThreadPoolExecutor(max_workers=3) as pool:
                pending = pool.submit(stock_write)
                repeated = pool.submit(replay)
                independent_event = pool.submit(inventory_event)
                try:
                    sleep(0.2)
                    self.assertFalse(pending.done())
                    self.assertFalse(repeated.done())
                    self.assertGreater(independent_event.result(timeout=5), 0)
                    raw.commit()
                    self.assertEqual(pending.result(timeout=10), 1)
                    self.assertEqual(repeated.result(timeout=10)["current_workspace_revision"], 1)
                finally:
                    raw.rollback()
        self.assertEqual(self.state()["stock"], 52)
        self.assertEqual(ItemVariantSize.objects.get(pk=other_stock.pk).stock, 26)

    def test_managed_standalone_keeps_tally_history_archived(self):
        preparation_started = perf_counter()
        self.populate_split_population()
        self.plan.update(active_id=self.archive.pk, archive_ids=[self.dataset.pk])
        self.pause()
        prepared = perf_counter()

        queries = {"inspection": 0, "review": 0, "execution": 0}
        phase = "inspection"

        def count_query(execute, sql, params, many, context):
            queries[phase] += 1
            return execute(sql, params, many, context)

        with connection.execute_wrapper(count_query):
            readiness = inspect_initial_cutover(actor_id=self.admin.pk, brand_id=self.brand.pk, **self.plan)
            planned = perf_counter()
            self.assertFalse(readiness["readiness"]["cutover"])
            phase = "review"
            self.approve()
            reviewed = perf_counter()
            phase = "execution"
            result = self.execute()
        committed = perf_counter()
        self.assertEqual(len(result["assignments"]), 2005)
        self.assertEqual(result["before_preservation_digest"], result["after_preservation_digest"])
        self.assertEqual(self.state()["active_customers"], [self.historical.pk])
        self.assertEqual(operating_context(self.brand.pk).mode, "STANDALONE")
        self.assertTrue(TallyCompanyConnection.objects.filter(pk=self.accounting.pk, dataset=self.dataset).exists())
        self.assertEqual(self.admin_api.get(f"/api/customers/{self.customer.pk}/").status_code, 404)
        self.assertEqual(Order.objects.filter(customer=self.customer, dataset=self.dataset).count(), 1002)
        checked = perf_counter()
        print(f"PHASE2C_SCALE roots=2005 preparation={prepared-preparation_started:.3f} "
              f"inspection={planned-prepared:.3f} review={reviewed-planned:.3f} "
              f"execution={committed-reviewed:.3f} verification={checked-committed:.3f} "
              f"client_queries={queries['inspection']}/{queries['review']}/{queries['execution']}")

    def test_readiness_blocks_unsupported_clients_and_open_orders(self):
        self.pause()
        with transaction.atomic():
            manifest = _manifest_in_snapshot(self.brand.pk)
            with self.assertRaisesRegex(Exception, "UNSUPPORTED_CLIENT_PROTOCOL"):
                plan_initial_cutover(manifest, **{**self.plan, "client_protocol": 1})
        Order.objects.create(customer=self.customer, status="DRAFT")
        with self.assertRaisesRegex(Exception, "requires review"):
            self.vote(phase2b.REVIEWERS[0])
        self.check_unchanged()

    def test_attribution_only_approval_cannot_create_a_visibility_gap_during_pause(self):
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT r.rolname, p.prosecdef, p.proconfig,
                       has_function_privilege('phase2b_app', p.oid, 'EXECUTE'),
                       has_function_privilege('phase2b_executor', p.oid, 'EXECUTE'),
                       has_schema_privilege('phase2b_executor', 'public', 'CREATE'),
                       pg_has_role('phase2b_executor', 'phase2b_reviewer_a', 'MEMBER')
                FROM pg_proc p JOIN pg_namespace n ON n.oid=p.pronamespace
                JOIN pg_roles r ON r.oid=p.proowner
                WHERE n.nspname='phase2b_api' AND p.proname='execute_initial_cutover'
            """)
            owner, definer, config, app_execute, executor_execute, public_create, reviewer_member = cursor.fetchone()
        self.assertEqual((owner, definer, app_execute, executor_execute, public_create, reviewer_member),
                         ("phase2b_core", True, False, True, False, False))
        self.assertIn("search_path=pg_catalog, public, pg_temp", config)
        self.pause()
        for reviewer, outcome in zip(phase2b.REVIEWERS, ("FIRST_REVIEW", "APPROVED")):
            with self.login(reviewer):
                self.assertEqual(review_synthetic_attribution(
                    approval_id=self.approval_id, execution_id=self.execution_id,
                    brand_id=self.brand.pk, executor=phase2b.EXECUTOR, expires_at=self.expiry,
                ), outcome)
        with self.login(phase2b.EXECUTOR):
            with self.assertRaisesRegex(Exception, "Attribution-only execution cannot change a paused Brand"):
                execute_synthetic_attribution(approval_id=self.approval_id, execution_id=self.execution_id)
            with self.assertRaisesRegex(Exception, "Approved execution identity"):
                execute_synthetic_initial_cutover(approval_id=self.approval_id, execution_id=self.execution_id)
        self.check_unchanged()
        self.assertEqual(self.state()["active_customers"], [self.customer.pk])

    def test_cutover_votes_seal_destination_archives_and_operation(self):
        self.pause()
        self.assertEqual(self.vote(phase2b.REVIEWERS[0]), "FIRST_REVIEW")
        valid = self.plan.copy()
        for overrides, reason in (
            ({"operation_id": uuid4()}, "COMMERCIAL_PAUSE_REQUIRED"),
            ({"archive_ids": []}, "INVALID_DATASET_LAYOUT"),
            ({"active_id": self.archive.pk, "archive_ids": [self.dataset.pk]}, "same sealed contract"),
        ):
            self.plan = {**valid, **overrides}
            with self.assertRaisesRegex(Exception, reason):
                self.vote(phase2b.REVIEWERS[1])
        self.plan = valid
        self.assertEqual(self.vote(phase2b.REVIEWERS[1]), "APPROVED")
        self.assertEqual(self.execute()["active_dataset_id"], self.dataset.pk)

    def test_ambiguous_legacy_population_remains_visible_and_blocks_review(self):
        unknown = Customer.objects.create(company=self.brand, name="Uncorroborated standalone customer")
        unanchored = Customer.objects.create(name="Unanchored fixture")
        proposed = inspect_initial_cutover(actor_id=self.admin.pk, brand_id=self.brand.pk, **self.plan)
        blockers = proposed["readiness"]["attribution"]
        self.assertIn({"code": "UNREVIEWED_OWNERSHIP", "record": ["customers.Customer", unknown.pk]}, blockers)
        self.assertFalse(any(row["record"] == ["customers.Customer", unanchored.pk] for row in blockers))
        self.assertEqual(self.admin_api.get(f"/api/customers/{unknown.pk}/").status_code, 200)
        self.pause()
        with self.assertRaisesRegex(Exception, "requires review"):
            self.vote(phase2b.REVIEWERS[0])
        self.assertIsNone(Customer.objects.get(pk=unknown.pk).dataset_id)
        self.assertTrue(Customer.objects.filter(pk=unanchored.pk).exists())
        if os.environ.get("STOCKFLOW_PHASE2D_EXPORT_EXAMPLE") == "1":
            print("PHASE2D_REJECTED " + json.dumps({
                "customer_id": unknown.pk, "unanchored_fixture_retained": True, "dataset_id": None,
                "reason": "UNREVIEWED_OWNERSHIP", "workspace": operating_context(self.brand.pk).metadata(),
            }, sort_keys=True))

    def test_archived_manual_history_and_fresh_destination_are_separate(self):
        # Positive ownership comes from existing guarded standalone
        # assignments. This fixture makes no inference from NULL ownership.
        self.brand = Brand.objects.create(name="Only legacy standalone history")
        self.admin = phase2a.user(self.brand, "standalone-cutover-admin")
        self.admin_api = admin_client(self.admin)
        self.assertFalse(TallyCompanyConnection.objects.filter(company=self.brand).exists())
        self.archive = CommercialDataset.objects.create(brand=self.brand, name="Known standalone", mode="STANDALONE")
        self.historical = Customer.objects.create(company=self.brand, dataset=self.archive, name="Manual customer")
        historical_order = Order.objects.create(customer=self.historical, dataset=self.archive, status="DISPATCHED")
        pending = Order.objects.create(customer=self.historical, dataset=self.archive,
                                       split_from=historical_order, status="PENDING")
        draft = Order.objects.create(customer=self.historical, dataset=self.archive, status="DRAFT")
        historical_invoice = DispatchInvoice.objects.create(
            customer=self.historical, original_order=historical_order, dispatch_order=historical_order,
            dataset=self.archive, invoice_number="MANUAL-VERIFIED-01", sequence=1, dispatched_at=timezone.now(),
            item_snapshot=[{"quantity": 2}], total=20, review_status="APPROVED",
        )
        expected_items = canonical_digest(historical_invoice.item_snapshot)
        self.dataset, fresh = self.prepare_mock_tally_destination()
        self.plan.update(active_id=self.dataset.pk, archive_ids=[self.archive.pk])
        scoped = authorized_customers(self.admin)
        self.assertFalse(scoped.filter(pk=fresh.pk).exists())
        self.pause()
        self.approve()
        audit = self.execute()
        self.assertEqual(audit["assignments"], [])
        self.assertEqual(audit["cutover"]["readiness"]["retained_open_order_ids"], [pending.pk, draft.pk])
        self.assertTrue(authorized_customers(self.admin).filter(pk=fresh.pk).exists())
        archived = verify_archived_history(actor_id=self.admin.pk, brand_id=self.brand.pk, dataset_id=self.archive.pk)
        self.assertEqual(archived["customer_ids"], [self.historical.pk])
        self.assertEqual(archived["order_ids"], [historical_order.pk, pending.pk, draft.pk])
        self.assertEqual(archived["invoice_snapshots"][0]["items_sha256"], expected_items)
        with self.assertRaises(PermissionDenied):
            verify_archived_history(actor_id=self.foreign_admin.pk, brand_id=self.brand.pk, dataset_id=self.archive.pk)
        with self.assertRaises(PermissionDenied):
            verify_archived_history(actor_id=self.admin.pk, brand_id=self.brand.pk, dataset_id=self.dataset.pk)
        for url in (f"/api/customers/{self.historical.pk}/", f"/api/orders/{historical_order.pk}/",
                    f"/api/orders/{historical_order.pk}/invoice/"):
            self.assertEqual(self.admin_api.get(url).status_code, 404, url)
        invoice_url = f"/api/orders/invoices/{historical_invoice.pk}/"
        self.assertEqual(self.admin_api.get(invoice_url).status_code, 403)
        active_connection = TallyCompanyConnection.objects.get(company=self.brand, dataset=self.dataset)
        for url in ("/api/customers/", "/api/customers/?search=Mock", "/api/orders/", "/api/orders/admin-drafts/",
                    f"/api/orders/?customer={fresh.pk}", "/api/orders/?status=PENDING", "/api/orders/?status=PACKED",
                    "/api/dashboard/", "/api/dashboard/analytics/", "/api/tally/ledgers/", "/api/tally/groups/",
                    "/api/tally/outstanding/customers/", "/api/tally/outstanding/agents/",
                    f"/api/tally/master-sync-status/?connection={active_connection.pk}",
                    "/api/tally/invoice-sync/", "/api/tally/ledger-sync/",
                    "/api/sync/snapshot/?entity=customers", "/api/sync/changes/?cursor=0"):
            self.assertEqual(self.admin_api.get(url).status_code, 200, url)
        provenance = {"HTTP_X_STOCKFLOW_COMMERCIAL_PROTOCOL": "2",
                      "HTTP_X_STOCKFLOW_WORKSPACE": f"{self.brand.pk}:dataset:{self.dataset.pk}@1"}
        rejected = self.admin_api.post(f"/api/orders/{historical_order.pk}/dispatch/", {}, format="json", **provenance)
        self.assertEqual(rejected.status_code, 404, rejected.data)
        self.assertEqual(self.admin_api.post(invoice_url, {}, format="json", **provenance).status_code, 403)

    def test_lifecycle_failure_audit_rollback_and_forward_recovery_pause(self):
        self.pause()
        before = self.state()
        self.assertTrue(before["workspace"]["commercial_maintenance"])
        self.approve()
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION phase2b_private.reject_cutover_audit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'Synthetic failure after lifecycle'; END $$;
                CREATE TRIGGER reject_cutover_audit BEFORE INSERT ON phase2b_private.audit
                FOR EACH ROW EXECUTE FUNCTION phase2b_private.reject_cutover_audit();
            """)
        try:
            with self.assertRaisesRegex(Exception, "Synthetic failure after lifecycle"):
                self.execute()
            self.assertEqual(self.state(), before)
            self.assertEqual(Brand.objects.get(pk=self.brand.pk).commercial_pause_id, self.operation_id)
        finally:
            with connection.cursor() as cursor:
                cursor.execute("DROP TRIGGER reject_cutover_audit ON phase2b_private.audit")
                cursor.execute("DROP FUNCTION phase2b_private.reject_cutover_audit()")
        # The failed approval cannot be retried once relevant captured state changes.
        Customer.objects.filter(pk=self.foreign_customer.pk).update(name="Synthetic intervening write")
        with self.assertRaisesRegex(Exception, "checkpoint changed"):
            self.execute()
        self.approval_id, self.execution_id = uuid4(), uuid4()
        self.approve()
        committed = self.execute()
        after = self.state()
        self.assertEqual(committed, self.execute())
        self.assertEqual(after["stock"], before["stock"])
        self.assertEqual(after["invoice_snapshot_sha256"], before["invoice_snapshot_sha256"])
        draft = Order.objects.create(customer=self.customer, dataset=self.dataset, created_by=self.admin,
                                     status="DRAFT", draft_workspace_revision=1)
        # Detect a deliberately wrong post-commit destination observation.
        self.assertNotEqual(after["workspace"]["dataset_id"], self.archive.pk)
        self.operation_id = uuid4()
        self.pause()
        response = self.admin_api.post(f"/api/orders/{draft.pk}/place-order/", {}, format="json")
        self.assertEqual(response.data["code"], "commercial_maintenance")
        self.assertTrue(Order.objects.filter(pk=draft.pk, status="DRAFT", draft_workspace_revision=1).exists())
        self.assertEqual(operating_context(self.brand.pk).revision, 1)
        self.assertEqual(Brand.objects.get(pk=self.brand.pk).commercial_pause_id, self.operation_id)
        if os.environ.get("STOCKFLOW_PHASE2D_EXPORT_EXAMPLE") == "1":
            print("PHASE2D_RECOVERY " + json.dumps({
                "before": before, "after": after, "audit": committed,
                "recovery": {"revision": 1, "draft_id": draft.pk, "draft_retained": True,
                             "fresh_approval_committed": True, "prior_failure_rolled_back": True,
                             "maintenance_code": str(response.data["code"])},
            }, sort_keys=True))


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL migration replay")
class PauseMigrationTests(TransactionTestCase):
    def test_pause_field_migration_roundtrip_preserves_brand_ids(self):
        brand = Brand.objects.create(name="Synthetic migration fixture")
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        previous = {"business": "0008_workspace_guards", "tally": "0041_workspace_provenance"}
        prior = [(app, previous.get(app, name)) for app, name in latest]
        try:
            executor = MigrationExecutor(connection)
            executor.migrate(prior)
            old = executor.loader.project_state(prior).apps.get_model("business", "Brand")
            self.assertEqual(old.objects.get(pk=brand.pk).name, brand.name)
            MigrationExecutor(connection).migrate(latest)
            self.assertIsNone(Brand.objects.get(pk=brand.pk).commercial_pause_id)
        finally:
            MigrationExecutor(connection).migrate(latest)
