import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import perf_counter
from unittest import skipUnless

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import RequestFactory, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.agents.models import Agent, AgentItem
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import DispatchInvoice, Order, OrderItem, OrderLog
from apps.orders.views import tenant_orders
from apps.sync.tickets import issue_ticket, resolve_ticket
from apps.tally.models import TallyCompanyConnection, TallyConnectorApiKey, TallyLedger, TallyLedgerGroup
from apps.tally.operating_scope import operating_context, operational_connections

from . import test_dataset_migration as phase_one_a
from .models import Brand, CommercialDataset
from .test_commercial_relationships import accounting_fixture, bind
from .test_dataset_operating_context import user

User = get_user_model()


class AuthorizationHardeningTests(TestCase):
    def setUp(self):
        self.tenant = Brand.objects.create(name="Current tenant")
        self.foreign = Brand.objects.create(name="Separate tenant")
        self.actor = user(self.tenant, "phase1d-admin")
        self.client = APIClient()

    def test_realtime_ticket_is_rejected_by_rest_and_expires_on_tenant_change(self):
        ticket = issue_ticket(self.actor)
        self.assertEqual(resolve_ticket(ticket).pk, self.actor.pk)
        old = AccessToken.for_user(self.actor)
        old["scope"] = "ws"
        for forbidden in (ticket, str(old)):
            self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {forbidden}")
            self.assertEqual(self.client.get("/api/customers/").status_code, 401)
        User.objects.filter(pk=self.actor.pk).update(brand=self.foreign)
        self.assertIsNone(resolve_ticket(ticket))

    def test_catalog_permissions_scope_agent_source_target_and_variant(self):
        local = Agent.objects.create(user=user(self.tenant, "local-agent", "AGENT"))
        other = Agent.objects.create(user=user(self.foreign, "foreign-agent", "AGENT"))
        item = Item.objects.create(brand=self.foreign, name="Separated stock", type="gents", price=20)
        variant = ItemVariant.objects.create(item=item)
        self.client.force_authenticate(self.actor)
        self.assertEqual(self.client.get(f"/api/agents/{other.pk}/items/").status_code, 404)
        self.assertEqual(self.client.post(f"/api/agents/{local.pk}/items/copy/", {
            "target_agent_id": other.pk,
        }).status_code, 404)
        self.client.post(f"/api/agents/{local.pk}/items/", {"variant_ids": [variant.pk]})
        self.assertFalse(AgentItem.objects.filter(agent=local, variant=variant).exists())
        self.client.force_authenticate(local.user)
        self.assertEqual(self.client.delete(f"/api/agents/{local.pk}/items/").status_code, 403)

    def test_stale_write_marker_rejects_without_creating_customer(self):
        self.client.force_authenticate(self.actor)
        response = self.client.post("/api/customers/", {"name": "Stale form"},
                                    HTTP_X_STOCKFLOW_WORKSPACE=f"{self.foreign.pk}:legacy")
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Customer.objects.filter(name="Stale form").exists())
        response = self.client.post("/api/customers/", {"name": "Fresh form"},
                                    HTTP_X_STOCKFLOW_WORKSPACE=f"{self.tenant.pk}:legacy")
        self.assertEqual(response.status_code, 201)

    def test_staff_user_cannot_manage_credentials_or_change_membership(self):
        self.actor.is_staff = True
        self.actor.save(update_fields=["is_staff"])
        request = RequestFactory().get("/admin/")
        request.user = self.actor
        foreign_user = user(self.foreign, "foreign-admin")
        user_admin = admin.site.get_model_admin(User)
        credential_admin = admin.site.get_model_admin(TallyConnectorApiKey)
        self.assertNotIn(foreign_user, user_admin.get_queryset(request))
        self.assertFalse(user_admin.has_change_permission(request, self.actor))
        self.assertFalse(credential_admin.has_view_permission(request))
        self.assertFalse(credential_admin.has_change_permission(request))

    def test_context_matrix_for_legacy_staging_history_and_disabled_brand(self):
        def current():
            return operating_context(self.tenant.pk)

        self.assertTrue(current().legacy)
        staged = CommercialDataset.objects.create(brand=self.tenant, mode="STANDALONE", name="Staged")
        self.assertTrue(current().legacy)
        old = CommercialDataset.objects.create(brand=self.tenant, mode="STANDALONE", name="Historical", status="ARCHIVED")
        self.assertFalse(current().available)
        staged.status = "ACTIVE"
        staged.save(update_fields=["status"])
        self.assertEqual(current().dataset_id, staged.pk)
        self.assertFalse(operational_connections(self.tenant.pk).exists())
        self.assertIsNotNone(old.pk)
        self.tenant.is_active = False
        self.tenant.save(update_fields=["is_active"])
        self.assertFalse(current().available)


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL guards and independent sessions")
class PostgresHardeningTests(TransactionTestCase):
    def test_guard_rejects_invalid_projection_for_non_owner_dml_role(self):
        tenant = Brand.objects.create(name="Guard fixture")
        a = TallyCompanyConnection.objects.create(company=tenant, external_id="one")
        b = TallyCompanyConnection.objects.create(company=tenant, external_id="two")
        left = TallyLedgerGroup.objects.create(company=tenant, connection=a, external_id="left", name="Left")
        right = TallyLedgerGroup.objects.create(company=tenant, connection=b, external_id="right", name="Right")
        ledger = TallyLedger.objects.create(company=tenant, connection=a, external_id="l", name="Ledger", parent_group=left)
        with transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("CREATE ROLE sf_phase1d_dml NOLOGIN")
            cursor.execute("GRANT SELECT, UPDATE ON ALL TABLES IN SCHEMA public TO sf_phase1d_dml")
            cursor.execute("SET LOCAL ROLE sf_phase1d_dml")
            with self.assertRaises(IntegrityError) as caught, transaction.atomic():
                cursor.execute("UPDATE tally_tallyledger SET parent_group_id=%s WHERE id=%s", [right.pk, ledger.pk])
            self.assertEqual(caught.exception.__cause__.diag.constraint_name, "commercial_dataset_relationship")
            cursor.execute("SELECT parent_group_id FROM tally_tallyledger WHERE id=%s", [ledger.pk])
            self.assertEqual(cursor.fetchone()[0], left.pk)
            transaction.set_rollback(True)

    def test_connection_status_does_not_change_workspace_and_disabled_authority_is_closed(self):
        tenant = Brand.objects.create(name="Connector")
        dataset, technical, proof = accounting_fixture(tenant)
        bind(tenant, dataset, technical, proof)
        CommercialDataset.objects.filter(pk=dataset.pk).update(status="ACTIVE")
        technical.status = "FAILED"
        technical.save(update_fields=["status"])
        self.assertEqual(operating_context(tenant.pk).dataset_id, dataset.pk)
        self.assertEqual(list(operational_connections(tenant.pk).values_list("pk", flat=True)), [technical.pk])
        technical.is_enabled = False
        technical.save(update_fields=["is_enabled"])
        self.assertFalse(operational_connections(tenant.pk).exists())
        self.assertEqual(operating_context(tenant.pk).mode, "TALLY")

    def test_competing_dispatch_produces_one_invoice_and_never_deducts_twice(self):
        tenant = Brand.objects.create(name="Dispatch")
        actor = user(tenant, "dispatch-admin")
        agent = Agent.objects.create(user=user(tenant, "dispatch-agent", "AGENT"))
        dataset = CommercialDataset.objects.create(brand=tenant, mode="STANDALONE", name="Books", status="ACTIVE")
        customer = Customer.objects.create(company=tenant, dataset=dataset, agent=agent, name="Buyer")
        order = Order.objects.create(customer=customer, dataset=dataset, agent=agent, status="PACKED")
        item = Item.objects.create(brand=tenant, name="Reserved stock", type="gents", price=10)
        variant = ItemVariant.objects.create(item=item)
        stock = ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=9)
        OrderItem.objects.create(
            order=order, item=item, variant=variant, quantity=1, packed_quantity=3,
            size_group="M,L,XL", item_type="gents", stock_reserved=True,
        )
        simultaneous = Barrier(2)

        def submit():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(actor)
                simultaneous.wait(timeout=8)
                return client.post(f"/api/orders/{order.pk}/dispatch/", {"dispatch_type": "full"}).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [future.result(timeout=15) for future in (pool.submit(submit), pool.submit(submit))]
        self.assertEqual(sorted(results), [200, 400])
        self.assertEqual(DispatchInvoice.objects.filter(dispatch_order=order).count(), 1)
        self.assertEqual(OrderLog.objects.filter(order=order, action="DISPATCHED").count(), 1)
        stock.refresh_from_db()
        self.assertEqual(stock.stock, 9)

    def test_complete_migration_rehearsal_preserves_pre_phase_one_rows(self):
        helper = phase_one_a.CommercialDatasetMigrationTests
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        predecessors = {
            "business": phase_one_a.PRE_DATASETS,
            "customers": ("customers", "0012_alter_customer_gst_registration_type"),
            "orders": ("orders", "0023_dispatchinvoice_approved_tally_snapshot"),
            "tally": ("tally", "0039_gst_integrity_schema"),
            "sync": ("sync", "0001_initial"),
        }
        previous = [predecessors.get(app, (app, name)) for app, name in latest]

        def move(targets):
            return helper.migrate_and_state(self, targets)

        def rows(apps):
            data = helper.preserved_rows(self, apps)
            data["sync.SyncChange"] = list(apps.get_model("sync", "SyncChange").objects
                .values("id", "company_id", "seq", "entity", "entity_id", "action", "scope", "event_id"))
            return data

        try:
            baseline = move(previous)
            _, customer_id, order_id, _ = helper.seed_previous_schema(baseline)
            customer = baseline.get_model("customers", "Customer").objects.get(pk=customer_id)
            baseline.get_model("sync", "SyncChange").objects.create(
                company_id=customer.company_id, seq=1, entity="order", entity_id=str(order_id),
                action="updated", version=1,
            )
            before = rows(baseline)
            forward = move(latest)
            self.assertEqual(rows(forward), before)
            self.assertIsNone(forward.get_model("sync", "SyncChange").objects.get().commercial_scope)
            self.assertEqual(forward.get_model("business", "CommercialDataset").objects.count(), 0)
            with connection.cursor() as cursor:
                cursor.execute("SELECT tgname, count(*) FROM pg_trigger WHERE tgname IN (%s,%s) "
                               "AND tgenabled='O' GROUP BY tgname", ["sf_dataset_guard", "sf_tally_projection_guard"])
                self.assertEqual(dict(cursor.fetchall()), {"sf_dataset_guard": 31, "sf_tally_projection_guard": 17})
            self.assertEqual(rows(move(previous)), before)
            self.assertEqual(rows(move(latest)), before)
            print("PHASE1D_REHEARSAL " + json.dumps(helper.preservation_manifest(self, before), sort_keys=True))
        finally:
            move(latest)


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL execution plans")
class WorkspacePerformanceTests(TestCase):
    def test_synthetic_operational_query_sample(self):
        tenant = Brand.objects.create(name="Query sample")
        actor = user(tenant, "query-admin")
        agent = Agent.objects.create(user=user(tenant, "query-agent", "AGENT"))
        dataset = CommercialDataset.objects.create(brand=tenant, mode="STANDALONE", name="Active", status="ACTIVE")
        customers = Customer.objects.bulk_create([
            Customer(company=tenant, dataset=dataset, agent=agent, name=f"Sample buyer {n:03}")
            for n in range(128)
        ])
        orders = Order.objects.bulk_create([
            Order(customer=customer, dataset=dataset, agent=agent, status=state)
            for customer in customers for state in ("PENDING", "PACKED", "DISPATCHED")
        ])
        client = APIClient()
        client.force_authenticate(actor)
        paths = [
            "/api/customers/?search=Sample&page_size=10", "/api/orders/?page_size=10",
            "/api/orders/?status=PACKED&page_size=10", "/api/orders/?status=DISPATCHED&page_size=10",
            "/api/dashboard/analytics/", "/api/sync/changes/?cursor=0",
        ]
        metrics = {}
        for path in paths:
            begin = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                response = client.get(path)
            self.assertEqual(response.status_code, 200, path)
            metrics[path] = {"queries": len(queries), "ms": round((perf_counter() - begin) * 1000, 2)}
        plan = json.loads(tenant_orders(actor).order_by("-created_at").explain(format="json", analyze=True))[0]
        tally_tenant = Brand.objects.create(name="Projection query sample")
        tally_actor = user(tally_tenant, "query-tally-admin")
        tally_dataset, technical, proof = accounting_fixture(tally_tenant)
        bind(tally_tenant, tally_dataset, technical, proof)
        CommercialDataset.objects.filter(pk=tally_dataset.pk).update(status="ACTIVE")
        groups = TallyLedgerGroup.objects.bulk_create([
            TallyLedgerGroup(company=tally_tenant, connection=technical, external_id=f"g-{n}", name=f"Group {n}")
            for n in range(32)
        ])
        TallyLedger.objects.bulk_create([
            TallyLedger(company=tally_tenant, connection=technical, external_id=f"l-{n}",
                        name=f"Ledger {n}", parent_group=group)
            for n, group in enumerate(groups * 2)
        ])
        client.force_authenticate(tally_actor)
        for path in ("/api/tally/groups/?page_size=10", "/api/tally/ledgers/?page_size=10",
                     "/api/tally/invoice-sync/", "/api/tally/outstanding/agents/"):
            begin = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                response = client.get(path)
            self.assertEqual(response.status_code, 200, path)
            metrics[path] = {"queries": len(queries), "ms": round((perf_counter() - begin) * 1000, 2)}
        def nodes(node):
            return [node.get("Index Name", node["Node Type"]), *[
                name for subplan in node.get("Plans", []) for name in nodes(subplan)
            ]]
        print("PHASE1D_PERF " + json.dumps({
            "customers": len(customers), "orders": len(orders), "requests": metrics,
            "order_plan_nodes": nodes(plan["Plan"]), "execution_ms": plan["Execution Time"],
        }, sort_keys=True))
