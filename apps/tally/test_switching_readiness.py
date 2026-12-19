from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless
from dataclasses import replace
from uuid import uuid4

from django.core.exceptions import PermissionDenied
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.business.datasets import advance_workspace_revision, operating_context
from apps.business.models import Brand, CommercialDataset
from apps.business.test_commercial_relationships import accounting_fixture, bind
from apps.business.test_dataset_operating_context import user
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.orders.models import DispatchInvoice, Order, OrderItem

from .company_observations import consume_challenge, issue_challenge
from .models import (
    TallyAgent, TallyCompanyConnection, TallyConnectorApiKey, TallyCustomerOutstanding, TallyInvoiceSyncJob, TallyLedger,
    TallyLedgerSyncJob, TallyOutstandingSnapshot, TallyStockGroup, TallySyncRun,
)
from .operating_scope import operational_connections
from .switching_readiness import resolve_switch_destination, switching_readiness


class SwitchingReadinessTests(TransactionTestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Lifecycle tenant")
        self.admin = user(self.brand, "lifecycle-admin")
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def readiness(self):
        return switching_readiness(actor_id=self.admin.pk, brand_id=self.brand.pk)

    def test_conflicting_legacy_connections_fail_closed_without_deletion(self):
        first = TallyCompanyConnection.objects.create(company=self.brand, external_id="legacy-one")
        second = TallyCompanyConnection.objects.create(company=self.brand, external_id="legacy-two")
        self.assertFalse(operational_connections(self.brand.pk).exists())
        self.assertIn("AMBIGUOUS_OPERATIONAL_CONNECTION", {item["code"] for item in self.readiness()["identity"]})
        response = self.client.post("/api/tally/registration-keys/", {"external_id": first.external_id}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(TallyCompanyConnection.objects.filter(pk__in=[first.pk, second.pk]).count(), 2)

    def test_paired_or_history_connections_cannot_be_removed(self):
        technical = TallyCompanyConnection.objects.create(company=self.brand, external_id="legacy-one")
        TallyStockGroup.objects.create(company=self.brand, connection=technical, external_id="stock-group", name="Scope")
        response = self.client.delete(f"/api/tally/connections/{technical.pk}/")
        self.assertEqual(response.status_code, 400)
        with self.assertRaisesMessage(IntegrityError, "must be retained"):
            TallyCompanyConnection.objects.filter(pk=technical.pk).delete()
        self.assertTrue(TallyStockGroup.objects.filter(connection=technical).exists())

    def test_pairing_requires_the_registered_identifier_and_preserves_company(self):
        first = self.client.post("/api/tally/registration-keys/", {
            "external_id": "legacy-one", "tally_company_name": "Same label",
        }, format="json")
        self.assertEqual(first.status_code, 201, first.data)
        replacement = self.client.post("/api/tally/registration-keys/", {
            "external_id": "legacy-two", "tally_company_name": "Same label",
        }, format="json")
        self.assertEqual(replacement.status_code, 403)
        connector = APIClient(REMOTE_ADDR="192.0.2.31")
        response = connector.post("/api/tally/agents/register/", {
            "agent_identifier": first.data["agent_identifier"], "registration_key": first.data["registration_key"],
            "tally_company_identifier": "Same label",
        }, format="json")
        self.assertEqual(response.status_code, 400)
        accepted = connector.post("/api/tally/agents/register/", {
            "agent_identifier": first.data["agent_identifier"], "registration_key": first.data["registration_key"],
            "tally_company_identifier": "legacy-one",
        }, format="json")
        self.assertEqual(accepted.status_code, 200)
        self.assertEqual(TallyCompanyConnection.objects.get(company=self.brand).pk, first.data["connection_id"])
        self.assertFalse(CommercialDataset.objects.filter(brand=self.brand).exists())

    def test_work_in_current_workspace_changes_advisory_fingerprint(self):
        customer = Customer.objects.create(company=self.brand, name="Fixture")
        complete = Order.objects.create(customer=customer, status="DISPATCHED")
        DispatchInvoice.objects.create(
            customer=customer, original_order=complete, dispatch_order=complete, invoice_number="SF-FIX-3A",
            sequence=1, dispatched_at=timezone.now(),
        )
        first = self.readiness()
        self.assertTrue(first["eligible"])
        order = Order.objects.create(customer=customer, status="PENDING", split_from=complete)
        blocked = self.readiness()
        self.assertFalse(blocked["eligible"])
        self.assertNotEqual(first["fingerprint"], blocked["fingerprint"])
        self.assertIn({"code": "PENDING_ORDER", "record": ["orders.Order", order.pk]}, blocked["operational"])
        OrderItem.objects.create(order=order, quantity=3, packed_quantity=1)
        Order.objects.filter(pk=order.pk).update(status="PACKED")
        packed = {row["code"] for row in self.readiness()["operational"]}
        self.assertTrue({"PACKED_UNDISPATCHED_ORDER", "PARTIALLY_PACKED_ORDER", "PARTIALLY_DISPATCHED_ORDER"} <= packed)
        draft = Order.objects.create(customer=customer, status="DRAFT")
        self.assertIn("EMPTY_DRAFT_RETAINED", {row["code"] for row in self.readiness()["informational"]})
        OrderItem.objects.create(order=draft, quantity=1, stock_reserved=True)
        self.assertIn("DRAFT_ORDER", {row["code"] for row in self.readiness()["operational"]})
        other = Brand.objects.create(name="Foreign")
        actor = user(other, "foreign-lifecycle")
        foreign_customer = Customer.objects.create(company=other, name="Foreign buyer")
        before = self.readiness()["fingerprint"]
        Order.objects.create(customer=foreign_customer, status="PENDING")
        self.assertEqual(self.readiness()["fingerprint"], before)
        with self.assertRaises(PermissionDenied):
            switching_readiness(actor_id=actor.pk, brand_id=self.brand.pk)

    def test_verified_destination_is_reserved_across_label_and_credential_changes(self):
        guid = uuid4()
        technical = TallyCompanyConnection.objects.create(company=self.brand, external_id=str(guid), name="Same label")
        agent = TallyAgent.objects.create(connection=technical)
        agent.issue_token()
        agent.save()
        challenge = issue_challenge(company=self.brand, connection_id=technical.pk, actor=self.admin)
        no_observation = self.readiness()["fingerprint"]
        consume_challenge(agent, challenge.pk, observed_guid=guid, observed_company="Same label", payload_sha256="a" * 64)
        self.assertNotEqual(no_observation, self.readiness()["fingerprint"])

        def resolve(challenge_id=challenge.pk):
            return resolve_switch_destination(actor_id=self.admin.pk, brand_id=self.brand.pk, challenge_id=challenge_id)

        self.assertEqual(resolve(uuid4())["resolution"], "MISSING_TRUSTED_EVIDENCE")
        self.assertEqual(resolve()["resolution"], "NO_DATASET")
        dataset = CommercialDataset.objects.create(
            brand=self.brand, name="Reserved", mode="TALLY", status="ARCHIVED",
            verified_tally_company_guid=guid, tally_identity_verified_at=timezone.now(),
        )
        technical.name = "Renamed company"
        technical.save(update_fields=["name"])
        agent.issue_token()
        agent.save()
        self.assertEqual(resolve()["dataset_id"], dataset.pk)
        self.assertEqual(resolve()["resolution"], "ARCHIVED")

        replacement = TallyCompanyConnection.objects.create(
            company=self.brand, external_id=f"{{{guid}}}", name=technical.name,
        )
        replacement_agent = TallyAgent.objects.create(connection=replacement)
        replacement_agent.issue_token()
        replacement_agent.save()
        replacement_proof = issue_challenge(company=self.brand, connection_id=replacement.pk, actor=self.admin)
        consume_challenge(replacement_agent, replacement_proof.pk, observed_guid=guid,
                          observed_company=replacement.name, payload_sha256="d" * 64)
        self.assertEqual(resolve(replacement_proof.pk)["dataset_id"], dataset.pk)

        other_guid = uuid4()
        other = TallyCompanyConnection.objects.create(company=self.brand, external_id=str(other_guid), name="Same label")
        other_agent = TallyAgent.objects.create(connection=other)
        other_agent.issue_token()
        other_agent.save()
        distinct = issue_challenge(company=self.brand, connection_id=other.pk, actor=self.admin)
        consume_challenge(other_agent, distinct.pk, observed_guid=other_guid, observed_company="Same label",
                          payload_sha256="b" * 64)
        self.assertEqual(resolve(distinct.pk)["resolution"], "NO_DATASET")
        mismatch = issue_challenge(company=self.brand, connection_id=technical.pk, actor=self.admin)
        consume_challenge(agent, mismatch.pk, observed_guid=other_guid, observed_company=technical.name,
                          payload_sha256="c" * 64)
        self.assertEqual(resolve(mismatch.pk)["resolution"], "CONFLICTING_IDENTITY_EVIDENCE")
        self.assertEqual(resolve()["resolution"], "CONFLICTING_IDENTITY_EVIDENCE")
        dataset.refresh_from_db()
        self.assertEqual(dataset.status, "ARCHIVED")

    def test_balances_are_informational_and_unsettled_accounting_blocks(self):
        technical = TallyCompanyConnection.objects.create(company=self.brand, external_id="legacy-books")
        ledger = TallyLedger.objects.create(company=self.brand, connection=technical, external_id="ledger", name="Buyer")
        customer = Customer.objects.create(company=self.brand, name="Buyer")
        current = TallySyncRun.objects.create(company=self.brand, connection=technical, status="COMPLETED",
                                             source_snapshot_at=timezone.now())
        snapshot = TallyOutstandingSnapshot.objects.create(company=self.brand, connection=technical, sync_run=current,
                                                          snapshot_at=timezone.now(), status="COMPLETE")
        TallyCustomerOutstanding.objects.create(company=self.brand, snapshot=snapshot, ledger=ledger,
                                               signed_balance=71, last_synced_at=timezone.now())
        clear = self.readiness()
        self.assertTrue(clear["eligible"])
        self.assertIn("OUTSTANDING_BALANCE_RECORD", {row["code"] for row in clear["informational"]})
        order = Order.objects.create(customer=customer, status="DISPATCHED")
        invoice = DispatchInvoice.objects.create(
            customer=customer, original_order=order, dispatch_order=order,
            invoice_number="PHASE3A-UNRESOLVED", sequence=1, dispatched_at=timezone.now(),
        )
        job = TallyInvoiceSyncJob.objects.create(
            company=self.brand, connection=technical, customer=customer, order=order, invoice=invoice,
            invoice_number=invoice.invoice_number, idempotency_key="phase3a-job", status="CLAIMED",
        )
        initial = self.readiness()
        TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(claim_expires_at=timezone.now(), attempt_count=1)
        self.assertNotEqual(initial["fingerprint"], self.readiness()["fingerprint"])
        TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(status="NEEDS_REVIEW", voucher_state="OPTIONAL_PENDING")
        TallySyncRun.objects.create(company=self.brand, connection=technical, source_snapshot_at=timezone.now())
        TallyLedgerSyncJob.objects.create(company=self.brand, connection=technical, customer=customer,
                                         customer_name=customer.name, idempotency_key="phase3a-ledger")
        final = self.readiness()
        self.assertFalse(final["eligible"])
        self.assertNotEqual(initial["fingerprint"], final["fingerprint"])
        codes = {row["code"] for row in final["operational"]}
        self.assertTrue({"ACTIVE_MASTER_SYNC", "UNAPPROVED_INVOICE", "UNRESOLVED_INVOICE_JOB",
                         "UNRESOLVED_LEDGER_JOB", "UNKNOWN_VOUCHER_OUTCOME", "OPTIONAL_VOUCHER_REVIEW"} <= codes)


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL writer contention and lifecycle guards")
class LifecycleConcurrencyTests(TransactionTestCase):
    def parallel(self, first, second):
        gate = Barrier(2)

        def execute(operation):
            close_old_connections()
            try:
                gate.wait(timeout=10)
                return operation()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return [future.result(timeout=25) for future in (pool.submit(execute, first), pool.submit(execute, second))]

    def test_competing_registration_keys_create_only_one_company(self):
        brand = Brand.objects.create(name="Concurrent legacy")
        admin = user(brand, "concurrent-lifecycle")

        def register(identifier):
            client = APIClient()
            client.force_authenticate(admin)
            return client.post("/api/tally/registration-keys/", {"external_id": identifier}, format="json").status_code

        self.assertEqual(sorted(self.parallel(lambda: register("first"), lambda: register("second"))), [201, 403])
        self.assertEqual(TallyCompanyConnection.objects.filter(company=brand).count(), 1)

    def test_competing_enable_bound_connections_and_sticky_retirement(self):
        brand = Brand.objects.create(name="Concurrent managed")
        dataset, first, observation = accounting_fixture(brand)
        bind(brand, dataset, first, observation)
        second = TallyCompanyConnection.objects.create(company=brand, external_id=f"{{{observation.guid}}}",
                                                       is_enabled=False)
        agent = TallyAgent.objects.create(connection=second)
        bind(brand, dataset, second, replace(observation, connection_id=second.pk, connector_identifier=agent.identifier))
        TallyCompanyConnection.objects.filter(pk=first.pk).update(is_enabled=False)
        CommercialDataset.objects.filter(pk=dataset.pk).update(status="ACTIVE")
        advance_workspace_revision(tenant=brand, expected_revision=0)

        def enable(pk):
            try:
                with transaction.atomic():
                    TallyCompanyConnection.objects.filter(pk=pk).update(is_enabled=True)
                return "accepted"
            except IntegrityError:
                return "rejected"

        self.assertEqual(sorted(self.parallel(lambda: enable(first.pk), lambda: enable(second.pk))),
                         ["accepted", "rejected"])
        operational = operational_connections(brand.pk).get()
        TallyCompanyConnection.objects.filter(pk=operational.pk).update(status="FAILED")
        self.assertEqual(operating_context(brand.pk).dataset_id, dataset.pk)
        self.assertEqual(operational_connections(brand.pk).get().pk, operational.pk)
        admin = user(brand, "managed-lifecycle")
        old_assessment = switching_readiness(actor_id=admin.pk, brand_id=brand.pk)
        advance_workspace_revision(tenant=brand, expected_revision=1)
        new_assessment = switching_readiness(actor_id=admin.pk, brand_id=brand.pk)
        self.assertNotEqual(old_assessment["fingerprint"], new_assessment["fingerprint"])
        connector = operational.agent
        token = connector.issue_token()
        connector.save()
        key = TallyConnectorApiKey(company=brand, name="Scoped claim fixture")
        raw_key = key.issue_key()
        key.save()
        TallyCompanyConnection.objects.filter(pk=operational.pk).update(is_enabled=False, retired_at=timezone.now())
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyCompanyConnection.objects.filter(pk=operational.pk).update(retired_at=None, is_enabled=True)
        self.assertFalse(operational_connections(brand.pk).exists())
        for secret, expected in ((token, 401), (raw_key, 400)):
            client = APIClient(HTTP_AUTHORIZATION=f"Bearer {secret}")
            response = client.get("/api/tally/connector/invoice-sync/",
                                  {"tally_company_identifier": operational.external_id},
                                  **headers(brand))
            self.assertEqual(response.status_code, expected, response.data)

    def test_lifecycle_migration_roundtrip_preserves_legacy_conflicts(self):
        brand = Brand.objects.create(name="Retained migration fixture")
        first = TallyCompanyConnection.objects.create(company=brand, external_id="first")
        second = TallyCompanyConnection.objects.create(company=brand, external_id="second")
        customer = Customer.objects.create(company=brand, name="Retained")
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        prior = [(app, "0041_workspace_provenance" if app == "tally" else name) for app, name in latest]
        try:
            executor = MigrationExecutor(connection)
            executor.migrate(prior)
            historical = executor.loader.project_state(prior).apps.get_model("tally", "TallyCompanyConnection")
            self.assertEqual(
                list(historical.objects.filter(company_id=brand.pk).order_by("pk").values_list("pk", "is_enabled")),
                [(first.pk, True), (second.pk, True)],
            )
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertEqual(list(TallyCompanyConnection.objects.filter(company=brand).order_by("pk").values_list(
            "pk", "retired_at", "dataset_id", "is_enabled",
        )), [(first.pk, None, None, True), (second.pk, None, None, True)])
        self.assertEqual(Customer.objects.get(pk=customer.pk).name, "Retained")
        self.assertFalse(operational_connections(brand.pk).exists())
