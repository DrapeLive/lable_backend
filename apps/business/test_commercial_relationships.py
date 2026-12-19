from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Event
from time import monotonic, sleep
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.db.models.deletion import ProtectedError
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agents.models import Agent
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant
from apps.orders.models import DispatchInvoice, Order, OrderItem
from apps.tally.dataset_identity import VerifiedConnectionObservation, bind_verified_connection
from apps.tally.models import TallyAgent, TallyCompanyConnection, TallyLedger, TallyManagementAudit, TallySyncRun

from .datasets import VerifiedTallyCompanyIdentity, create_dataset_customer, prepare_tally_dataset
from .models import Brand, CommercialDataset


def accounting_fixture(tenant):
    guid = uuid4()
    now = timezone.now()
    dataset, _ = prepare_tally_dataset(
        tenant=tenant, name="Accounting", identity=VerifiedTallyCompanyIdentity(tenant.pk, guid, now),
    )
    technical = TallyCompanyConnection.objects.create(company=tenant, external_id=str(guid))
    connector = TallyAgent.objects.create(connection=technical)
    observation = VerifiedConnectionObservation(tenant.pk, technical.pk, guid, now, "CONNECTOR_XML", connector.identifier)
    return dataset, technical, observation


def bind(tenant, dataset, technical, observation):
    return bind_verified_connection(
        tenant=tenant, dataset_id=dataset.pk, connection_id=technical.pk, observation=observation,
    )


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL relationship guards")
class CommercialRelationshipTests(TestCase):
    def setUp(self):
        self.tenant = Brand.objects.create(name="Tenant One")
        self.foreign = Brand.objects.create(name="Tenant Two")
        self.dataset = CommercialDataset.objects.create(brand=self.tenant, name="Books A", mode="STANDALONE")
        self.other = CommercialDataset.objects.create(brand=self.tenant, name="Books B", mode="STANDALONE")
        self.admin = get_user_model().objects.create_user(
            username="dataset-admin", email="admin@example.test", brand=self.tenant, role="ADMIN",
        )
        self.agent = self.make_agent(self.tenant, "dataset-agent")
        self.customer = create_dataset_customer(
            tenant=self.tenant, dataset_id=self.dataset.pk, name="Buyer", agent_id=self.agent.pk,
        )

    @staticmethod
    def make_agent(tenant, username):
        user = get_user_model().objects.create_user(
            username=username, email=f"{username}@example.test", brand=tenant, role="AGENT",
        )
        return Agent.objects.create(user=user)

    def rejects(self, operation, reason):
        with self.assertRaises(IntegrityError) as caught, transaction.atomic():
            operation()
        self.assertEqual(caught.exception.__cause__.diag.constraint_name, "commercial_dataset_relationship")
        self.assertIn(reason, str(caught.exception))

    def test_customer_is_scoped_and_existing_null_or_bound_ownership_is_immutable(self):
        self.assertEqual(self.customer.dataset_id, self.dataset.pk)
        with self.assertRaises(CommercialDataset.DoesNotExist):
            create_dataset_customer(tenant=self.foreign, dataset_id=self.dataset.pk, name="Foreign")
        self.rejects(lambda: Customer.objects.create(company=self.foreign, dataset=self.dataset, name="Foreign"),
                     "customer and agent")
        foreign_agent = self.make_agent(self.foreign, "foreign-agent")
        self.rejects(lambda: Customer.objects.filter(pk=self.customer.pk).update(agent=foreign_agent),
                     "customer and agent")
        self.rejects(lambda: Customer.objects.filter(pk=self.customer.pk).update(dataset=self.other), "immutable")
        legacy = Customer.objects.create(company=self.tenant, name="Legacy")
        self.rejects(lambda: Customer.objects.filter(pk=legacy.pk).update(dataset=self.dataset), "immutable")
        self.assertIsNone(Customer.objects.get(pk=legacy.pk).dataset_id)
        self.rejects(
            lambda: CommercialDataset.objects.filter(pk=self.dataset.pk).update(brand=self.foreign), "immutable",
        )
        with self.assertRaises(ProtectedError):
            self.dataset.delete()
        with self.assertRaises(IntegrityError), transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM business_commercialdataset WHERE id = %s", [self.dataset.pk])
                cursor.execute("SET CONSTRAINTS ALL IMMEDIATE")

    def test_connections_and_ledgers_cannot_cross_dataset_in_either_direction(self):
        books, technical, proof = accounting_fixture(self.tenant)
        bind(self.tenant, books, technical, proof)
        foreign_books, other_technical, other_proof = accounting_fixture(self.tenant)
        bind(self.tenant, foreign_books, other_technical, other_proof)
        ledger = TallyLedger.objects.create(
            company=self.tenant, connection=technical, external_id="import-1", name="Buyer ledger",
        )
        buyer = create_dataset_customer(
            tenant=self.tenant, dataset_id=books.pk, name="Accounting buyer", tally_ledger_id=ledger.pk,
        )
        with self.assertRaisesMessage(ValidationError, "same dataset"):
            create_dataset_customer(
                tenant=self.tenant, dataset_id=foreign_books.pk, name="Wrong book", tally_ledger_id=ledger.pk,
            )
        self.rejects(lambda: TallyLedger.objects.filter(pk=ledger.pk).update(customer=self.customer),
                     "reverse customer ledger")
        self.rejects(lambda: TallyLedger.objects.filter(pk=ledger.pk).update(connection=other_technical),
                     "retain its connection")
        self.rejects(lambda: Customer.objects.create(company=self.tenant, name="Null but bound", tally_ledger=ledger),
                     "same dataset")
        self.assertEqual(buyer.tally_ledger_id, ledger.pk)

    def test_order_and_inventory_guards_cover_bulk_writes_and_indirect_moves(self):
        order = Order.objects.create(customer=self.customer, dataset=self.dataset, agent=self.agent)
        self.rejects(lambda: Order.objects.bulk_create([Order(customer=self.customer, dataset=self.other)]),
                     "order and customer")
        self.rejects(lambda: Order.objects.create(customer=self.customer), "order and customer")
        self.rejects(lambda: Order.objects.create(customer=self.customer, dataset=self.dataset, split_from=Order.objects.create(
            customer=Customer.objects.create(company=self.tenant, name="Legacy"),
        )), "parent dataset")
        foreign_agent = self.make_agent(self.foreign, "foreign-order-agent")
        self.rejects(lambda: Order.objects.filter(pk=order.pk).update(agent=foreign_agent), "order agent")
        self.rejects(lambda: get_user_model().objects.filter(pk=self.agent.user_id).update(brand=self.foreign), "immutable")
        foreign_item = Item.objects.create(name="Foreign stock", brand=self.foreign, price=25, type="gents")
        foreign_variant = ItemVariant.objects.create(item=foreign_item)
        self.rejects(lambda: OrderItem.objects.bulk_create([OrderItem(order=order, variant=foreign_variant, quantity=1)]),
                     "inventory owned")
        own_item = Item.objects.create(name="Local stock", brand=self.tenant, price=25, type="gents")
        own_variant = ItemVariant.objects.create(item=own_item)
        line = OrderItem.objects.create(order=order, item=own_item, variant=own_variant, quantity=1)
        self.rejects(lambda: Item.objects.filter(pk=own_item.pk).update(brand=self.foreign), "immutable")
        self.rejects(lambda: ItemVariant.objects.filter(pk=own_variant.pk).update(item=foreign_item), "immutable")
        line.variant = foreign_variant
        self.rejects(lambda: OrderItem.objects.bulk_update([line], ["variant"]), "variant must match")
        self.rejects(lambda: Order.objects.filter(pk=order.pk).update(dataset=None), "immutable")
        other_customer = create_dataset_customer(tenant=self.tenant, dataset_id=self.dataset.pk, name="Replacement")
        self.rejects(lambda: Order.objects.filter(pk=order.pk).update(customer=other_customer), "immutable")

    def test_invoice_checks_all_three_parents_and_freezes_approved_snapshots(self):
        order = Order.objects.create(customer=self.customer, dataset=self.dataset)
        split = Order.objects.create(customer=self.customer, dataset=self.dataset, split_from=order)
        other_buyer = create_dataset_customer(tenant=self.tenant, dataset_id=self.other.pk, name="Different books")
        other_order = Order.objects.create(customer=other_buyer, dataset=self.other)
        fields = dict(original_order=order, dispatch_order=split, customer=self.customer,
                      dataset=self.dataset, invoice_number="DATASET-1", sequence=1, dispatched_at=timezone.now())
        self.rejects(lambda: DispatchInvoice.objects.bulk_create([DispatchInvoice(**{**fields, "dispatch_order": other_order})]),
                     "both orders")
        self.rejects(lambda: DispatchInvoice.objects.create(**{**fields, "customer": other_buyer}), "both orders")
        invoice = DispatchInvoice.objects.create(**fields, item_snapshot=[{"count": 2}])
        DispatchInvoice.objects.filter(pk=invoice.pk).update(
            review_status="APPROVED", approved_tally_snapshot={"frozen": True},
        )
        self.rejects(lambda: DispatchInvoice.objects.filter(pk=invoice.pk).update(approved_tally_snapshot={}), "snapshots")
        self.rejects(lambda: DispatchInvoice.objects.filter(pk=invoice.pk).update(item_snapshot=[]), "snapshots")
        self.rejects(lambda: DispatchInvoice.objects.filter(pk=invoice.pk).update(review_status="NEEDS_CORRECTION"),
                     "snapshots")
        self.rejects(lambda: DispatchInvoice.objects.filter(pk=invoice.pk).update(original_order=split), "immutable")
        self.rejects(lambda: DispatchInvoice.objects.filter(pk=invoice.pk).update(customer=other_buyer), "immutable")
        invoice.refresh_from_db()
        self.assertEqual(invoice.approved_tally_snapshot, {"frozen": True})
        self.assertEqual(invoice.item_snapshot, [{"count": 2}])
        legacy_customer = Customer.objects.create(company=self.tenant, name="Historical buyer")
        legacy_order = Order.objects.create(customer=legacy_customer)
        legacy = DispatchInvoice.objects.create(
            original_order=legacy_order, dispatch_order=legacy_order, customer=legacy_customer,
            invoice_number="LEGACY-FROZEN", sequence=1, dispatched_at=timezone.now(),
            review_status="APPROVED", approved_tally_snapshot={"retained": True},
        )
        self.rejects(lambda: DispatchInvoice.objects.filter(pk=legacy.pk).update(approved_tally_snapshot={}), "snapshots")

    def test_dispatch_and_existing_api_payloads_preserve_bound_ownership(self):
        self.dataset.status = CommercialDataset.Status.ACTIVE
        self.dataset.save(update_fields=["status"])
        client = APIClient()
        client.force_authenticate(self.admin)
        drafted = client.post("/api/orders/", {"customer": self.customer.pk, "agent": self.agent.pk,
                                              "dataset": self.other.pk}, format="json")
        self.assertEqual(drafted.status_code, 201, drafted.data)
        self.assertNotIn("dataset", drafted.data)
        self.assertEqual(Order.objects.get(pk=drafted.data["id"]).dataset_id, self.dataset.pk)
        order = Order.objects.create(customer=self.customer, dataset=self.dataset, agent=self.agent, status="PENDING")
        OrderItem.objects.create(order=order, quantity=2, packed_quantity=1, item_name="Historic line",
                                 item_price=20, stock_reserved=True, size_group="NONE", item_type="gents")
        with patch("apps.notification.utils.send_push_to_user"), patch("apps.notification.utils.send_fcm_to_user"):
            response = client.post(f"/api/orders/{order.pk}/dispatch/", {"dispatch_type": "partial"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        remainder = order.split_orders.get()
        self.assertEqual(remainder.dataset_id, self.dataset.pk)
        self.assertEqual(remainder.items.get().item_name, "Historic line")
        invoice = order.dispatch_invoice
        self.assertEqual(invoice.dataset_id, self.dataset.pk)
        self.assertEqual(invoice.item_snapshot[0]["quantity"], 1)

    def test_connection_binding_requires_fresh_scoped_evidence_and_preserves_history(self):
        books, technical, proof = accounting_fixture(self.tenant)
        foreign_books, foreign_connection, foreign_proof = accounting_fixture(self.foreign)
        with self.assertRaises(TallyCompanyConnection.DoesNotExist):
            bind(self.tenant, books, foreign_connection, replace(foreign_proof, brand_id=self.tenant.pk))
        with self.assertRaises(CommercialDataset.DoesNotExist):
            bind(self.tenant, foreign_books, technical, proof)
        with self.assertRaises(ValidationError):
            bind(self.tenant, self.dataset, technical, proof)
        for invalid in (
            None, {"observed_guid": proof.guid},
            replace(proof, guid=uuid4()), replace(proof, guid=str(proof.guid)),
            replace(proof, observed_at=proof.observed_at - timedelta(hours=1)),
            replace(proof, observed_at=proof.observed_at + timedelta(hours=1)),
            replace(proof, brand_id=self.foreign.pk), replace(proof, connector_identifier=foreign_proof.connector_identifier),
            replace(proof, source="DISPLAY_NAME"), replace(proof, connection_id=foreign_connection.pk),
        ):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                bind(self.tenant, books, technical, invalid)
        self.rejects(lambda: TallyCompanyConnection.objects.filter(pk=technical.pk).update(external_id="A display name"),
                     "identity of an established connection")
        alias = TallyCompanyConnection.objects.create(company=self.tenant, external_id="A display name")
        alias_agent = TallyAgent.objects.create(connection=alias)
        with self.assertRaisesMessage(ValidationError, "by GUID"):
            bind(self.tenant, books, alias, replace(proof, connection_id=alias.pk, connector_identifier=alias_agent.identifier))
        TallyAgent.objects.filter(connection=technical).update(is_active=False)
        with self.assertRaisesMessage(ValidationError, "active connector"):
            bind(self.tenant, books, technical, proof)
        TallyAgent.objects.filter(connection=technical).update(is_active=True)
        self.rejects(lambda: TallyCompanyConnection.objects.filter(pk=technical.pk).update(dataset=books), "connector evidence")
        retained = bind(self.tenant, books, technical, proof)
        self.assertEqual(bind(self.tenant, books, technical, proof).pk, retained.pk)
        self.assertEqual(retained.dataset_verification_connector, proof.connector_identifier)
        self.assertEqual(CommercialDataset.objects.get(pk=books.pk).status, "PREPARING")
        audit = TallyManagementAudit.objects.create(
            company=self.tenant, connection=technical, action="ACCOUNTING_VALIDATED",
        )
        def delete_connection():
            with connection.cursor() as cursor:
                cursor.execute("DELETE FROM tally_tallycompanyconnection WHERE id = %s", [technical.pk])

        self.rejects(delete_connection, "must be retained")
        self.assertTrue(TallyManagementAudit.objects.filter(pk=audit.pk).exists())
        self.rejects(lambda: TallyCompanyConnection.objects.filter(pk=technical.pk).update(dataset=None), "immutable")
        self.rejects(lambda: TallyCompanyConnection.objects.filter(pk=technical.pk).update(dataset=foreign_books), "immutable")

    def test_initial_binding_cannot_implicitly_attribute_history(self):
        books, technical, proof = accounting_fixture(self.tenant)
        run = TallySyncRun.objects.create(
            company=self.tenant, connection=technical, source_snapshot_at=timezone.now(),
        )
        with self.assertRaisesMessage(ValidationError, "retained accounting history"):
            bind(self.tenant, books, technical, proof)
        technical.refresh_from_db()
        self.assertIsNone(technical.dataset_id)
        self.assertTrue(TallySyncRun.objects.filter(pk=run.pk).exists())


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL relationship locking")
class CommercialRelationshipConcurrencyTests(TransactionTestCase):
    def race_parent_change(self, insert, change):
        ready, competing = Event(), Event()
        backend_pids = []

        def establish():
            close_old_connections()
            try:
                with transaction.atomic():
                    insert()
                    ready.set()
                    if not competing.wait(8):
                        raise TimeoutError("competing write did not start")
                    deadline = monotonic() + 5
                    with connection.cursor() as cursor:
                        while monotonic() < deadline:
                            cursor.execute("SELECT pg_backend_pid() = ANY(pg_blocking_pids(%s))", backend_pids)
                            if cursor.fetchone()[0]:
                                break
                            sleep(0.02)
                        else:
                            raise TimeoutError("the competing write did not wait for the relationship lock")
            finally:
                connections.close_all()

        def alter():
            close_old_connections()
            try:
                if not ready.wait(8):
                    raise TimeoutError("relationship did not establish")
                with transaction.atomic(), connection.cursor() as cursor:
                    cursor.execute("SET LOCAL lock_timeout = '8s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    backend_pids.append(cursor.fetchone()[0])
                    competing.set()
                    change()
            except IntegrityError as exc:
                return exc.__cause__.diag.constraint_name
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            left, right = pool.submit(establish), pool.submit(alter)
            left.result(timeout=12)
            self.assertEqual(right.result(timeout=12), "commercial_dataset_relationship")

    def test_concurrent_customer_write_and_agent_transfer(self):
        tenant = Brand.objects.create(name="Owning tenant")
        foreign = Brand.objects.create(name="Foreign tenant")
        dataset = CommercialDataset.objects.create(brand=tenant, name="Books", mode="STANDALONE")
        agent = CommercialRelationshipTests.make_agent(tenant, "concurrent-agent")
        self.race_parent_change(
            lambda: create_dataset_customer(tenant=tenant, dataset_id=dataset.pk, name="Protected", agent_id=agent.pk),
            lambda: get_user_model().objects.filter(pk=agent.user_id).update(brand=foreign),
        )
        self.assertEqual(get_user_model().objects.get(pk=agent.user_id).brand_id, tenant.pk)
        self.assertEqual(Customer.objects.get(dataset=dataset).agent_id, agent.pk)

    def test_concurrent_accounting_history_and_first_binding(self):
        tenant = Brand.objects.create(name="Concurrent accounting")
        dataset, technical, proof = accounting_fixture(tenant)
        self.race_parent_change(
            lambda: TallyLedger.objects.create(company=tenant, connection=technical, external_id="first", name="First"),
            lambda: TallyCompanyConnection.objects.filter(pk=technical.pk).update(
                dataset=dataset, dataset_observed_guid=proof.guid, dataset_verified_at=proof.observed_at,
                dataset_verification_connector=proof.connector_identifier, dataset_verification_source=proof.source,
            ),
        )
        technical.refresh_from_db()
        self.assertIsNone(technical.dataset_id)
        self.assertEqual(technical.ledgers.count(), 1)
