from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agents.models import Agent
from apps.business.models import Brand
from apps.customers.models import Customer
from apps.orders.models import DispatchInvoice, Order
from .models import (
    TallyAgent, TallyCompanyConnection, TallyConnectorApiKey, TallyInvoiceSyncAction,
    TallyInvoiceSyncJob, TallyLedger, TallyLedgerGroup, TallySyncRequest,
)


@override_settings(
    SYNC_REALTIME_ENABLED=False, TALLY_OUTBOUND_WRITES_ENABLED=True,
    TALLY_INVOICE_WRITES_ENABLED=True, TALLY_LEDGER_WRITES_ENABLED=True,
    TALLY_TEST_IMPORT_ENABLED=True, TALLY_OPTIONAL_VOUCHER_ENABLED=True,
)
class PhaseZeroSecurityTests(TransactionTestCase):
    def setUp(self):
        self.brands, self.admins, self.agents, self.customers, self.connections = [], [], [], [], []
        self.connector_tokens = []
        for number in range(2):
            brand = Brand.objects.create(name=f"Fixture {number}")
            admin = get_user_model().objects.create_user(
                f"phase0-admin-{number}", email=f"admin-{number}@example.test", role="ADMIN", brand=brand,
            )
            admin.set_pin("1234")
            admin.save(update_fields=["pin"])
            agent = Agent.objects.create(user=get_user_model().objects.create_user(
                f"phase0-agent-{number}", email=f"agent-{number}@example.test", role="AGENT", brand=brand,
            ))
            customer = Customer.objects.create(company=brand, agent=agent, name=f"Party {number}")
            tally_connection = TallyCompanyConnection.objects.create(
                company=brand, external_id=f"fixture-{number}", name=f"Fixture {number}",
            )
            connector = TallyAgent.objects.create(connection=tally_connection)
            self.connector_tokens.append(connector.issue_token())
            connector.save()
            self.brands.append(brand)
            self.admins.append(admin)
            self.agents.append(agent)
            self.customers.append(customer)
            self.connections.append(tally_connection)
        self.client = APIClient()
        self.client.force_authenticate(self.admins[0])

    def customer_path(self, index):
        return f"/api/customers/{self.customers[index].pk}/"

    def connector_api(self, index):
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.connector_tokens[index]}")
        return client

    def invoice_job(self, index=0, **kwargs):
        brand, tally_connection, customer = self.brands[index], self.connections[index], self.customers[index]
        order = Order.objects.create(customer=customer, agent=self.agents[index], status="DISPATCHED")
        snapshot = {"connection_id": tally_connection.pk, "sync_intent": "REGULAR"}
        invoice = DispatchInvoice.objects.create(
            original_order=order, dispatch_order=order, customer=customer, sequence=1,
            invoice_number=f"PHASE0-{order.pk}", dispatched_at=timezone.now(), review_status="APPROVED",
            approved_tally_snapshot=snapshot,
        )
        return TallyInvoiceSyncJob.objects.create(
            company=brand, connection=tally_connection, order=order, customer=customer, invoice=invoice,
            invoice_number=invoice.invoice_number, invoice_snapshot=snapshot,
            idempotency_key=f"phase0:{invoice.pk}", **{"status": "QUEUED", **kwargs},
        )

    def test_customer_read_write_orders_and_assignment_are_tenant_scoped(self):
        self.assertEqual([row["id"] for row in self.client.get("/api/customers/").data["results"]],
                         [self.customers[0].pk])
        self.assertEqual(self.client.get("/api/customers/", {"search": self.customers[1].name}).data["count"], 0)
        self.assertEqual(self.client.get(self.customer_path(1)).status_code, 404)
        self.assertEqual(self.client.patch(self.customer_path(1), {"name": "Changed"}).status_code, 404)
        self.assertEqual(self.client.delete(self.customer_path(1), {"pin": "1234"}).status_code, 404)
        self.assertEqual(self.client.patch(self.customer_path(0), {"agent": self.agents[1].pk}).status_code, 400)
        self.assertEqual(self.client.patch(self.customer_path(0), {"name": "Updated locally"}).status_code, 200)
        foreign_order = Order.objects.create(customer=self.customers[1], agent=self.agents[1])
        self.assertEqual(self.client.get(f"/api/orders/{foreign_order.pk}/").status_code, 404)

        ambiguous = Customer.objects.create(name="Ambiguous")
        self.assertEqual(self.client.get(f"/api/customers/{ambiguous.pk}/").status_code, 404)
        self.client.force_authenticate(self.agents[0].user)
        self.assertEqual(self.client.get(self.customer_path(0)).status_code, 200)
        self.assertEqual(self.client.get(self.customer_path(1)).status_code, 404)

    def test_standalone_admin_can_assign_own_agents_without_tally(self):
        standalone = Brand.objects.create(name="Standalone fixture")
        admin = get_user_model().objects.create_user(
            "phase0-standalone-admin", email="standalone-admin@example.test", role="ADMIN", brand=standalone,
        )
        agent = Agent.objects.create(user=get_user_model().objects.create_user(
            "phase0-standalone-agent", email="standalone-agent@example.test", role="AGENT", brand=standalone,
        ))
        self.client.force_authenticate(admin)
        response = self.client.post("/api/customers/", {
            "name": "Standalone", "agent": agent.pk, "company": self.brands[1].pk,
        })
        self.assertEqual(response.status_code, 201)
        self.assertEqual(Customer.objects.get(pk=response.data["id"]).company_id, standalone.pk)

    def test_customer_ownership_uses_both_ledger_and_agent_relationships(self):
        direct = Customer.objects.create(company=self.brands[0], name="Unassigned local")
        legacy = Customer.objects.create(agent=self.agents[0], name="Legacy local")
        conflict = Customer.objects.create(company=self.brands[0], agent=self.agents[1], name="Conflict")
        ledger = TallyLedger.objects.create(
            company=self.brands[1], connection=self.connections[1], external_id="outside", name="Outside",
        )
        foreign_link = Customer.objects.create(
            company=self.brands[0], source="TALLY", tally_ledger=ledger, name="Invalid link",
        )
        own_ledger = TallyLedger.objects.create(
            company=self.brands[0], connection=self.connections[0], external_id="inside", name="Inside",
        )
        owned_import = Customer.objects.create(
            company=self.brands[0], source="TALLY", tally_ledger=own_ledger, name="Owned import",
        )
        allowed_ids = {row["id"] for row in self.client.get("/api/customers/").data["results"]}
        self.assertTrue({direct.pk, legacy.pk, owned_import.pk}.issubset(allowed_ids))
        self.assertTrue({conflict.pk, foreign_link.pk}.isdisjoint(allowed_ids))
        for customer in (conflict, foreign_link):
            self.assertEqual(self.client.get(f"/api/customers/{customer.pk}/").status_code, 404)
        colleague = Agent.objects.create(user=get_user_model().objects.create_user(
            "phase0b-colleague", email="colleague@example.test", role="AGENT", brand=self.brands[0],
        ))
        created = self.client.post("/api/orders/", {"customer": legacy.pk, "agent": colleague.pk})
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(Order.objects.get(pk=created.data["id"]).agent_id, colleague.pk)
        scoped_outstanding = self.client.get("/api/tally/outstanding/customers/", {
            "connection": self.connections[1].pk,
        })
        self.assertEqual(scoped_outstanding.status_code, 200)
        self.assertEqual(scoped_outstanding.data["results"], [])

    def test_reclaimed_invoice_rejects_old_and_missing_attempt(self):
        job = self.invoice_job(reconciliation_only=True)
        api = self.connector_api(0)
        claim = "/api/tally/connector/invoice-sync/"
        report = f"{claim}{job.pk}/report/"
        capability = {"supports_invoice_reconciliation": "true"}
        self.assertEqual(api.get(claim, capability).data["job"]["attempt_count"], 1)
        TallyInvoiceSyncJob.objects.filter(pk=job.pk).update(
            claim_expires_at=timezone.now() - timedelta(seconds=1),
        )
        self.assertIsNone(api.get(claim, capability).data["job"])
        self.assertEqual(self.client.post(f"/api/tally/invoice-sync/{job.pk}/retry/", {
            "reconcile_only": True,
        }, format="json").status_code, 200)
        self.assertEqual(api.get(claim, capability).data["job"]["attempt_count"], 2)
        for headers in ({}, {"HTTP_X_TALLY_CLAIM_ATTEMPT": "1"}):
            self.assertEqual(api.post(report, {"status": "FAILED"}, format="json", **headers).status_code, 400)
        job.refresh_from_db()
        self.assertEqual(job.status, "CLAIMED")
        self.assertEqual(api.post(report, {"status": "NEEDS_REVIEW"}, format="json",
                                  HTTP_X_TALLY_CLAIM_ATTEMPT="2").status_code, 200)

    def test_expired_master_request_is_never_reclaimed_under_same_id(self):
        master = "/api/tally/connector/sync-requests/"
        self.client.post("/api/tally/sync-requests/", {"connection": self.connections[0].pk})
        api = self.connector_api(0)
        old = api.get(master).data["request"]["id"]
        TallySyncRequest.objects.filter(pk=old).update(claim_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertIsNone(api.get(master).data["request"])
        self.assertEqual(api.post(f"{master}{old}/report/", {"status": "COMPLETED"}).status_code, 400)
        new = self.client.post("/api/tally/sync-requests/", {"connection": self.connections[0].pk}).data["id"]
        self.assertNotEqual(new, old)
        self.assertEqual(api.get(master).data["request"]["id"], new)
        self.assertEqual(TallySyncRequest.objects.get(pk=old).status, "FAILED")
        self.assertEqual(TallySyncRequest.objects.get(pk=new).status, "CLAIMED")

    def test_bulk_import_requires_admin_and_rejects_mixed_ownership_atomically(self):
        endpoint = "/api/customers/bulk-import/"
        valid = {"name": "Imported", "agent": self.agents[0].user.username, "company": self.brands[1].pk}
        body = {"customers": [valid]}
        self.assertIn(APIClient().post(endpoint, body, format="json").status_code, (401, 403))
        agent_only = APIClient()
        agent_only.force_authenticate(self.agents[0].user)
        self.assertEqual(agent_only.post(endpoint, body, format="json").status_code, 403)
        mixed = {"customers": [valid, {"name": "Foreign", "agent": self.agents[1].user.username}]}
        self.assertEqual(self.client.post(endpoint, mixed, format="json").status_code, 400)
        self.assertFalse(Customer.objects.filter(name="Imported").exists())
        self.assertEqual(self.client.post(endpoint, body, format="json").status_code, 201)
        self.assertEqual(Customer.objects.get(name="Imported").company_id, self.brands[0].pk)

    def test_admin_and_connector_authorization_and_revocation(self):
        foreign_group = TallyLedgerGroup.objects.create(
            company=self.brands[1], connection=self.connections[1], external_id="g1", name="Group",
        )
        self.assertEqual(self.client.get(f"/api/tally/groups/{foreign_group.pk}/").status_code, 404)
        self.assertIn(self.client.post("/api/tally/assignments/", {
            "agent": self.agents[0].pk, "group": foreign_group.pk,
        }).status_code, (403, 404))
        self.assertEqual(self.client.patch(f"/api/tally/connections/{self.connections[1].pk}/", {}).status_code, 404)
        foreign_job = self.invoice_job(1, reconciliation_only=True)
        connector = self.connector_api(0)
        claim = "/api/tally/connector/invoice-sync/"
        self.assertEqual(connector.get(claim, {"tally_company_identifier": self.connections[1].external_id}).status_code, 400)
        self.assertIsNone(connector.get(claim, {"supports_invoice_reconciliation": "true"}).data["job"])
        self.assertEqual(connector.post(f"{claim}{foreign_job.pk}/report/", {"status": "FAILED"}).status_code, 404)
        connector_record = self.connections[0].agent
        connector_record.revoke()
        connector_record.save()
        self.assertEqual(connector.get(claim).status_code, 401)

    def test_legacy_and_test_creates_held_without_touching_snapshots(self):
        regular = self.invoice_job()
        optional_test = self.invoice_job(job_type="TEST_IMPORT", sync_intent="OPTIONAL")
        connector = self.connector_api(0)
        claim = "/api/tally/connector/invoice-sync/"
        self.assertIsNone(connector.get(claim, {"supports_invoice_reconciliation": "true"}).data["job"])
        self.assertEqual(self.client.post("/api/tally/invoice-sync/", {"invoice": regular.invoice_id}).status_code, 400)
        self.assertEqual(self.client.post(
            f"/api/tally/invoice-sync/{regular.invoice_id}/test-import/", {"confirmation": True},
        ).status_code, 400)
        for job in (regular, optional_test):
            snapshot = job.invoice.approved_tally_snapshot.copy()
            job.refresh_from_db()
            self.assertEqual(job.status, "QUEUED")
            self.assertEqual(job.invoice.approved_tally_snapshot, snapshot)

    def test_reconcile_serializes_concurrent_requests_and_reports_are_safe(self):
        if connection.vendor != "postgresql":
            self.skipTest("PostgreSQL row locks required")
        job = self.invoice_job(status="NEEDS_REVIEW", job_type="TEST_IMPORT")
        path = f"/api/tally/invoice-sync/{job.pk}/reconcile/"
        barrier = Barrier(2)

        def reconcile():
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(self.admins[0])
                barrier.wait(10)
                return client.post(path, {"request_readback": True}, format="json").status_code
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = [pool.submit(reconcile) for _ in range(2)]
            self.assertEqual([future.result(15) for future in results], [200, 200])
        self.assertEqual(TallyInvoiceSyncAction.objects.filter(job=job, action="RECONCILE_REQUESTED").count(), 1)
        claim = "/api/tally/connector/invoice-sync/"
        connector = self.connector_api(0)
        body = connector.get(claim, {"supports_invoice_reconciliation": "true"}).data["job"]
        self.assertEqual(body["id"], job.pk)
        self.assertFalse(body["outbound_writes_enabled"])
        report = f"{claim}{job.pk}/report/"
        different_key = TallyConnectorApiKey(company=self.brands[0])
        key = different_key.issue_key()
        different_key.save()
        other = APIClient()
        other.credentials(HTTP_X_API_KEY=key)
        details = {"status": "NEEDS_REVIEW", "tally_company_identifier": self.connections[0].external_id,
                   "error_message": "synthetic raw XML marker"}
        self.assertEqual(other.post(report, details, format="json").status_code, 403)
        self.assertEqual(connector.post(report, details, format="json").status_code, 200)
        self.assertEqual(connector.post(report, details, format="json").status_code, 200)
        job.refresh_from_db()
        self.assertNotIn("synthetic raw XML marker", job.error_message)
        self.assertEqual(TallyInvoiceSyncAction.objects.filter(job=job, action="CONNECTOR_RESULT").count(), 1)
        self.assertEqual(job.invoice.approved_tally_snapshot["sync_intent"], "REGULAR")

    def test_expired_write_claim_cannot_report_success(self):
        connector = TallyAgent.objects.get(connection=self.connections[0])
        job = self.invoice_job(status="CLAIMED", claimed_by=str(connector.identifier),
                               claim_expires_at=timezone.now() + timedelta(minutes=1))
        api = self.connector_api(0)
        payload = {"status": "SYNCED", "voucher_state": "REGULAR_VERIFIED", "is_optional": False,
                   "tally_voucher_identifier": "fixture-voucher", "tally_voucher_number": "fixture-number"}
        report = f"/api/tally/connector/invoice-sync/{job.pk}/report/"
        self.assertEqual(api.post(report, payload, format="json").status_code, 400)
        job.claim_expires_at = timezone.now() - timedelta(minutes=1)
        job.save(update_fields=["claim_expires_at"])
        self.assertIsNone(api.get("/api/tally/connector/invoice-sync/").data["job"])
        job.refresh_from_db()
        self.assertEqual(job.status, "NEEDS_REVIEW")
        self.assertFalse(job.tally_voucher_identifier)

    def test_failed_reconciliation_audit_rolls_back_job_transition(self):
        job = self.invoice_job(status="NEEDS_REVIEW", job_type="TEST_IMPORT")
        with patch("apps.tally.views.TallyInvoiceSyncAction.objects.create", side_effect=RuntimeError("fixture")):
            response = self.client.post(
                f"/api/tally/invoice-sync/{job.pk}/reconcile/",
                {"request_readback": True},
                format="json",
            )
        self.assertEqual(response.status_code, 500)
        job.refresh_from_db()
        self.assertEqual(job.status, "NEEDS_REVIEW")
        self.assertFalse(job.reconciliation_only)
        self.assertFalse(TallyInvoiceSyncAction.objects.filter(job=job).exists())
