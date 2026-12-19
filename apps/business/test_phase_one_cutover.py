import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework.exceptions import ValidationError

from apps.agents.models import Agent
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import DispatchInvoice, Order
from apps.sync.tickets import issue_ticket, resolve_ticket
from apps.tally.company_observations import verified_observation
from apps.tally.customer_workflow import publish_customers
from apps.tally.models import CompanyIdentityEvidence, TallyAgent, TallyCompanyConnection, TallyLedgerSyncJob, TallySyncRun

from .datasets import advance_workspace_revision, operating_context
from .models import Brand, CommercialDataset
from .test_commercial_relationships import accounting_fixture, bind
from . import test_commercial_relationship_migration as relationship_migration
from . import test_dataset_migration as dataset_migration
from .test_dataset_operating_context import user


def connector(tenant, name):
    guid = uuid4()
    company = TallyCompanyConnection.objects.create(company=tenant, name=name, external_id=str(guid))
    agent = TallyAgent.objects.create(connection=company)
    token = agent.issue_token()
    agent.save()
    return company, agent, token, guid


def connector_api(token):
    client = APIClient()
    client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
    return client


def submit(token, challenge, guid, name):
    return connector_api(token).post(
        f"/api/tally/connector/identity-challenges/{challenge}/",
        {"observed_guid": str(guid), "observed_company": name, "payload_sha256": "a" * 64},
        format="json",
    )


def headers(tenant):
    return {
        "HTTP_X_STOCKFLOW_COMMERCIAL_PROTOCOL": "2",
        "HTTP_X_STOCKFLOW_WORKSPACE": f"{tenant.pk}:{operating_context(tenant.pk).event_scope}",
    }


