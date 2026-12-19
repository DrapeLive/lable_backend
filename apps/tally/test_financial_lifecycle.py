import json
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, timedelta
from time import perf_counter
from unittest import mock, skipUnless
from uuid import UUID, uuid4

from django.core.exceptions import ValidationError
from django.db import close_old_connections, transaction
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.business.datasets import operating_context
from apps.business.models import Brand, CommercialDataset
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.sync.models import SyncChange
from apps.sync.visibility import visible_changes

from . import test_activation as fixtures, test_financial_reporting as reporting
from .activation import authorize_activation
from .company_lifecycle import authorize_disconnection, pause_disconnection, retire_connection
from .models import (
    TallyBillOutstanding, TallyInvoiceSyncAction, TallyLedger, TallyLedgerSyncJob, TallyOutstandingSnapshot, TallySyncRun,
    TallyVoucherBatch, TallyVoucherVersion,
)
from .operating_scope import operational_connections
from .services import canonical_hash, sweep_stale_runs
from .switching_readiness import switching_readiness


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires disposable PostgreSQL financial lifecycle")
@override_settings(TALLY_FINANCIAL_STALE_MINUTES=15)
class FinancialLifecycleTests(fixtures.ActivationFixture):
    capture = reporting.FinancialReportingTests.capture
    start_history = reporting.FinancialReportingTests.start_history
    start_payload = reporting.FinancialReportingTests.start_payload
    batch = reporting.FinancialReportingTests.batch
    complete = reporting.FinancialReportingTests.complete
    bill = reporting.FinancialReportingTests.bill
    allocation = reporting.FinancialReportingTests.allocation
    make_voucher = reporting.FinancialReportingTests.make_voucher
    original = reporting.FinancialReportingTests.original
    connector_post = reporting.FinancialReportingTests.connector_post
    endpoint = reporting.FinancialReportingTests.endpoint
    linked_customer = reporting.FinancialReportingTests.linked_customer
    make_capture = reporting.FinancialReportingTests.make_capture
    row = reporting.FinancialReportingTests.row
    capture_balances = reporting.FinancialReportingTests.capture_balances
    get = reporting.FinancialReportingTests.get
    read = reporting.FinancialReportingTests.read

    def setUp(self):
        super().setUp()
        self.as_of = timezone.now() - timedelta(minutes=30)
        self.accounting_date = date(2026, 10, 31)
        self.company = self.first.external_id
        self.master = 100
        self.counter = self.counterparty()

    def counterparty(self):
        return TallyLedger.objects.create(company=self.brand, connection=self.first,
                                          external_id=str(uuid4()), name="Private finance counterparty")

    def retire_authority(self, technical, revision):
        challenge = self.observe(technical, self.admin, technical.agent, UUID(technical.external_id))
        return authorize_disconnection(brand_id=self.brand.pk, actor_id=self.admin.pk, connection_id=technical.pk,
            expected_revision=revision, challenge_id=challenge, reason="Financial lifecycle fixture",
            drain_reference="Disposable connector drain evidence")

    def archive(self, part, *, source=None, component=None, capture=None, actor=None, params=None, scope=None):
        arguments = {"report": "archive", "company": self.brand.pk, "part": part}
        if source is not None:
            arguments.update(connection=source.pk, dataset=source.dataset_id)
        if component is not None:
            arguments["component"] = component
        if capture is not None:
            arguments["capture"] = capture[0]
        arguments.update(params or {})
        return self.get("outstanding/summary/", actor=actor, params=arguments, scope=scope)

    def read_archive(self, *args, **kwargs):
        result = self.archive(*args, **kwargs)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result["Cache-Control"], "private, no-store")
        self.assertTrue(result.data["historical"] and result.data["read_only"])
        return result.data

    def set_connection(self, dataset):
        self.first = operational_connections(self.brand.pk).get()
        self.ledger = TallyLedger.objects.get(connection=self.first, is_customer=True, customer=self.customer)
        self.company = self.first.external_id
        self.a = dataset
        self.counter = self.counterparty()
        self.token = self.register(self.first)

    def test_populated_a_b_a_archive_lifecycle_and_late_reports(self):
        source, original_ledger, original_dataset, original_customer, token = self.first, self.ledger, self.a, self.customer, self.token
        source.refresh_from_db()
        self.job.reconciliation_details = {"creation_receipt": {"observation": "synthetic protected receipt"},
                                           "synthetic_claim": {"attempt": 1}, "voucher_id": self.voucher.pk}
        self.job.save(update_fields=["reconciliation_details"])
        TallyInvoiceSyncAction.objects.create(job=self.job, company=self.brand, connection=source, actor=self.admin,
            action="INVOICE_REVIEW_DECISION", previous_status=self.job.status, new_status=self.job.status,
            details={"fixture": "retained review history"})
        usd_customer, usd = self.linked_customer("USD retained account")
        original_balance = self.capture_balances([self.row("75000.00"), self.row("-11.00", "CREDIT", "USD", ledger=usd)])
        closing = self.capture_balances([self.row("33000.00", opening_balance="725.20")], "LEDGER_BALANCE")
        invoices, receipt, bills = self.original()
        advance = self.make_voucher("ADV", "RECEIPT", "-100.00", [self.allocation("-100.00", classification="ADVANCE")])
        payment = self.make_voucher("PAY", "PAYMENT", "40.00", [self.allocation("40.00", classification="ON_ACCOUNT")])
        history, finalized = self.complete([*invoices, receipt, advance, payment], bills)
        self.assertEqual(self.endpoint(history, "finalize").data["status"], finalized["status"])
        correction = deepcopy(receipt)
        correction["alter_id"] = 2
        correction["voucher_number"] = "REC-RETAINED"
        later, _ = self.complete([correction], bills, period_start="2026-10-15", period_end="2026-10-15")
        version = TallyVoucherVersion.objects.get(run__sync_id=history[0], external_id=receipt["voucher_guid"])
        original_id = version.voucher_id
        official_a = self.read("outstanding/summary/")
        self.assertEqual(official_a["currencies"][0]["receivable"], "75000.00")
        self.assertEqual(official_a["currencies"][1]["credit"], "11.00")
        previous_status = source.status
        source.status = "FAILED"
        source.save(update_fields=["status"])
        offline = self.read("outstanding/summary/")
        self.assertEqual((offline["mode"], offline["currencies"]), ("TALLY", official_a["currencies"]))
        source.status = previous_status
        source.save(update_fields=["status"])
        ready = switching_readiness(actor_id=self.admin.pk, brand_id=self.brand.pk)
        self.assertIn("OUTSTANDING_BALANCE_RECORD", {row["code"] for row in ready["informational"]})
        self.assertEqual(ready["operational"], [])
        self.assertEqual(self.archive("captures", source=source, component="OUTSTANDING").status_code, 404)

        late_payload = self.make_capture()
        late_voucher = self.start_history([], [])
        late_ledger = self.capture_balances([self.row("888.00")], "LEDGER_BALANCE", publish=False)
        late_outstanding = self.capture_balances([self.row("999.00")], publish=False)
        with self.assertRaises(ValidationError):
            self.retire_authority(source, 1)
        for run in (late_ledger, late_outstanding, late_voucher):
            self.assertEqual(self.endpoint(run, "fail").status_code, 200)
        old_headers = headers(self.brand)
        event = SyncChange.objects.filter(company_id=self.brand.pk, entity="financial").latest("pk")
        before = self.protected(source)
        grant = self.retire_authority(source, 1)
        pause_disconnection(authorization=grant, actor_id=self.admin.pk)
        self.assertEqual(self.get("outstanding/summary/").status_code, 409)
        with mock.patch("apps.tally.company_lifecycle._record", side_effect=RuntimeError("fixture rollback")):
            with self.assertRaises(RuntimeError):
                retire_connection(authorization=grant, actor_id=self.admin.pk)
        source.refresh_from_db()
        self.assertIsNone(source.retired_at)
        self.assertEqual(self.protected(source), before)
        retirement, old_result = self.race(
            lambda: retire_connection(authorization=grant, actor_id=self.admin.pk),
            lambda: self.get("outstanding/summary/", scope=old_headers),
        )
        self.assertEqual(old_result.status_code, 409)
        self.assertEqual(self.read("outstanding/summary/")["availability"], "UNAVAILABLE")
        archived_a = self.read_archive("balances", source=source, component="OUTSTANDING", capture=original_balance)
        self.assertEqual({row["currency"]: row["signed_amount"] for row in archived_a["results"]},
                         {"INR": "75000.00", "USD": "-11.00"})
        self.assertEqual(archived_a["latest_attempt"]["status"], "FAILED")
        self.assertEqual(archived_a["source"]["connection_id"], source.pk)
        archived_close = self.read_archive("balances", source=source, component="LEDGER_BALANCE", capture=closing)
        self.assertEqual(archived_close["results"][0]["signed_amount"], "33000.00")
        archived_bills = self.read_archive("bills", source=source, component="VOUCHER_HISTORY", capture=history)
        self.assertEqual(sum(row["pending_amount"] == "0.00" for row in archived_bills["results"]), 1)
        archived_receipt = self.read_archive("vouchers", source=source, component="VOUCHER_HISTORY", capture=history,
                                            params={"version": version.pk, "page_size": 1})
        self.assertEqual(archived_receipt["results"][0]["voucher_number"], "REC-001")
        self.assertCountEqual([a["amount"] for a in archived_receipt["results"][0]["allocations"]], ["-25000.00", "-20000.00"])
        self.assertEqual(self.archive("vouchers", source=source, component="VOUCHER_HISTORY", capture=later,
                                      params={"version": version.pk}).status_code, 404)
        bill_vouchers = self.read_archive("vouchers", source=source, component="VOUCHER_HISTORY", capture=history,
                                         params={"customer": original_customer.pk, "bill": bills[0]["bill_guid"]})
        self.assertCountEqual([value["voucher_number"] for value in bill_vouchers["results"]], ["INV-001", "REC-001"])
        self.assertEqual(self.admin_api().post("/api/tally/outstanding/summary/?report=archive", {},
                                               format="json", **headers(self.brand)).status_code, 405)
        old_late = self.delayed(token, late_payload, late_ledger, late_outstanding, late_voucher, history)
        self.assertEqual(self.protected(source), before)
        self.assertFalse(visible_changes(SyncChange.objects.filter(pk=event.pk), self.admin, None).exists())

        prep, _, _ = self.prepare(retirement, uuid4(), name=source.name)
        projection = self.projection(prep)
        with self.assertRaises(ValidationError):
            authorize_activation(**{**self.scope(prep, projection), "purpose": "RESTORE"})
        active = self.activate(authorize_activation(**self.scope(prep, projection)), projection)
        dataset_b = CommercialDataset.objects.get(pk=active["dataset_id"])
        self.customer = Customer.objects.get(dataset=dataset_b)
        self.set_connection(dataset_b)
        b_connection = self.first
        self.assertEqual(b_connection.name, source.name)
        self.assertNotEqual(b_connection.dataset_observed_guid, source.dataset_observed_guid)
        b_unavailable = self.read("outstanding/summary/")
        self.assertEqual(b_unavailable["currencies"], [])
        b_capture = self.capture_balances([self.row("22000.00")])
        b_balance = self.read("outstanding/summary/")
        self.assertEqual(b_balance["currencies"][0]["receivable"], "22000.00")
        self.assertEqual(self.read_archive("balances", source=source, component="OUTSTANDING", capture=original_balance)["results"],
                         archived_a["results"])
        self.assertEqual(self.archive("balances", source=source, component="OUTSTANDING", capture=b_capture).status_code, 404)
        retired_b = self.retire_current(b_connection, 3)

        restored, preparation_token, _ = self.prepare(retired_b, original_dataset.verified_tally_company_guid, name="Renamed A")
        projection = self.projection(restored, restore=True)
        projection["ledgers"].append({"guid": usd.external_id, "name": usd.name, "group_guid": self.group_id, "is_customer": True})
        grant = authorize_activation(**self.scope(restored, projection))
        def deliver_during_restore():
            close_old_connections()
            try:
                return self.delayed(token, late_payload, late_ledger, late_outstanding, late_voucher, history)
            finally:
                close_old_connections()

        restoring_scope = headers(self.brand)

        def restore_with_delayed_report():
            result = self.activate(grant, projection, "RESTORE")
            with ThreadPoolExecutor(max_workers=1) as worker:
                delayed = worker.submit(deliver_during_restore).result(timeout=20)
            return result, delayed

        (result, restoring_late), stale_restore_read = self.race(
            restore_with_delayed_report, lambda: self.get("outstanding/summary/", scope=restoring_scope),
        )
        self.assertEqual(stale_restore_read.status_code, 409)
        self.assertEqual(result["dataset_id"], original_dataset.pk)
        self.customer = Customer.objects.get(pk=original_customer.pk)
        self.set_connection(original_dataset)
        self.assertNotEqual(self.ledger.pk, original_ledger.pk)
        self.assertEqual(self.ledger.external_id, original_ledger.external_id)
        self.assertEqual(self.customer.pk, original_customer.pk)
        self.assertEqual(self.connector_api(preparation_token).get("/api/tally/connector/workspace/").status_code, 401)
        restored_unavailable = self.read("outstanding/summary/")
        self.assertEqual(restored_unavailable["availability"], "UNAVAILABLE")
        self.capture_balances([self.row("0.00", "ZERO")])
        self.assertEqual(self.read("outstanding/summary/")["currencies"][0]["receivable"], "0.00")
        self.capture_balances([self.row("60000.00")])
        receipt = {**receipt, "company_guid": self.company}
        receipt["postings"][1]["ledger_guid"] = self.counter.external_id
        self.complete([receipt], bills)
        new_balance = self.read("outstanding/summary/")
        self.assertEqual(new_balance["currencies"][0]["receivable"], "60000.00")
        self.assertEqual(new_balance["currencies"][0]["receipt"], "45000.00")
        self.assertEqual(new_balance["currencies"][0]["pending_bills"], "30000.00")
        retained = self.read_archive("vouchers", source=source, component="VOUCHER_HISTORY", capture=history,
                                     params={"version": version.pk})
        self.assertEqual(retained["results"][0]["voucher_id"], original_id)
        final_late = self.delayed(token, late_payload, late_ledger, late_outstanding, late_voucher, history)
        current_to_old = self.connector_post(f"/api/tally/sync/{history[0]}/finalize/").status_code
        self.assertEqual(current_to_old, 404)
        sweep_stale_runs(brand_id=self.brand.pk)
        self.assertEqual(self.protected(source), before)
        matrix = self.archive_matrix(source, original_balance, old_headers)
        retired_restored = self.retire_current(self.first, 5)
        prepared_local, _, _ = self.prepare(retired_restored, None, name="Standalone after restoration")
        self.activate(authorize_activation(**self.scope(prepared_local)))
        standalone = self.read("outstanding/summary/")
        self.assertEqual((standalone["mode"], standalone["availability"], standalone["results"]), ("STANDALONE", "UNAVAILABLE", []))
        self.assertEqual(self.protected(source), before)
        print("PHASE9D_LIFECYCLE " + json.dumps({
            "a_original": {"connection": source.pk, "dataset": original_dataset.pk, "guid": source.external_id,
                           "customer": original_customer.pk, "usd_customer": usd_customer.pk, "balance": official_a},
            "eligible_outstanding_only": True, "a_archive": archived_a, "a_closing": archived_close, "a_bills": archived_bills,
            "a_original_receipt": archived_receipt, "closed_stale_scope": old_result.status_code, "b_before_capture": b_unavailable,
            "b_capture": b_balance, "a_restored": {"dataset": result["dataset_id"], "connection": self.first.pk,
                "customer": self.customer.pk, "old_ledger": original_ledger.pk, "current_ledger": self.ledger.pk,
                "before_capture": restored_unavailable, "fresh": new_balance},
            "late_after_retirement": old_late, "late_during_restoration": restoring_late,
            "late_after_restoration": final_late, "archive_authorization": matrix, "standalone": standalone,
            "current_connector_old_run": current_to_old,
            "preserved_before": before, "preserved_after": self.protected(source), "outbound_accounting_operations": 0,
        }, default=str), flush=True)

    def delayed(self, token, manifest, ledger, outstanding, voucher, completed):
        calls = {"manifest": "/api/tally/sync/start/", "ledger": f"/api/tally/sync/{ledger[0]}/ledgers/",
                 "outstanding": f"/api/tally/sync/{outstanding[0]}/ledgers/", "voucher": f"/api/tally/sync/{voucher[0]}/vouchers/",
                 "finalize": f"/api/tally/sync/{voucher[0]}/finalize/", "completed_replay": f"/api/tally/sync/{completed[0]}/finalize/"}
        result = {label: self.connector_post(url, manifest if label == "manifest" else {}, token=token).status_code
                  for label, url in calls.items()}
        self.assertTrue(all(code in (401, 403, 404, 409) for code in result.values()), result)
        return result

    def archive_matrix(self, source, capture, old_headers):
        platform = fixtures.user(None, "phase9d-platform")
        platform.is_superuser = True
        platform.save(update_fields=["is_superuser"])
        former = fixtures.user(self.brand, "former-phase9d-agent", role="AGENT")
        foreign = fixtures.user(Brand.objects.create(name="Other finance tenant"), "phase9d-foreign")
        revoked = fixtures.user(self.brand, "phase9d-revoked")
        kwargs = {"source": source, "component": "OUTSTANDING", "capture": capture}
        result = {
            "admin": self.archive("balances", **kwargs).status_code,
            "platform": self.archive("balances", **kwargs, actor=platform).status_code,
            "assigned": self.archive("balances", **kwargs, actor=self.agent.user).status_code,
            "former_or_unassigned": self.archive("balances", **kwargs, actor=former).status_code,
            "foreign": self.archive("balances", **kwargs, actor=foreign, scope=headers(foreign.brand)).status_code,
            "stale": self.archive("balances", **kwargs, scope=old_headers).status_code,
            "wrong_dataset": self.archive("balances", **kwargs, params={"dataset": source.dataset_id + 1000}).status_code,
        }
        from apps.business.datasets import commercial_operation

        def revoke():
            with commercial_operation(self.brand.pk):
                type(revoked).objects.filter(pk=revoked.pk).update(is_active=False)

        _, denied = self.race(revoke, lambda: self.archive("balances", **kwargs, actor=revoked))
        result["membership_revoked"] = denied.status_code
        self.assertEqual(result, {"admin": 200, "platform": 200, "assigned": 403, "former_or_unassigned": 403,
                                 "foreign": 404, "stale": 409, "wrong_dataset": 404, "membership_revoked": 403})
        return result

    def protected(self, source):
        self.stock.refresh_from_db()
        self.invoice.refresh_from_db()
        job = type(self.job).objects.get(pk=self.job.pk)
        return {
            "permanent_ids": [self.variant.item_id, self.variant.pk, self.stock.pk, self.agent.pk, self.permanent.pk],
            "stock": self.stock.stock, "price": str(self.stock.item_variant.item.price),
            "order": canonical_hash(type(self.order).objects.values().get(pk=self.order.pk)),
            "invoice_id": self.invoice.pk, "shipment_id": self.invoice.dispatch_order_id,
            "invoice_number": self.invoice.invoice_number, "invoice_snapshot": canonical_hash(self.invoice.approved_tally_snapshot),
            "dispatch_quantities": canonical_hash(self.invoice.item_snapshot),
            "claim_and_receipt": canonical_hash(job.reconciliation_details),
            "review": canonical_hash(list(job.actions.order_by("pk").values())),
            "source_captures": canonical_hash(list(TallyOutstandingSnapshot.objects.filter(connection=source).order_by("pk").values())),
            "source_versions": canonical_hash(list(TallyVoucherVersion.objects.filter(run__connection=source).order_by("pk").values())),
            "source_bills": canonical_hash(list(TallyBillOutstanding.objects.filter(snapshot__connection=source).order_by("pk").values())),
            "ledger_jobs": TallyLedgerSyncJob.objects.filter(company=self.brand).count(),
        }

    def verify_exposure_states(self):
        now = timezone.now()
        states = {
            "DISPATCHED_UNAPPROVED": None,
            "APPROVED_AWAITING_IMPORT": None,
            "UNKNOWN_EXTERNAL_OUTCOME": {"status": "NEEDS_REVIEW", "error_code": "OUTCOME_UNKNOWN"},
            "VERIFIED_OPTIONAL": {"status": "OPTIONAL_PENDING", "voucher_state": "OPTIONAL_PENDING", "verified_at": now},
            "VERIFIED_REGULAR": {"status": "SYNCED", "voucher_state": "REGULAR_VERIFIED", "verified_at": now},
            "ACCOUNTING_DISCREPANCY": {"status": "NEEDS_REVIEW", "reconciliation_details": {
                "review_observation": {"outcome": "ACCOUNTING_DISCREPANCY"}}},
        }
        expected = {self.invoice.pk: "EXECUTION_HELD"}
        for index, (state, job_fields) in enumerate(states.items(), 1):
            order = type(self.order).objects.create(customer=self.customer, dataset=self.a, status="DISPATCHED")
            invoice = type(self.invoice).objects.create(
                customer=self.customer, dataset=self.a, original_order=order, dispatch_order=order,
                invoice_number=f"SYNTHETIC-9D-{index}", sequence=1, dispatched_at=now,
                review_status="AWAITING_REVIEW" if state == "DISPATCHED_UNAPPROVED" else "APPROVED",
            )
            expected[invoice.pk] = state
            if job_fields is not None:
                type(self.job).objects.create(
                    company=self.brand, connection=self.first, workspace_revision=1, invoice=invoice,
                    order=order, customer=self.customer, ledger=self.ledger, idempotency_key=f"9d-exposure-{index}",
                    tally_voucher_identifier=str(uuid4()), **job_fields,
                )
        report = self.read()
        exposure = report["pending_exposure"]
        self.assertEqual(len(exposure), len(expected))
        self.assertEqual({row["id"]: row["state"] for row in exposure}, expected)
        self.assertTrue(all(set(row) == {"id", "number", "state"} for row in exposure))
        self.assertEqual(report["exposure_monetary_availability"], "UNAVAILABLE")
        return {"states": exposure, "monetary_availability": report["exposure_monetary_availability"]}

    def test_overlapping_dates_held_versions_and_independent_opening(self):
        balance = self.capture_balances([self.row("31500.00", opening_balance="700.00")], "LEDGER_BALANCE")
        self.capture_balances([self.row("33000.00")], "LEDGER_BALANCE")
        _, receipt, bills = self.original()
        original, _ = self.complete([receipt], bills)
        selected = {"from": "2026-10-01", "to": "2026-10-15"}
        initial = self.read(params=selected)
        self.assertEqual(initial["currencies"][0]["receipt"], "45000.00")
        self.assertEqual(initial["ledger_balance"][0]["opening"]["basis"], "RETAINED_OBSERVATION")
        self.assertEqual(initial["ledger_balance"][0]["opening"]["source"]["capture_id"], str(balance[0]))
        revised = {**receipt, "alter_id": 2, "voucher_date": "2026-10-19"}
        from .services import finalize_sync

        correcting = self.start_history([revised], bills, period_start="2026-10-19", period_end="2026-10-19")
        self.assertEqual(self.batch(correcting, [revised], bills).status_code, 200)
        _, corrected = self.race(lambda: finalize_sync(TallySyncRun.objects.get(sync_id=correcting[0]), actor=self.first.agent),
                                 lambda: self.get(params=selected))
        self.assertNotIn("receipt", corrected.data["currencies"][0])
        held = deepcopy(revised)
        held.update(alter_id=3, voucher_date="2026-10-21")
        held["postings"][0]["allocations"] = [self.allocation("-45000.00", classification="UNSUPPORTED")]
        self.complete([held], [], period_start="2026-10-21", period_end="2026-10-21")
        bounded = {"from": "2026-10-01", "to": "2026-10-20"}
        self.assertNotIn("receipt", self.read(params=bounded)["currencies"][0])
        self.complete([], [], period_start="2026-10-20", period_end="2026-10-20")
        after = self.read(params={**selected, "to": "2026-10-31"})
        self.assertEqual(after["held_count"], 1)
        self.assertNotIn("receipt", after["currencies"][0])
        self.assertEqual(after["currencies"][0]["pending_bills"], "30000.00")
        self.assertEqual(after["coverage"]["bill_scope"], "COVERED_SUBTOTAL")
        self.assertEqual(after["coverage"]["activity_scope"], "UNAVAILABLE")
        old = self.start_payload({"tally_company_identifier": self.company, "source_snapshot_at": timezone.now().isoformat(),
            "expected_batches": 1, "total_ledger_count": 0, "expected_voucher_batches": 1, "total_voucher_count": 1})
        self.assertEqual(self.connector_post(f"/api/tally/sync/{old[0]}/ledgers/", {"batch_index": 0, "ledgers": []}).status_code, 200)
        unstaged = TallySyncRun.objects.get(sync_id=old[0])
        TallyVoucherBatch.objects.create(run=unstaged, batch_index=0, record_count=1, payload_hash="f" * 64)
        result = self.endpoint(old, "finalize")
        self.assertEqual(result.status_code, 409)
        self.assertEqual(TallySyncRun.objects.get(pk=unstaged.pk).status, "RUNNING")
        print("PHASE9D_OVERLAP " + json.dumps({"original_capture": original[0], "initial": initial, "after": after,
            "pre_0047_unstaged_finalize": result.status_code, "exposure": self.verify_exposure_states()}, default=str), flush=True)

    def test_reporting_lock_and_pagination_at_two_sizes(self):
        from django.db import connection
        from apps.business.datasets import commercial_operation

        self.capture_balances([self.row("120.00")])

        def measure():
            started = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                response = self.get("outstanding/agent/", actor=self.agent.user)
                response.render()
            return {"queries": len(queries), "ms": round((perf_counter() - started) * 1000, 2),
                    "bytes": len(response.content), "customers": response.data["coverage"]["customers"]}

        small = measure()
        rows, bills, vouchers = [self.row("120.00")], [], []
        for i in range(60):
            _, ledger = self.linked_customer(f"Financial volume {i:02d}")
            rows.append(self.row("120.00", ledger=ledger))
            bill = self.bill(f"B-{i}", "20.00", ledger=ledger)
            bills.append(bill)
            vouchers.append(self.make_voucher(f"R-{i}", "RECEIPT", "-10.00", [self.allocation("-10.00", bill)], ledger=ledger))
        self.capture_balances(rows)
        self.complete(vouchers, bills)
        large = measure()
        self.assertLessEqual(large["queries"], small["queries"] + 2)
        page = self.read("outstanding/agent/", actor=self.agent.user, params={"part": "customers", "page_size": 10})
        self.assertEqual((page["count"], len(page["results"])), (61, 10))
        lock = {}

        def report_with_lock():
            start = perf_counter()
            with commercial_operation(self.brand.pk):
                report = self.read("outstanding/agent/", actor=self.agent.user)
            lock["read_work_ms"] = round((perf_counter() - start) * 1000, 2)
            return report

        def ordinary_write():
            start = perf_counter()
            with commercial_operation(self.brand.pk):
                self.draft.notes = "Synthetic order activity during reporting"
                self.draft.save(update_fields=["notes"])
            return round((perf_counter() - start) * 1000, 2)

        _, elapsed = self.race(report_with_lock, ordinary_write)
        self.assertEqual(type(self.draft).objects.get(pk=self.draft.pk).notes, "Synthetic order activity during reporting")
        print("PHASE9D_SCALE " + json.dumps({"small": small, "large": large, "paged": len(page["results"]),
            "lock_measurement": {**lock, "contending_order_ms": elapsed}}, default=str), flush=True)
