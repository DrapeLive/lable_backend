"""Disposable PostgreSQL + real HTTP checks for cross-job claims and reports."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import LiveServerTestCase, override_settings
from django.utils import timezone

from apps.agents.models import Agent
from apps.business.models import Brand
from apps.customers.models import Customer
from apps.orders.models import DispatchInvoice, Order
from apps.tally.models import TallyAgent, TallyCompanyConnection, TallyInvoiceSyncJob


@override_settings(TALLY_TEST_IMPORT_ENABLED=True, TALLY_TEST_COMPANY_IDENTIFIERS=frozenset({"test-guid"}),
                   SYNC_REALTIME_ENABLED=False,
                   CHANNEL_LAYERS={"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}})
class InvoiceHttpPostgresTests(LiveServerTestCase):
    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("requires PostgreSQL row locks")
        brand = Brand.objects.create(name="TEST DATA", phone="1", email="test@example.com", address_line1="TEST")
        user = get_user_model().objects.create_user(username="test-agent", password="test", brand=brand, role="AGENT")
        agent = Agent.objects.create(user=user, contact="1")
        customer = Customer.objects.create(name="TEST CUSTOMER", contact="2", agent=agent)
        order = Order.objects.create(customer=customer, agent=agent, status="DISPATCHED")
        self.company = TallyCompanyConnection.objects.create(
            company=brand, name="TEST DATA", external_id="test-guid", status="CONNECTED",
            is_test_company=True, verified_company_identifier="test-guid",
        )
        connector = TallyAgent.objects.create(connection=self.company, name="TEST CONNECTOR")
        self.token = connector.issue_token()
        connector.save()
        self.company.test_connector_identifier = str(connector.identifier)
        self.company.save(update_fields=["test_connector_identifier"])
        snapshot = {"connection_id": self.company.pk,
                    "accounting_config": {"voucher_type": "Gst Sale", "sales_ledger": "Local Sale", "voucher_mode": "INVENTORY"},
                    "invoice_date": "2026-11-02", "invoice_number": "EDU-TEST-001", "ledger_name": "TEST CUSTOMER",
                    "grouped_lines": [], "tax_allocations": [], "subtotal": "0", "tax": "0", "total": "0"}
        self.invoice = DispatchInvoice.objects.create(
            original_order=order, dispatch_order=order, customer=customer, invoice_number="EDU-TEST-001",
            sequence=1, dispatched_at=timezone.now(), review_status="APPROVED", approved_tally_snapshot=snapshot,
        )
        for kind in ("STANDARD", "TEST_IMPORT"):
            TallyInvoiceSyncJob.objects.create(
                company=brand, connection=self.company, order=order, customer=customer, invoice=self.invoice,
                invoice_number=self.invoice.invoice_number, invoice_snapshot=snapshot, job_type=kind,
                idempotency_key=f"{kind}:{self.invoice.pk}", status="QUEUED",
                reconciliation_only=kind == "STANDARD",
                test_import_confirmed_at=timezone.now() if kind == "TEST_IMPORT" else None,
            )

    def request(self, method="GET", job_id=None, body=None):
        path = "/api/tally/connector/invoice-sync/"
        if job_id is not None:
            path += f"{job_id}/report/"
        else:
            path += "?supports_invoice_reconciliation=true"
        data = json.dumps(body).encode() if body is not None else None
        req = Request(self.live_server_url + path, data=data, method=method,
                      headers={"Authorization": f"Bearer {self.token}", "Content-Type": "application/json"})
        try:
            with urlopen(req, timeout=10) as response:
                return response.status, json.load(response)
        except HTTPError as response:
            self.fail(f"HTTP {response.code}: {response.read()[:300]!r}")

    def test_simultaneous_claims_and_unknown_outcome_block_second_job(self):
        barrier = threading.Barrier(2)

        def claim():
            barrier.wait(timeout=10)
            return self.request()[1]["job"]

        with ThreadPoolExecutor(max_workers=2) as pool:
            futures = [pool.submit(claim) for _ in range(2)]
            claimed = [future.result(timeout=15) for future in futures]
        self.assertEqual(sum(job is not None for job in claimed), 1)
        first = next(job for job in claimed if job)
        self.assertEqual(first["job_type"], "STANDARD")
        self.assertEqual(self.request()[1]["job"], None)  # fresh HTTP client, same persistent DB
        self.assertEqual(TallyInvoiceSyncJob.objects.filter(status="CLAIMED").count(), 1)
        job = TallyInvoiceSyncJob.objects.get(pk=first["id"])
        job.claim_expires_at = timezone.now() - timedelta(seconds=1)
        job.save(update_fields=["claim_expires_at"])
        self.assertIsNone(self.request()[1]["job"])
        job.refresh_from_db()
        self.assertEqual(job.status, "NEEDS_REVIEW")
        self.assertEqual(job.error_code, "OUTCOME_UNKNOWN")
        self.assertEqual(TallyInvoiceSyncJob.objects.filter(status="QUEUED").count(), 1)

    def test_claimed_state_failure_report_over_http(self):
        job = self.request()[1]["job"]
        self.assertIsNotNone(job)
        body = {"status": "NEEDS_REVIEW", "error_code": "OUTCOME_UNKNOWN",
                "error_message": "TEST DATA: simulated lost response", "tally_company_identifier": "test-guid",
                "tally_voucher_identifier": "", "tally_voucher_number": "", "tally_voucher_date": "",
                "reconciliation_details": None, "is_optional": None, "voucher_state": "",
                "reconciliation_status": "REQUIRED"}
        status, reported = self.request("POST", job["id"], body)
        self.assertEqual(status, 200)
        self.assertEqual(reported["status"], "NEEDS_REVIEW")
        self.assertEqual(reported["error_code"], "OUTCOME_UNKNOWN")
        self.assertEqual(reported["tally_voucher_identifier"], "")
        self.assertIsNone(self.request()[1]["job"])
