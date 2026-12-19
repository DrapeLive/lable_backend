import json
import os
import subprocess
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock, skipUnless
from uuid import uuid4
from xml.etree import ElementTree

from django.db import close_old_connections, transaction
from django.test import SimpleTestCase
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from apps.business.datasets import advance_workspace_revision
from apps.business.models import Brand
from apps.business.test_commercial_relationships import accounting_fixture
from apps.business.test_phase_one_cutover import headers

from . import test_activation as fixtures, test_financial_capture as finance
from .financial_capture import FINANCIAL
from .models import (
    TallyCompanyConnection, TallyInvoiceSyncAction, TallyLedger, TallyLedgerSyncJob, TallySyncRun,
    TallyVoucher, TallyVoucherVersion,
)
from .serializers import FinancialVoucherBatchSerializer
from .services import SyncConflict, canonical_hash, finalize_sync, start_sync, sweep_stale_runs, upload_ledgers


class FinancialVoucherSerializerTests(SimpleTestCase):
    def test_batch_requires_explicit_voucher_and_bill_sections(self):
        data = {"batch_index": 0, "company_guid": str(uuid4()), "envelope_sha256": "f" * 64, "vouchers": []}
        self.assertFalse(FinancialVoucherBatchSerializer(data=data).is_valid())
        self.assertTrue(FinancialVoucherBatchSerializer(data={**data, "bills": []}).is_valid())


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires a disposable financial rehearsal")
class VoucherHistoryTests(fixtures.ActivationFixture):
    connector_post = finance.FinancialCaptureTests.connector_post
    linked_customer = finance.FinancialCaptureTests.linked_customer
    endpoint = finance.FinancialCaptureTests.endpoint
    summary = finance.FinancialCaptureTests.summary

    def setUp(self):
        super().setUp()
        self.as_of = timezone.now() - timedelta(minutes=30)
        self.accounting_date = date(2026, 10, 31)
        self.company = self.first.external_id
        self.counter = TallyLedger.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()), name="Counterparty")
        self.master = 100

    def capture(self, vouchers, bills, **options):
        self.as_of += timedelta(seconds=1)
        manifest = {
            "protocol": "SYNTHETIC_FINANCE_V1", "company_guid": self.company, "capture_type": "VOUCHER_HISTORY",
            "transport": "XML", "completeness": "COMPLETE", "period_start": "2026-10-01", "period_end": "2026-10-31",
            "accounting_date": self.accounting_date.isoformat(), "bill_count": len(bills),
            "voucher_categories": ["SALES", "RECEIPT", "PAYMENT", "CREDIT_NOTE", "DEBIT_NOTE"], **options,
        }
        manifest["envelope_sha256"] = canonical_hash({"manifest": manifest, "vouchers": vouchers, "bills": bills})
        return {
            "tally_company_identifier": self.company, "source_snapshot_at": self.as_of.isoformat(),
            "expected_batches": 0, "total_ledger_count": 0, "expected_voucher_batches": 1,
            "total_voucher_count": len(vouchers), FINANCIAL: manifest,
        }

    def start_history(self, vouchers, bills, **options):
        return self.start_payload(self.capture(vouchers, bills, **options))

    def start_payload(self, start):
        response = self.connector_post("/api/tally/sync/start/", start)
        self.assertEqual(response.status_code, 201, response.data)
        return response.data["sync_id"], start

    def batch(self, run, vouchers, bills, **overrides):
        return self.connector_post(f"/api/tally/sync/{run[0]}/vouchers/", {
            "batch_index": 0, "company_guid": self.company, "envelope_sha256": run[1][FINANCIAL]["envelope_sha256"],
            "vouchers": vouchers, "bills": bills, **overrides,
        })

    def complete(self, vouchers, bills, **options):
        run = self.start_history(vouchers, bills, **options)
        staged = self.batch(run, vouchers, bills)
        self.assertEqual(staged.status_code, 200, staged.data)
        finalized = self.endpoint(run, "finalize")
        self.assertEqual(finalized.status_code, 200, finalized.data)
        return run, finalized.data

    def bill(self, name, amount, *, ledger=None, due_date=None, due_date_status=None, currency="INR"):
        value = Decimal(amount)
        return {"company_guid": self.company, "ledger_guid": (ledger or self.ledger).external_id,
                "bill_guid": str(uuid4()), "bill_reference": name, "bill_date": "2026-10-04", "due_date": due_date,
                "due_date_status": due_date_status or ("VERIFIED" if due_date else "MISSING"),
                "amount": amount, "balance_type": "DEBIT" if value > 0 else "CREDIT" if value < 0 else "ZERO",
                "currency": currency}

    def allocation(self, amount, bill=None, classification="AGAINST_BILL", **scope):
        return {"source_id": str(uuid4()), "classification": classification, "amount": amount, **scope,
                **({"bill_guid": bill["bill_guid"]} if bill is not None else {})}

    def make_voucher(self, number, kind, amount, allocations, *, ledger=None, currency="INR", **changes):
        self.master += 1
        party = ledger or self.ledger
        value = Decimal(amount)
        postings = [
            {"posting_guid": str(uuid4()), "ledger_guid": party.external_id, "amount": amount,
             "balance_type": "DEBIT" if value > 0 else "CREDIT", "currency": currency, "allocations": allocations,
             "allocation_coverage": "COMPLETE" if allocations else "NOT_APPLICABLE"},
            {"posting_guid": str(uuid4()), "ledger_guid": self.counter.external_id, "amount": str(-value),
             "balance_type": "CREDIT" if value > 0 else "DEBIT", "currency": currency, "allocations": [],
             "allocation_coverage": "NOT_APPLICABLE"},
        ]
        return {"company_guid": self.company, "voucher_guid": str(uuid4()), "master_id": self.master, "alter_id": 1,
                "category": kind, "voucher_type": "Configured label", "voucher_date": "2026-10-15",
                "voucher_number": number, "reference_number": number, "party_ledger_guid": party.external_id,
                "currency": currency, "amount": amount, "state": "REGULAR", "postings": postings, **changes}

    def original(self):
        bills = [
            self.bill("INV-001", "0.00", due_date="2026-10-05"),
            self.bill("INV-002", "10000.00", due_date="2026-10-31"),
            self.bill("INV-003", "20000.00"),
        ]
        invoices = [self.make_voucher(bill["bill_reference"], "SALES", amount, [self.allocation(amount, bill, "NEW_BILL")])
                    for bill, amount in zip(bills, ("25000.00", "30000.00", "20000.00"))]
        receipt = self.make_voucher("REC-001", "RECEIPT", "-45000.00",
                               [self.allocation("-25000.00", bills[0]), self.allocation("-20000.00", bills[1])])
        return invoices, receipt, bills

    def customer_data(self, *, customer=None, user=None):
        return self.admin_api(user).get(f"/api/tally/customers/{(customer or self.customer).pk}/outstanding/", **headers(self.brand))

    def detail(self, voucher_id, **query):
        return self.admin_api().get(f"/api/tally/vouchers/{voucher_id}/", query, **headers(self.brand))

    def read_ledger(self):
        response = self.admin_api().get(f"/api/tally/ledgers/{self.ledger.pk}/", **headers(self.brand))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def test_fixture_roundtrip_and_preserved_history(self):
        invoices, receipt, bills = self.original()
        input_vouchers = [*invoices, receipt]
        start = self.capture(input_vouchers, bills)
        wire = self.windows_payload(start, input_vouchers, bills) if os.environ.get("STOCKFLOW_PHASE9B_DOTNET_ROUNDTRIP") else None
        run = self.start_payload(wire["start"] if wire else start)
        if wire:
            stage = self.connector_post(f"/api/tally/sync/{run[0]}/vouchers/", wire["batch"])
        else:
            stage = self.batch(run, input_vouchers, bills)
        self.assertEqual(stage.status_code, 200, stage.data)
        self.assertEqual(self.customer_data().data["financial_vouchers"], [])
        self.assertFalse(self.summary()["has_current_snapshot"])
        posted = self.endpoint(run, "finalize")
        self.assertEqual(posted.status_code, 200, posted.data)
        self.assertEqual(self.endpoint(run, "finalize").data, posted.data)
        published = self.customer_data().data
        self.assertCountEqual([row["pending_amount"] for row in published["bills"]], ["0.00", "10000.00", "20000.00"])
        pending = [row for row in published["bills"] if row["status"] == "PENDING"]
        self.assertEqual(sum(Decimal(row["pending_amount"]) for row in pending), Decimal("30000.00"))
        self.assertEqual({row["bill_reference"]: row["aging_status"] for row in published["bills"]},
                         {"INV-001": "NOT_APPLICABLE", "INV-002": "CURRENT", "INV-003": "UNVERIFIED"})
        self.assertIsNone(published["receivable_amount"])
        for capture_type, amount in (("OUTSTANDING", "31000.00"), ("LEDGER_BALANCE", "33000.00")):
            balance_run = self.start_payload(finance.FinancialCaptureTests.make_capture(self, capture_type=capture_type))
            line = finance.FinancialCaptureTests.row(self, amount)
            self.assertEqual(finance.FinancialCaptureTests.batch(self, balance_run, [line]).status_code, 200)
            self.assertEqual(self.endpoint(balance_run, "finalize").status_code, 200)
        independent = self.read_ledger()
        self.assertEqual(independent["signed_closing_balance"], "33000.00")
        self.assertEqual(independent["outstanding"]["receivable_amount"], "31000.00")
        self.assertEqual(sum(Decimal(row["amount"]) for row in invoices), Decimal("75000.00"))
        receipts = TallyVoucher.objects.get(connection=self.first, external_id=receipt["voucher_guid"])
        initial = self.detail(receipts.pk).data
        self.assertEqual(initial["financial_verification"], "VERIFIED_FINANCIAL")
        first_version = initial["versions"][0]["id"]
        self.assertEqual(sum(Decimal(row["amount"]) for row in initial["financial_evidence"]["postings"][0]["allocations"]),
                         Decimal("-45000.00"))
        original_invoices = {row.pk: canonical_hash(row.versions.get().evidence) for row in
                             TallyVoucher.objects.filter(external_id__in=[invoice["voucher_guid"] for invoice in invoices])}
        preserved = {"invoice_sha256": canonical_hash(self.invoice.approved_tally_snapshot), "stock": self.stock.stock}
        correction = {**receipt, "alter_id": 2, "voucher_number": "REC-001-RENAMED", "state": "CANCELLED"}
        failed = self.start_history([correction], bills)
        self.assertEqual(self.batch(failed, [correction], bills).status_code, 200)
        self.assertEqual(self.detail(receipts.pk).data["financial_evidence"]["state"], "REGULAR")
        self.assertEqual(self.endpoint(failed, "fail").status_code, 200)
        failure = self.detail(receipts.pk).data
        self.assertEqual(failure["financial_evidence"], initial["financial_evidence"])
        self.assertEqual(failure["latest_voucher_capture"]["status"], "FAILED")
        rejected = self.start_history([correction], bills)
        wrong_identity = self.batch(rejected, [correction, {**correction, "voucher_guid": "{" + correction["voucher_guid"].upper() + "}"}], bills)
        self.assertEqual(wrong_identity.status_code, 400, wrong_identity.data)
        self.assertEqual(self.endpoint(rejected, "finalize").status_code, 409)
        corrected_amount = deepcopy(receipt)
        corrected_amount.update(amount="-44000.00", alter_id=2)
        corrected_amount["postings"][0]["amount"] = "-44000.00"
        corrected_amount["postings"][0]["allocations"][1]["amount"] = "-19000.00"
        corrected_amount["postings"][1]["amount"] = "44000.00"
        self.complete([corrected_amount], bills)
        adjusted = self.detail(receipts.pk).data
        self.assertEqual(adjusted["financial_evidence"]["postings"][0]["allocations"][1]["amount"], "-19000.00")
        unstable = {**corrected_amount, "alter_id": 3, "master_id": 999}
        changed_master = self.start_history([unstable], bills)
        self.assertEqual(self.batch(changed_master, [unstable], bills).status_code, 200)
        self.assertEqual(self.endpoint(changed_master, "finalize").status_code, 400)
        correction = {**corrected_amount, "alter_id": 3, "voucher_number": correction["voucher_number"], "state": "CANCELLED"}
        self.complete([correction], bills, period_start="2026-10-14", period_end="2026-10-17")
        after = self.detail(receipts.pk).data
        self.assertEqual(after["financial_evidence"]["state"], "CANCELLED")
        self.assertEqual(self.detail(receipts.pk, version=first_version).data["financial_evidence"]["state"], "REGULAR")
        deleted = {**correction, "alter_id": 4, "state": "DELETED"}
        self.complete([deleted], bills)
        explicit_deletion = self.detail(receipts.pk).data
        self.assertEqual(explicit_deletion["financial_evidence"]["state"], "DELETED")
        delayed = self.start_history([correction], bills)
        self.assertEqual(self.batch(delayed, [correction], bills).status_code, 200)
        self.assertEqual(self.endpoint(delayed, "finalize").status_code, 400)
        self.assertEqual(self.detail(receipts.pk).data["financial_evidence"]["state"], "DELETED")
        self.assertEqual(TallyVoucher.objects.filter(company=self.brand, external_id=receipt["voucher_guid"]).count(), 1)
        self.assertEqual(len(self.customer_data().data["financial_vouchers"]), 4)
        for pk, digest in original_invoices.items():
            self.assertEqual(canonical_hash(TallyVoucher.objects.get(pk=pk).versions.get().evidence), digest)
        self.stock.refresh_from_db()
        self.invoice.refresh_from_db()
        self.assertEqual(preserved, {"invoice_sha256": canonical_hash(self.invoice.approved_tally_snapshot), "stock": self.stock.stock})
        print("PHASE9B_LIFECYCLE " + json.dumps({
            "windows_generated": bool(wire), "original_invoices": invoices, "receipt": receipt, "independent_bills": published["bills"],
            "pending_total": str(sum(Decimal(row["pending_amount"]) for row in pending)), "published": initial,
            "official_outstanding": independent["outstanding"]["receivable_amount"],
            "ledger_closing_balance": independent["signed_closing_balance"],
            "failed_attempt": failure["latest_voucher_capture"], "rejected_ambiguous_http": wrong_identity.status_code,
            "corrected_amount": adjusted, "cancelled": after, "explicit_deletion": explicit_deletion,
            "duplicate_finalization": posted.data, "preservation": preserved,
        }, default=str), flush=True)

    def test_adjustments_advances_and_source_identity(self):
        invoices, receipt, bills = self.original()
        self.complete([*invoices, receipt], bills)
        second = self.make_voucher("REC-002", "RECEIPT", "-5000.00", [self.allocation("-5000.00", bills[1])])
        second["amount"] = "-5100.00"  # The reported transaction amount is distinct from the party posting.
        advance = self.make_voucher("ADVANCE", "RECEIPT", "-800.00", [self.allocation("-800.00", classification="ADVANCE")])
        on_account = self.make_voucher("REC-003", "RECEIPT", "-600.00", [self.allocation("-500.00", bills[2]),
                                   self.allocation("-100.00", classification="ON_ACCOUNT")])
        credit = self.make_voucher("CN", "CREDIT_NOTE", "-30.00", [self.allocation("-30.00", bills[2])])
        debit = self.make_voucher("DN", "DEBIT_NOTE", "20.00", [self.allocation("20.00", bills[2])])
        target = second["postings"][0]["allocations"][0]
        reversal = self.make_voucher("PAY-REV", "PAYMENT", "5000.00", [self.allocation("5000.00", bills[1], "REVERSAL",
            reverses_voucher_guid=second["voucher_guid"], reverses_allocation_guid=target["source_id"])])
        unverified = self.make_voucher("MIXED", "RECEIPT", "-100.00", [self.allocation("-50.00", bills[2]),
                                   self.allocation("-50.00", classification="UNSUPPORTED")])
        _, other = self.linked_customer(self.customer.name)
        same_ref = self.bill("INV-003", "1.00", ledger=other, currency="USD")
        other_sale = self.make_voucher("INV-003", "SALES", "1.00", [self.allocation("1.00", same_ref, "NEW_BILL")],
                                  ledger=other, currency="USD")
        other_sale["postings"][0].update(base_currency="INR", base_amount="85.17")
        opening = self.bill("INV-003", "-11.00", due_date_status="UNSUPPORTED")
        adjusted = [{**bills[0]}, {**bills[1], "bill_reference": "RENAMED"},
                    {**bills[2], "due_date": "2026-10-30", "due_date_status": "VERIFIED"}, same_ref, opening]
        typed = [second, advance, on_account, credit, debit, reversal, unverified, other_sale]
        run, _ = self.complete(typed, adjusted)
        version = TallyVoucherVersion.objects.get(run__sync_id=run[0], external_id=reversal["voucher_guid"])
        self.assertEqual(version.evidence["postings"][0]["allocations"][0]["classification"], "REVERSAL")
        usd = TallyVoucherVersion.objects.get(run__sync_id=run[0], external_id=other_sale["voucher_guid"])
        self.assertEqual((usd.evidence["currency"], usd.evidence["postings"][0]["base_currency"],
                          usd.evidence["postings"][0]["base_amount"]), ("USD", "INR", "85.17"))
        held = TallyVoucherVersion.objects.get(run__sync_id=run[0], external_id=unverified["voucher_guid"])
        self.assertEqual(held.disposition, "HELD")
        self.assertIsNone(held.voucher_id)
        ledger = self.read_ledger()
        self.assertIn("OVERDUE", [row["aging_status"] for row in ledger["bills"]])
        self.assertIn("CREDIT", [row["status"] for row in ledger["bills"]])
        self.assertEqual(TallyVoucher.objects.filter(company=self.brand, voucher_number="INV-003").count(), 2)
        self.assertEqual(ledger["latest_voucher_capture"]["held_count"], 1)
        self.assertEqual(ledger["latest_voucher_capture"]["held_reasons"], {"allocation_unsupported": 1})
        agent = self.customer_data(user=self.agent.user)
        self.assertEqual(agent.status_code, 200, agent.data)
        self.assertTrue(all(row["ledger_guid"] == self.ledger.external_id for row in agent.data["bills"]))
        without = fixtures.user(self.brand, "unassigned-voucher-history", role="AGENT")
        fixtures.Agent.objects.create(user=without)
        self.assertEqual(self.customer_data(user=without).status_code, 404)
        foreign = fixtures.user(Brand.objects.create(name="Foreign history"), "foreign-voucher-history")
        self.assertIn(self.customer_data(user=foreign).status_code, (403, 404))
        self.assignment.delete()
        self.assertEqual(self.customer_data(user=self.agent.user).status_code, 404)
        print("PHASE9B_ADJUSTMENTS " + json.dumps({"source_vouchers": typed, "published_bills": ledger["bills"],
            "held_count": ledger["latest_voucher_capture"]["held_count"], "separate_official_outstanding": self.summary()["availability"]}, default=str), flush=True)

    def test_invalid_rows_rollback_and_publish_races(self):
        invoices, receipt, bills = self.original()
        self.assertEqual(self.connector_post("/api/tally/sync/start/", {
            **self.capture([receipt], bills), "sync_id": str(uuid4()),
        }).status_code, 400)
        broken = deepcopy(receipt)
        broken["postings"][0]["allocations"][0]["amount"] = "-24999.99"
        attempt = self.start_history([broken], bills)
        rejected = self.batch(attempt, [broken], bills)
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(self.endpoint(attempt, "finalize").status_code, 409)
        self.assertEqual(TallySyncRun.objects.get(sync_id=attempt[0]).snapshot.reconciliation["problem"], "allocation_unverified")
        foreign_brand = Brand.objects.create(name="Foreign financial voucher ledger")
        _, remote, _ = accounting_fixture(foreign_brand)
        foreign_ledger = TallyLedger.objects.create(company=foreign_brand, connection=remote, external_id=str(uuid4()), name=self.ledger.name)
        bad_ledger = {**receipt, "party_ledger_guid": foreign_ledger.external_id}
        bad = self.start_history([bad_ledger], bills)
        self.assertEqual(self.batch(bad, [bad_ledger], bills).status_code, 400)
        wrong_bill = deepcopy(receipt)
        wrong_bill["postings"][0]["allocations"][0]["bill_guid"] = str(uuid4())
        bad = self.start_history([wrong_bill], bills)
        self.assertEqual(self.batch(bad, [wrong_bill], bills).status_code, 200)
        self.assertEqual(self.endpoint(bad, "finalize").status_code, 400)
        _, different = self.linked_customer("Different bill owner")
        same_native_id = {**bills[0], "ledger_guid": different.external_id}
        bad = self.start_history([receipt], [same_native_id, *bills[1:]])
        self.assertEqual(self.batch(bad, [receipt], [same_native_id, *bills[1:]]).status_code, 200)
        self.assertEqual(self.endpoint(bad, "finalize").status_code, 400)
        no_native_id = {key: value for key, value in bills[0].items() if key != "bill_guid"}
        bad = self.start_history([], [no_native_id])
        self.assertEqual(self.batch(bad, [], [no_native_id]).status_code, 400)
        mixed_currency = deepcopy(receipt)
        mixed_currency["postings"][0]["currency"] = "USD"
        bad = self.start_history([mixed_currency], bills)
        self.assertEqual(self.batch(bad, [mixed_currency], bills).status_code, 400)
        bad_precision = {**receipt, "amount": "-45000.001"}
        bad = self.start_history([bad_precision], bills)
        self.assertEqual(self.batch(bad, [bad_precision], bills).status_code, 400)
        opposite = {**receipt, "amount": "45000.00"}
        bad = self.start_history([opposite], bills)
        self.assertEqual(self.batch(bad, [opposite], bills).status_code, 400)
        self.assertEqual(TallySyncRun.objects.get(sync_id=bad[0]).snapshot.reconciliation["problem"], "sign_unverified")
        duplicated = self.start_history([], [bills[0], bills[0]])
        self.assertEqual(self.batch(duplicated, [], [bills[0], bills[0]]).status_code, 400)
        mixed = self.start_history([receipt], bills)
        self.assertEqual(self.batch(mixed, [{**receipt, "company_guid": str(uuid4())}], bills).status_code, 400)
        for completeness in ("INCOMPLETE", "AMBIGUOUS", "FAILED", "UNSUPPORTED"):
            held = self.start_history([], [], completeness=completeness, transport="ODBC" if completeness == "UNSUPPORTED" else "XML")
            self.assertEqual(TallySyncRun.objects.get(sync_id=held[0]).status, "FAILED")
            self.assertEqual(self.endpoint(held, "finalize").status_code, 409)
        prior, _ = self.complete(invoices, bills)
        earlier = self.start_history([receipt], bills)
        newer = self.start_history([receipt], bills)
        with mock.patch("apps.tally.models.TallyVoucherVersion.objects.bulk_create", side_effect=RuntimeError("staging")):
            self.assertEqual(self.batch(earlier, [receipt], bills).status_code, 500)
        self.assertFalse(TallySyncRun.objects.get(sync_id=earlier[0]).snapshot.bills.exists())
        for item in (earlier, newer):
            self.assertEqual(self.batch(item, [receipt], bills).status_code, 200)
        self.assertTrue(self.batch(newer, [receipt], bills).data["duplicate"])
        self.assertEqual(self.batch(newer, [{**receipt, "voucher_number": "CONFLICT"}], bills).status_code, 409)
        with mock.patch("apps.tally.models.TallyVoucherVersion.save", side_effect=RuntimeError("publishing")):
            self.assertEqual(self.endpoint(newer, "finalize").status_code, 500)
        self.assertFalse(TallyVoucher.objects.filter(external_id=receipt["voucher_guid"]).exists())
        self.assertEqual(TallySyncRun.objects.get(sync_id=prior[0]).status, "COMPLETED")
        older_run = TallySyncRun.objects.get(sync_id=earlier[0])
        newer_run = TallySyncRun.objects.get(sync_id=newer[0])

        def reject_older():
            with self.assertRaises(SyncConflict):
                finalize_sync(older_run, actor=self.first.agent)

        unrelated = TallyCompanyConnection.objects.create(
            company=Brand.objects.create(name="Independent voucher history scope"), external_id=str(uuid4()),
        )

        def publish_unrelated():
            close_old_connections()
            try:
                run, _ = start_sync(unrelated, None, {"tally_company_identifier": unrelated.external_id,
                    "source_snapshot_at": timezone.now(), "expected_batches": 1, "total_ledger_count": 0})
                upload_ledgers(run, 0, [])
                return finalize_sync(run).status
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as worker:
            def publish_newer():
                published = finalize_sync(newer_run, actor=self.first.agent)
                self.assertEqual(worker.submit(publish_unrelated).result(timeout=15), "COMPLETED")
                return published

            committed, _ = self.race(publish_newer, reject_older)
        replay, peer = self.race(lambda: finalize_sync(newer_run, actor=self.first.agent),
                                 lambda: finalize_sync(newer_run, actor=self.first.agent))
        self.assertEqual((committed.status, replay.status, peer.status), ("COMPLETED", "COMPLETED", "COMPLETED"))
        abandoned = self.start_history([], [])
        TallySyncRun.objects.filter(sync_id=abandoned[0]).update(started_at=timezone.now() - timedelta(days=2))
        sweep_stale_runs(brand_id=self.brand.pk)
        self.assertEqual(TallySyncRun.objects.get(sync_id=abandoned[0]).status, "FAILED")
        stale = self.start_history([], [])
        _, result = self.race(lambda: advance_workspace_revision(tenant=self.brand, expected_revision=1),
                              lambda: self.endpoint(stale, "finalize"))
        self.assertIn(result.status_code, (404, 409))
        TallySyncRun.objects.filter(sync_id=stale[0]).update(started_at=timezone.now() - timedelta(days=2))
        sweep_stale_runs(brand_id=self.brand.pk)
        self.assertEqual(TallySyncRun.objects.get(sync_id=stale[0]).status, "RUNNING")
        self.assertEqual(self.customer_data().data["financial_vouchers"], [])
        print("PHASE9B_REJECTIONS " + json.dumps({"invalid_allocation_http": rejected.status_code,
            "staging_rolled_back": True, "publication_rolled_back": True, "old_scope_http": result.status_code,
            "duplicate_batch": True, "retained_history_after_failure": prior[0]}, default=str), flush=True)

    def test_publication_rechecks_current_customer_and_credential(self):
        invoices, _, bills = self.original()
        run = self.start_history(invoices, bills)
        self.assertEqual(self.batch(run, invoices, bills).status_code, 200)
        from apps.business.datasets import commercial_operation

        def review_customer():
            with commercial_operation(self.brand.pk):
                type(self.customer).objects.filter(pk=self.customer.pk).update(import_status="REVIEW")

        _, rejected = self.race(review_customer, lambda: self.endpoint(run, "finalize"))
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(self.customer_data().data["financial_vouchers"], [])
        type(self.customer).objects.filter(pk=self.customer.pk).update(import_status="ACTIVE")
        run = self.start_history(invoices, bills)
        self.assertEqual(self.batch(run, invoices, bills).status_code, 200)
        def rotate_connector():
            with commercial_operation(self.brand.pk):
                connector = type(self.first.agent).objects.get(pk=self.first.agent.pk)
                connector.issue_token()
                connector.save()

        def reject_old_credential():
            with self.assertRaises(PermissionDenied):
                finalize_sync(TallySyncRun.objects.get(sync_id=run[0]), actor=self.first.agent)

        self.race(rotate_connector, reject_old_credential)
        self.assertEqual(self.customer_data().data["financial_vouchers"], [])

    def test_protected_invoice_conflict_leaves_original_association_untouched(self):
        identity = str(uuid4())
        protected = TallyVoucher.objects.create(company=self.brand, connection=self.first, external_id=identity,
            reference_number="PHASE8-PROTECTED", voucher_number="OLD", is_optional=True, source_transport="SYNTHETIC")
        self.job.tally_voucher_identifier = identity
        self.job.reconciliation_details = {"voucher_id": protected.pk, "master_id": 73,
            "creation_receipt": {"synthetic": True, "master_id": 73}, "synthetic_claim": {"attempt": 1},
            "review_observation": {"outcome": "ACCOUNTING_DISCREPANCY"}}
        self.job.save(update_fields=["tally_voucher_identifier", "reconciliation_details"])
        review = TallyInvoiceSyncAction.objects.create(job=self.job, company=self.brand, connection=self.first, actor=self.admin,
            action="INVOICE_REVIEW_DECISION", previous_status=self.job.status, new_status=self.job.status,
            details={"decision": "KEEP_INVESTIGATING"})
        differing = self.make_voucher("CHANGED", "SALES", "100.00", [],
                                       voucher_guid=identity, reference_number=protected.reference_number)

        def fingerprint():
            self.invoice.refresh_from_db()
            self.stock.refresh_from_db()
            return {"invoice_sha256": canonical_hash(self.invoice.approved_tally_snapshot), "stock": self.stock.stock,
                    "price": str(self.stock.item_variant.item.price), "customer_id": self.invoice.customer_id,
                    "shipment_id": self.invoice.dispatch_order_id, "invoice_items": self.invoice.item_snapshot,
                    "order_sha256": canonical_hash(type(self.order).objects.values().get(pk=self.order.pk)),
                    "invoice_job_count": type(self.job).objects.count(), "ledger_job_count": TallyLedgerSyncJob.objects.count(),
                    "job_sha256": canonical_hash(type(self.job).objects.values().get(pk=self.job.pk)),
                    "voucher_sha256": canonical_hash(TallyVoucher.objects.values().get(pk=protected.pk)),
                    "review_sha256": canonical_hash(type(review).objects.values().get(pk=review.pk))}

        before = fingerprint()
        run, _ = self.complete([differing], [])
        retained = TallyVoucherVersion.objects.get(run__sync_id=run[0])
        self.assertEqual(retained.disposition, "HELD")
        self.assertEqual(retained.evidence["problem"], "protected_invoice_conflict")
        self.assertEqual(retained.voucher_id, protected.pk)
        self.assertEqual(fingerprint(), before)
        self.assertEqual(TallyVoucher.objects.filter(connection=self.first, external_id=identity).count(), 1)
        print("PHASE9B_PROTECTION " + json.dumps({"before": before, "after": fingerprint(),
            "held": retained.evidence["problem"], "additional_outbound_accounting_operations": 0}, default=str), flush=True)

    def windows_payload(self, start, vouchers, bills):
        capture = start[FINANCIAL]
        attributes = {key: capture[key] for key in ("company_guid", "period_start", "period_end", "accounting_date", "completeness")}
        attributes.update(type=capture["capture_type"], voucher_categories=",".join(capture["voucher_categories"]),
                          as_of=self.as_of.strftime("%Y-%m-%dT%H:%M:%S.%f") + "0+00:00")
        root = ElementTree.Element("STOCKFLOW_FINANCIAL_FIXTURE", attributes)
        rows = ElementTree.SubElement(root, "VOUCHERS")
        for row in vouchers:
            node = ElementTree.SubElement(rows, "VOUCHER", {key: str(value) for key, value in row.items() if key != "postings"})
            for posting in row["postings"]:
                post = ElementTree.SubElement(node, "POSTING", {key: str(value) for key, value in posting.items() if key != "allocations"})
                group = ElementTree.SubElement(post, "ALLOCATIONS")
                for allocation in posting["allocations"]:
                    ElementTree.SubElement(group, "ALLOCATION", allocation)
        bill_rows = ElementTree.SubElement(root, "BILLS")
        for row in bills:
            ElementTree.SubElement(bill_rows, "BILL", {key: value for key, value in row.items() if value is not None})
        project = Path(__file__).resolve().parents[3] / "tally-agent/tests/StockFlowTallyAgent.Tests/StockFlowTallyAgent.Tests.csproj"
        with TemporaryDirectory(prefix="stockflow-phase9b-") as directory:
            fixture, output = Path(directory) / "source.xml", Path(directory) / "payload.json"
            xml = ElementTree.tostring(root, encoding="unicode")
            fixture.write_text(xml, encoding="utf-8")
            finished = subprocess.run(["dotnet", "test", str(project), "--no-build", "--verbosity", "quiet",
                "--filter", "FullyQualifiedName~ActualVoucherHistoryContractRoundTrip"],
                env={**os.environ, "STOCKFLOW_PHASE9B_XML_PATH": str(fixture), "STOCKFLOW_PHASE9B_PAYLOAD_PATH": str(output),
                     "STOCKFLOW_RUN_LOCAL_TALLY_READONLY": "0"}, capture_output=True, text=True, timeout=90)
            self.assertEqual(finished.returncode, 0, finished.stdout + finished.stderr)
            generated = json.loads(output.read_text(encoding="utf-8"))
        self.assertEqual(generated["start"][FINANCIAL]["envelope_sha256"], sha256(xml.encode()).hexdigest())
        return generated
