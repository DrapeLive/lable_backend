from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone as utc_timezone
from threading import Event
from time import monotonic, sleep
from unittest import mock, skipUnless
from uuid import uuid4
from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from channels.testing import WebsocketCommunicator
from django.test.utils import CaptureQueriesContext

from django.contrib.auth import get_user_model
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agents.models import Agent
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.notification.tasks import _eligible_recipient
from apps.orders.models import DispatchInvoice, Order, OrderItem
from apps.sync.events import event_payload, record_change, tail_cursor
from apps.sync.models import SyncChange
from apps.sync.tickets import issue_ticket
from apps.tally.customer_workflow import publish_customers
from apps.tally.financial_capture import FINANCIAL, PROTOCOL
from apps.tally.models import (
    TallyCustomerOutstanding, TallyLedger, TallyOutstandingSnapshot, TallySyncRun,
    TallyVoucher, TallyVoucherEntry,
)
from apps.tally.services import enqueue_dispatch_invoice

from .datasets import commercial_operation, operating_context
from .models import Brand, CommercialDataset
from .test_commercial_relationships import accounting_fixture, bind

User = get_user_model()


def user(tenant, username, role="ADMIN"):
    return User.objects.create_user(
        username=username, email=f"{username}@example.test", brand=tenant, role=role,
    )


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL commercial roots and guards")
class MixedDatasetTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.tenant = Brand.objects.create(name="Standalone")
        cls.foreign = Brand.objects.create(name="Integrated")
        cls.admin = user(cls.tenant, "local-admin")
        cls.foreign_admin = user(cls.foreign, "tally-admin")
        cls.agent = Agent.objects.create(user=user(cls.tenant, "agent-1", "AGENT"))
        cls.other_agent = Agent.objects.create(user=user(cls.tenant, "agent-2", "AGENT"))
        cls.active = CommercialDataset.objects.create(brand=cls.tenant, name="Active", mode="STANDALONE", status="ACTIVE")
        cls.archived = CommercialDataset.objects.create(brand=cls.tenant, name="Archive", mode="STANDALONE", status="ARCHIVED")
        cls.preparing = CommercialDataset.objects.create(brand=cls.tenant, name="Preparation", mode="STANDALONE")
        cls.item = Item.objects.create(brand=cls.tenant, name="Permanent item", price=50, type="gents")
        cls.variant = ItemVariant.objects.create(item=cls.item)
        cls.stock = ItemVariantSize.objects.create(item_variant=cls.variant, size="S", stock=24)
        cls.active_customer, cls.active_order, cls.active_invoice = cls.sale("Active buyer", cls.active, 2)
        cls.archived_customer, cls.archived_order, cls.archived_invoice = cls.sale("Archived buyer", cls.archived, 30)
        cls.preparing_customer, _, _ = cls.sale("Preparing buyer", cls.preparing, 60)
        cls.legacy_customer, _, _ = cls.sale("Unattributed buyer", None, 90)

    @classmethod
    def sale(cls, name, dataset, quantity):
        customer = Customer.objects.create(name=name, company=cls.tenant, dataset=dataset, agent=cls.agent)
        order = Order.objects.create(
            customer=customer, dataset=dataset, agent=cls.agent, status="DISPATCHED", dispatched_at=timezone.now(),
        )
        OrderItem.objects.create(order=order, item=cls.item, variant=cls.variant, quantity=quantity, item_price=50)
        invoice = DispatchInvoice.objects.create(
            invoice_number=f"TEST-{order.pk}", original_order=order, dispatch_order=order, customer=customer,
            dataset=dataset, sequence=1, dispatched_at=timezone.now(),
        )
        return customer, order, invoice

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def test_agent_customer_count_uses_only_the_active_dataset(self):
        response = self.client.get(f"/api/agents/{self.agent.pk}/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["total_customers"], 1)

    def test_customers_use_server_dataset_for_reads_creates_and_import(self):
        response = self.client.get("/api/customers/", {"dataset": self.archived.pk})
        self.assertEqual([row["id"] for row in response.data["results"]], [self.active_customer.pk])
        for customer in (self.archived_customer, self.preparing_customer, self.legacy_customer):
            self.assertEqual(self.client.get(f"/api/customers/{customer.pk}/").status_code, 404)
            self.assertEqual(self.client.patch(f"/api/customers/{customer.pk}/", {"name": "Forbidden"}).status_code, 404)
        new = self.client.post("/api/customers/", {"name": "Current", "dataset": self.archived.pk}, format="json")
        self.assertEqual(new.status_code, 201, new.data)
        self.assertEqual(Customer.objects.get(pk=new.data["id"]).dataset_id, self.active.pk)
        result = self.client.post("/api/customers/bulk-import/", {"customers": [
            {"name": "Archived buyer", "agent": self.agent.user.username, "dataset": self.archived.pk},
        ]}, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        self.assertTrue(Customer.objects.filter(name="Archived buyer", dataset=self.active).exists())
        self.client.force_authenticate(self.other_agent.user)
        self.assertEqual(self.client.get(f"/api/customers/{self.active_customer.pk}/").status_code, 404)
        self.client.force_authenticate(self.foreign_admin)
        self.assertEqual(self.client.get(f"/api/customers/{self.active_customer.pk}/").status_code, 404)

    def test_orders_invoices_and_stock_reject_archived_ids(self):
        create = {"customer": self.active_customer.pk, "agent": self.other_agent.pk, "dataset": self.archived.pk}
        response = self.client.post("/api/orders/", create, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Order.objects.get(pk=response.data["id"]).dataset_id, self.active.pk)
        create["customer"] = self.archived_customer.pk
        self.assertEqual(self.client.post("/api/orders/", create, format="json").status_code, 400)
        order_url = f"/api/orders/{self.archived_order.pk}/"
        self.assertEqual(self.client.patch(order_url, {"notes": "Forbidden"}).status_code, 404)
        self.assertEqual(self.client.post(order_url + "dispatch/", {"dispatch_type": "full"}).status_code, 404)
        self.assertEqual(self.client.patch(f"/api/orders/order-items/{self.archived_order.items.get().pk}/",
                                           {"packed_quantity": 1}).status_code, 404)
        self.assertEqual(self.client.get(order_url + "invoice/").status_code, 404)
        invoice_url = f"/api/orders/invoices/{self.archived_invoice.pk}/"
        self.assertIn(self.client.get(invoice_url).status_code, (403, 404))
        self.assertIn(self.client.post(invoice_url, {}, format="json").status_code, (403, 404))
        self.assertIsNone(enqueue_dispatch_invoice(self.archived_invoice))
        active_line = self.active_order.items.get()
        archived_line = self.archived_order.items.get()
        url = "/api/items/customer-requirements/"
        requirements = self.client.get(url, {"item_id": active_line.pk})
        self.assertEqual(requirements.status_code, 200)
        self.assertEqual([row["customer_name"] for row in requirements.data["customers"]], ["Active buyer"])
        self.assertEqual(self.client.get(url, {"item_id": archived_line.pk}).status_code, 404)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.stock, 24)

    def test_analytics_and_replay_exclude_historical_population(self):
        with CaptureQueriesContext(connection) as observed:
            dashboard = self.client.get("/api/dashboard/analytics/")
        self.assertEqual(dashboard.status_code, 200, dashboard.data)
        self.assertEqual(dashboard.data["kpis"]["total"], 1)
        self.assertEqual(dashboard.data["kpis"]["total_value"], 100)
        self.sale("Additional active shipment", self.active, 5)
        with CaptureQueriesContext(connection) as additional:
            self.client.get("/api/dashboard/analytics/")
        self.assertEqual(len(observed), len(additional))
        self.assertLess(len(observed), 15)
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.stock, 24)
        for entity, active_id in (("customers", self.active_customer.pk), ("orders", self.active_order.pk)):
            response = self.client.get("/api/sync/snapshot/", {"entity": entity})
            ids = {row["id"] for row in response.data["results"]}
            self.assertIn(active_id, ids)
            self.assertEqual(len(ids), 2)
            self.assertNotIn(self.archived_customer.pk if entity == "customers" else self.archived_order.pk, ids)
        before = tail_cursor(self.tenant.pk)
        record_change(self.tenant.pk, "order", self.archived_order.pk, "updated", dataset_id=self.archived.pk)
        record_change(self.tenant.pk, "financial", 0, "invalidated", dataset_id=self.archived.pk)
        inventory = record_change(self.tenant.pk, "inventory", self.stock.pk, "updated")
        last = record_change(self.tenant.pk, "customer", self.legacy_customer.pk, "updated")
        changes = self.client.get("/api/sync/changes/", {"cursor": before, "limit": 1}).data
        self.assertEqual([row["sequence"] for row in changes["changes"]], [inventory.seq])
        self.assertEqual(changes["next_cursor"], last.seq)
        self.assertFalse(changes["has_more"])
        reset = self.client.get("/api/sync/changes/", {"cursor": last.seq, "workspace": "legacy"}).data
        self.assertTrue(reset["resync_required"])
        SyncChange.objects.filter(pk=last.pk).update(commercial_scope=None)
        self.assertTrue(self.client.get("/api/sync/changes/", {"cursor": before}).data["resync_required"])

    def test_default_analytics_window_includes_shipments_after_local_midnight(self):
        now = datetime(2026, 11, 29, 19, 5, tzinfo=utc_timezone.utc)
        Order.objects.filter(pk__in=[self.active_order.pk, self.archived_order.pk]).update(created_at=now)
        with timezone.override("Asia/Kolkata"), mock.patch("apps.dashboard.views.timezone.now", return_value=now):
            dashboard = self.client.get("/api/dashboard/analytics/")
        self.assertEqual(dashboard.status_code, 200, dashboard.data)
        self.assertEqual(dashboard.data["kpis"]["total"], 1)
        self.assertEqual(dashboard.data["kpis"]["total_value"], 100)

    def test_old_or_unavailable_workspace_cannot_deliver_queued_notices(self):
        def notice(dataset, order):
            return {"brand_id": self.tenant.pk, "dataset_id": dataset.pk, "order_id": order.pk}
        self.assertTrue(_eligible_recipient(self.agent.user_id, notice(self.active, self.active_order)))
        self.assertFalse(_eligible_recipient(self.other_agent.user_id, notice(self.active, self.active_order)))
        self.assertFalse(_eligible_recipient(self.admin.pk, notice(self.archived, self.archived_order)))
        CommercialDataset.objects.filter(pk=self.active.pk).update(status="ARCHIVED")
        self.assertFalse(operating_context(self.tenant.pk).available)
        self.assertFalse(_eligible_recipient(self.admin.pk, notice(self.active, self.active_order)))
        response = self.client.get("/api/customers/")
        self.assertEqual(response.data["results"], [])
        self.assertEqual(self.client.post("/api/customers/", {"name": "Unavailable"}).status_code, 403)

    def test_tally_reads_require_single_scoped_connection_and_clean_nested_links(self):
        tenant = self.foreign
        datasets = [accounting_fixture(tenant) for _ in range(3)]
        for dataset, technical, proof in datasets:
            bind(tenant, dataset, technical, proof)
        live, history, staged = datasets
        CommercialDataset.objects.filter(pk=live[0].pk).update(status="ACTIVE")
        CommercialDataset.objects.filter(pk=history[0].pk).update(status="ARCHIVED")
        ledgers = []
        for index, (dataset, technical, _) in enumerate(datasets, 1):
            ledger = TallyLedger.objects.create(
                company=tenant, connection=technical, external_id=str(uuid4()), name=f"Ledger {index}",
                is_customer=True,
            )
            ledgers.append(ledger)
            customer = None
            if dataset.pk != staged[0].pk:
                customer = Customer.objects.create(company=tenant, dataset=dataset, name=ledger.name, tally_ledger=ledger,
                    source="TALLY", import_status="ACTIVE", tally_synced_at=timezone.now())
                ledger.customer = customer
                ledger.save(update_fields=["customer"])
            run = TallySyncRun.objects.create(
                company=tenant, connection=technical, source_snapshot_at=timezone.now(), status="COMPLETED",
            )
            snapshot = TallyOutstandingSnapshot.objects.create(
                company=tenant, connection=technical, sync_run=run, snapshot_at=timezone.now(), status="COMPLETE",
                reconciliation={"verified": True, FINANCIAL: {"protocol": PROTOCOL,
                    "capture_type": "OUTSTANDING", "dataset_id": dataset.pk}} if customer else {},
            )
            TallyCustomerOutstanding.objects.create(
                company=tenant, snapshot=snapshot, ledger=ledger, customer=customer, receivable_amount=index * 100,
                credit_amount=0, signed_balance=index * 100, currency="INR",
                source_evidence={"balance_type": "DEBIT"}, last_synced_at=timezone.now(),
            )
        run = TallySyncRun.objects.get(connection=staged[1])
        from rest_framework.exceptions import PermissionDenied
        with self.assertRaises(PermissionDenied):
            publish_customers(run)
        self.assertFalse(Customer.objects.filter(dataset=staged[0]).exists())
        voucher = TallyVoucher.objects.create(company=tenant, connection=live[1], external_id="v-1", voucher_date=timezone.now().date())
        TallyVoucherEntry.objects.create(voucher=voucher, ledger=ledgers[0], ledger_name="Allowed", line_index=1, amount=100)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyVoucherEntry.objects.create(
                voucher=voucher, ledger=ledgers[1], ledger_name="Out of scope", line_index=2, amount=100,
            )

        self.client.force_authenticate(self.foreign_admin)
        response = self.client.get("/api/tally/ledgers/")
        self.assertEqual([row["id"] for row in response.data["results"]], [ledgers[0].pk])
        response = self.client.get("/api/tally/outstanding/customers/")
        self.assertEqual(len(response.data["results"]), 1, response.data)
        self.assertEqual(response.data["results"][0]["receivable_amount"], "100.00")
        self.assertEqual(self.client.get(f"/api/tally/ledgers/{ledgers[1].pk}/").status_code, 404)
        response = self.client.get(f"/api/tally/vouchers/{voucher.pk}/")
        self.assertEqual([row["ledger_name"] for row in response.data["entries"]], ["Allowed"])

        duplicate = type(live[1]).objects.create(company=tenant, external_id=live[1].external_id.upper())
        credential = live[1].agent._meta.model.objects.create(connection=duplicate)
        from dataclasses import replace
        bind(tenant, live[0], duplicate, replace(
            live[2], connection_id=duplicate.pk, connector_identifier=credential.identifier,
        ))
        self.assertEqual(self.client.get("/api/tally/ledgers/").data["results"], [])
        self.assertEqual(self.client.get("/api/tally/outstanding/customers/").data["results"], [])


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL workspace locking")
class WorkspaceRaceTests(TransactionTestCase):
    def test_waiting_customer_write_rechecks_workspace_after_archive(self):
        tenant = Brand.objects.create(name="Race")
        actor = user(tenant, "race-admin")
        active = CommercialDataset.objects.create(brand=tenant, name="Current", status="ACTIVE", mode="STANDALONE")
        waiting = Event()
        backend_pids = []

        def write():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(actor)
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    backend_pids.append(cursor.fetchone()[0])
                waiting.set()
                return client.post("/api/customers/", {"name": "Racing customer"}, format="json").status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with commercial_operation(tenant.pk) as context:
                self.assertEqual(context.dataset_id, active.pk)
                result = executor.submit(write)
                self.assertTrue(waiting.wait(5))
                deadline = monotonic() + 4
                with connection.cursor() as cursor:
                    while monotonic() < deadline:
                        cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", backend_pids)
                        if cursor.fetchone()[0]:
                            break
                        sleep(0.025)
                    else:
                        self.fail("The competing request did not wait on the workspace lock.")
                CommercialDataset.objects.filter(pk=active.pk).update(status="ARCHIVED")
            self.assertEqual(result.result(timeout=8), 403)
        self.assertFalse(Customer.objects.filter(company=tenant).exists())

    def test_websocket_delivers_only_current_commercial_audience_and_permanent_events(self):
        from channels.db import database_sync_to_async
        from apps.sync.consumers import CLOSE_STALE
        from config.asgi import application

        tenant = Brand.objects.create(name="Socket tenant")
        actor = user(tenant, "socket-agent", "AGENT")
        agent = Agent.objects.create(user=actor)
        other = Agent.objects.create(user=user(tenant, "other-socket-agent", "AGENT"))
        active = CommercialDataset.objects.create(brand=tenant, name="Live", mode="STANDALONE", status="ACTIVE")
        archived = CommercialDataset.objects.create(brand=tenant, name="Old", mode="STANDALONE", status="ARCHIVED")
        mine = Customer.objects.create(company=tenant, dataset=active, agent=agent, name="Mine")
        theirs = Customer.objects.create(company=tenant, dataset=active, agent=other, name="Theirs")
        old = Customer.objects.create(company=tenant, dataset=archived, agent=agent, name="Old")
        changes = [
            SyncChange.objects.get(entity="customer", entity_id=str(customer.pk))
            for customer in (old, theirs, mine)
        ]
        archived_finance = record_change(tenant.pk, "financial", 0, "invalidated", dataset_id=archived.pk)
        active_finance = record_change(tenant.pk, "financial", 0, "invalidated", dataset_id=active.pk)
        inventory = record_change(tenant.pk, "inventory", 1, "updated")
        ticket = issue_ticket(actor)

        @database_sync_to_async
        def switch():
            with transaction.atomic():
                CommercialDataset.objects.filter(pk=active.pk).update(status="ARCHIVED")
                CommercialDataset.objects.filter(pk=archived.pk).update(status="ACTIVE")
                record_change(tenant.pk, "workspace", tenant.pk, "updated")

        async def receive():
            socket = WebsocketCommunicator(application, f"/ws/v1/sync/?ticket={ticket}")
            self.assertTrue((await socket.connect())[0])
            self.assertEqual((await socket.receive_json_from())["workspace"], f"dataset:{active.pk}")
            for change in (*changes, archived_finance, active_finance, inventory):
                await get_channel_layer().group_send(f"sync.company.{tenant.pk}", {
                    "type": "sync.event", "commercial_scope": change.commercial_scope, "payload": event_payload(change),
                })
            self.assertEqual((await socket.receive_json_from())["entity_id"], str(mine.pk))
            self.assertEqual((await socket.receive_json_from())["sequence"], active_finance.seq)
            self.assertEqual((await socket.receive_json_from())["entity"], "inventory")
            self.assertTrue(await socket.receive_nothing(timeout=0.15))
            await switch()
            self.assertEqual(await socket.receive_output(), {"type": "websocket.close", "code": CLOSE_STALE})
            await socket.disconnect()

        async_to_sync(receive)()