class IdentityChallengeTests(TestCase):
    def setUp(self):
        self.tenant = Brand.objects.create(name="Observation fixture")
        self.admin = user(self.tenant, "observation-admin")
        self.api = APIClient()
        self.api.force_authenticate(self.admin)
        self.company, self.agent, self.token, self.guid = connector(self.tenant, "Observation fixture")
        self.issue_path = f"/api/tally/connections/{self.company.pk}/identity-challenges/"

    def issue(self):
        response = self.api.post(self.issue_path)
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["challenge_id"]

    def test_exact_connection_single_use_and_no_binding(self):
        other = Brand.objects.create(name="Other tenant")
        other_company, _, other_token, _ = connector(other, "Foreign")
        denied = self.api.post(f"/api/tally/connections/{other_company.pk}/identity-challenges/")
        self.assertEqual(denied.status_code, 404)
        challenge = self.issue()
        self.assertEqual(submit(other_token, challenge, self.guid, self.company.name).status_code, 404)
        response = submit(self.token, challenge, self.guid, self.company.name)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(response.data["decision"], "VERIFIED")
        self.assertEqual(submit(self.token, challenge, self.guid, self.company.name).status_code, 404)
        verified_observation(company=self.tenant, connection_id=self.company.pk, challenge_id=challenge)
        self.company.refresh_from_db()
        self.assertIsNone(self.company.dataset_id)
        self.assertFalse(CommercialDataset.objects.exists())

    def test_mismatch_invalid_guid_and_expired_challenge(self):
        current = self.issue()
        self.assertEqual(submit(self.token, current, "bad-guid", self.company.name).status_code, 400)
        self.assertEqual(submit(self.token, current, uuid4(), self.company.name).data["decision"], "MISMATCH")
        expired = self.issue()
        with patch("apps.tally.company_observations.timezone.now", return_value=timezone.now() + timedelta(minutes=4)):
            self.assertEqual(submit(self.token, expired, self.guid, self.company.name).status_code, 404)
        self.assertEqual(CompanyIdentityEvidence.objects.count(), 1)

    def test_rotation_revocation_and_workspace_change(self):
        before = self.issue()
        rotated = self.agent.issue_token()
        self.agent.save()
        self.assertIn(submit(self.token, before, self.guid, self.company.name).status_code, (401, 403))
        self.assertEqual(submit(rotated, before, self.guid, self.company.name).status_code, 404)
        changed = self.issue()
        advance_workspace_revision(tenant=self.tenant, expected_revision=0)
        self.assertEqual(submit(rotated, changed, self.guid, self.company.name).status_code, 404)
        self.agent.revoked_at = timezone.now()
        self.agent.save(update_fields=["revoked_at"])
        self.assertIn(submit(rotated, changed, self.guid, self.company.name).status_code, (401, 403))
        self.assertFalse(CompanyIdentityEvidence.objects.exists())


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL workspace guards")
class WorkspaceFenceTests(TestCase):
    def setUp(self):
        self.tenant = Brand.objects.create(name="Managed fixture")
        self.admin = user(self.tenant, "managed-admin")
        self.agent = Agent.objects.create(user=user(self.tenant, "managed-agent", "AGENT"))
        self.api = APIClient()
        self.api.force_authenticate(self.admin)

    def test_managed_stamp_cannot_revert_and_closed_workspace_keeps_inventory(self):
        legacy = Customer.objects.create(company=self.tenant, name="Legacy", agent=self.agent)
        item = Item.objects.create(brand=self.tenant, name="Permanent", price=25, type="gents")
        self.assertEqual(self.api.get(f"/api/customers/{legacy.pk}/").status_code, 200)
        advance_workspace_revision(tenant=self.tenant, expected_revision=0)
        context = operating_context(self.tenant.pk)
        self.assertEqual(context.event_scope, "closed@1")
        self.assertEqual(self.api.get(f"/api/customers/{legacy.pk}/").status_code, 404)
        self.assertEqual(self.api.get(f"/api/items/{item.pk}/").status_code, 200)
        for values in ({"first_managed_at": None}, {"workspace_revision": 0}, {"first_managed_at": timezone.now()}):
            with self.assertRaises(IntegrityError), transaction.atomic():
                Brand.objects.filter(pk=self.tenant.pk).update(**values)

    def test_same_dataset_rejects_stale_requests_drafts_and_tickets(self):
        dataset = CommercialDataset.objects.create(brand=self.tenant, name="Active fixture", mode="STANDALONE", status="ACTIVE")
        advance_workspace_revision(tenant=self.tenant, expected_revision=0)
        captured = headers(self.tenant)
        customer = Customer.objects.create(company=self.tenant, dataset=dataset, name="Active customer", agent=self.agent)
        url = f"/api/customers/{customer.pk}/"
        missing = self.api.patch(url, {"name": "Invalid"}, format="json")
        self.assertEqual(missing.data["code"], "commercial_protocol_required")
        updated = self.api.patch(url, {"name": "Valid"}, format="json", **captured)
        self.assertEqual(updated.status_code, 200, updated.data)
        draft = Order.objects.create(customer=customer, agent=self.agent, dataset=dataset, status="DRAFT", draft_workspace_revision=1)
        item = Item.objects.create(brand=self.tenant, name="Permanent", price=25, type="gents")
        variant = ItemVariant.objects.create(item=item)
        stock = ItemVariantSize.objects.create(item_variant=variant, size="S", stock=13)
        ticket = issue_ticket(self.admin)
        self.assertEqual(resolve_ticket(ticket), self.admin)
        advance_workspace_revision(tenant=self.tenant, expected_revision=1)
        stale = self.api.patch(url, {"name": "Stale"}, format="json", **captured)
        self.assertEqual(stale.data["code"], "workspace_revision_mismatch")
        self.assertEqual(stale.data["current_workspace"]["dataset_id"], dataset.pk)
        self.assertIsNone(resolve_ticket(ticket))
        rejected = self.api.post(f"/api/orders/{draft.pk}/place-order/", {}, format="json", **headers(self.tenant))
        self.assertIn(rejected.status_code, (404, 409))
        self.assertEqual(Order.objects.get(pk=draft.pk).status, "DRAFT")
        self.assertEqual(ItemVariantSize.objects.get(pk=stock.pk).stock, 13)
        self.assertFalse(DispatchInvoice.objects.exists())
        self.assertEqual(Customer.objects.get(pk=customer.pk).name, "Valid")

    def test_current_connector_cannot_finish_earlier_work(self):
        dataset, company, observation = accounting_fixture(self.tenant)
        bind(self.tenant, dataset, company, observation)
        dataset.status = "ACTIVE"
        dataset.save(update_fields=["status"])
        advance_workspace_revision(tenant=self.tenant, expected_revision=0)
        captured = headers(self.tenant)
        agent = TallyAgent.objects.get(connection=company)
        token = agent.issue_token()
        agent.save()
        customer = Customer.objects.create(company=self.tenant, dataset=dataset, agent=self.agent, name="Accounting buyer")
        run = TallySyncRun.objects.create(company=self.tenant, connection=company, agent=agent,
                                         workspace_revision=1, source_snapshot_at=timezone.now())
        job = TallyLedgerSyncJob.objects.create(company=self.tenant, connection=company, customer=customer,
                                               workspace_revision=1, status="CLAIMED", customer_name=customer.name,
                                               idempotency_key="fixture-job")
        advance_workspace_revision(tenant=self.tenant, expected_revision=1)
        route = f"/api/tally/connector/ledger-sync/{job.pk}/report/"
        client = connector_api(token)
        body = {"status": "FAILED", "tally_company_identifier": company.external_id}
        self.assertEqual(client.post(route, body, format="json", **captured).status_code, 409)
        response = client.post(route, body, format="json", **headers(self.tenant))
        self.assertEqual(response.status_code, 404, response.data)
        with self.assertRaises(ValidationError):
            publish_customers(run)
        job.refresh_from_db()
        self.assertEqual(job.status, "CLAIMED")
        self.assertEqual(job.workspace_revision, 1)
        self.assertEqual(Customer.objects.get(pk=customer.pk).name, "Accounting buyer")


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL concurrency and migration replay")
class WorkspacePostgresTests(TransactionTestCase):
    LegacyFixture = dataset_migration.CommercialDatasetMigrationTests
    migrate_and_state = LegacyFixture.migrate_and_state
    preserved_rows = LegacyFixture.preserved_rows
    preservation_manifest = LegacyFixture.preservation_manifest

    def test_concurrent_challenge_consumption(self):
        tenant = Brand.objects.create(name="Concurrent fixture")
        admin = user(tenant, "concurrent-observer")
        company, _, token, guid = connector(tenant, "Concurrent fixture")
        admin_api = APIClient()
        admin_api.force_authenticate(admin)
        issued = admin_api.post(f"/api/tally/connections/{company.pk}/identity-challenges/")
        self.assertEqual(issued.status_code, 201, issued.data)
        barrier = Barrier(2)

        def consume():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return submit(token, issued.data["challenge_id"], guid, company.name).status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            statuses = [job.result(timeout=20) for job in (pool.submit(consume), pool.submit(consume))]
        self.assertEqual(sorted(statuses), [201, 404])
        self.assertEqual(CompanyIdentityEvidence.objects.count(), 1)

    def test_phase_one_e_forwards_reverses_and_preserves_business_rows(self):
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        prior = {"business": "0006_accounting_projection_guards", "tally": "0040_commercial_dataset",
                 "orders": "0024_commercial_dataset", "sync": "0002_commercial_event_scope"}
        previous = [(app, prior.get(app, name)) for app, name in latest]

        def snapshot(apps):
            rows = relationship_migration.CommercialRelationshipMigrationTests.snapshot(self, apps)
            for app, models in relationship_migration.ROOTS.items():
                for name in models:
                    rows[f"{app}.{name}.ownership"] = list(
                        apps.get_model(app, name).objects.order_by("pk").values("pk", "dataset_id")
                    )
            for key in ("tally.TallyInvoiceSyncJob", "tally.TallyLedgerSyncJob", "tally.TallySyncRun"):
                for row in rows[key]:
                    row.pop("workspace_revision", None)
            rows["sync.SyncChange"] = list(apps.get_model("sync", "SyncChange").objects.order_by("pk").values())
            return rows

        try:
            old = self.migrate_and_state(previous)
            admin_id, customer_id, order_id, _ = self.LegacyFixture.seed_previous_schema(old)
            original = old.get_model("orders", "Order").objects.get(pk=order_id)
            original._meta.model.objects.create(customer_id=customer_id, split_from=original,
                                               agent_id=original.agent_id, created_by_id=admin_id, status="PENDING")
            datasets = old.get_model("business", "CommercialDataset")
            datasets.objects.create(brand_id=original.customer.company_id, name="Active standalone", mode="STANDALONE", status="ACTIVE")
            old_connection = old.get_model("tally", "TallyCompanyConnection").objects.get()
            datasets.objects.create(brand_id=old_connection.company_id, name="Accounting history", mode="STANDALONE", status="ARCHIVED")
            old.get_model("sync", "SyncChange").objects.create(
                company_id=original.customer.company_id, seq=1, entity="order", entity_id=str(order_id), action="updated", version=1,
            )
            before = snapshot(old)
            after = self.migrate_and_state(latest)
            self.assertEqual(snapshot(after), before)
            self.assertEqual(set(after.get_model("business", "Brand").objects.values_list("first_managed_at", "workspace_revision")), {(None, 0)})
            self.assertFalse(after.get_model("tally", "CompanyIdentityEvidence").objects.exists())
            managed = Brand.objects.get(pk=original.customer.company_id)
            advance_workspace_revision(tenant=managed, expected_revision=0)
            self.assertEqual(operating_context(managed.pk).revision, 1)
            self.assertEqual(snapshot(after), before)
            self.assertEqual(snapshot(self.migrate_and_state(previous)), before)
            reapplied = self.migrate_and_state(latest)
            self.assertEqual(snapshot(reapplied), before)
            self.assertEqual(operating_context(managed.pk).revision, 0)
            print("PHASE1E_REHEARSAL " + json.dumps(self.preservation_manifest(before), sort_keys=True))
        finally:
            self.migrate_and_state(latest)
