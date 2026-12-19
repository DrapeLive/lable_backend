import os
import json
from datetime import timedelta
from hashlib import sha256
from types import SimpleNamespace
from unittest import mock, skipUnless
from uuid import uuid4

from django.db import transaction
from django.test import SimpleTestCase
from django.utils import timezone

from apps.business.datasets import advance_workspace_revision
from apps.business.models import Brand
from apps.business.test_commercial_relationships import accounting_fixture
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer

from .financial_capture import FINANCIAL
from .models import TallyAgent, TallyInvoiceSyncAction, TallyLedger, TallyLedgerSyncJob, TallyOutstandingSnapshot, TallySyncRun
from .serializers import FinancialRowSerializer
from .services import SyncConflict, canonical_hash, finalize_sync
from .switching_readiness import switching_readiness
from . import test_activation as fixtures


class FinancialAmountContractTests(SimpleTestCase):
    def test_bill_tracking_prefers_current_master_and_keeps_legacy_fallback(self):
        from . import ledger_outstandings

        with mock.patch.object(ledger_outstandings.TallyMasterCheckpoint.objects, "filter") as masters, \
                mock.patch.object(ledger_outstandings.TallySyncRequest.objects, "filter") as requests:
            master = SimpleNamespace(evidence={"records": {"ledger": {}}}, digest="manifest", source={"epoch": "source"})
            masters.return_value.first.return_value = master
            fallback = requests.return_value.order_by.return_value.values_list.return_value.first
            for observed, legacy, expected in ((False, True, "NON_BILL_WISE"), (True, False, "BILL_WISE"),
                                               (None, True, "BILL_WISE"), (None, None, "UNKNOWN")):
                with self.subTest(observed=observed, legacy=legacy):
                    master.evidence["records"]["ledger"]["bill_wise"] = observed
                    fallback.return_value = legacy
                    fallback.reset_mock()
                    self.assertEqual(ledger_outstandings.bill_tracking_mode(1, 3, "ledger"), expected)
                    self.assertEqual(fallback.call_count, int(observed is None))

    def test_exact_fixed_point_amounts_and_required_currency(self):
        row = {"ledger_guid": str(uuid4()), "currency": "INR", "balance_type": "DEBIT"}
        for value in ("75000.00", "-1.09", "0.00", "9999999999999999.99"):
            with self.subTest(value=value):
                self.assertTrue(FinancialRowSerializer(data={**row, "amount": value}).is_valid())
        for value in (None, "", "1.001", "10000000000000000", 1.25, "12 INR", "1,000.00", "1e2", "NaN", "Infinity", "1.0x"):
            with self.subTest(value=value):
                self.assertFalse(FinancialRowSerializer(data={**row, "amount": value}).is_valid())
        self.assertFalse(FinancialRowSerializer(data=row).is_valid())
        self.assertFalse(FinancialRowSerializer(data={**row, "currency": "", "amount": "0"}).is_valid())
        self.assertFalse(FinancialRowSerializer(data={**row, "currency": "JPY", "amount": "0"}).is_valid())


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires a disposable financial rehearsal")
class FinancialCaptureTests(fixtures.ActivationFixture):
    def setUp(self):
        super().setUp()
        self.as_of = timezone.now() - timedelta(minutes=30)

    def make_capture(self, *, count=1, completeness="COMPLETE", capture_type="OUTSTANDING", transport="XML", **overrides):
        self.as_of += timedelta(seconds=1)
        capture = {
            "protocol": "SYNTHETIC_FINANCE_V1", "company_guid": self.first.external_id, "capture_type": capture_type,
            "transport": transport, "completeness": completeness, "envelope_sha256": sha256(uuid4().bytes).hexdigest(),
            **overrides,
        }
        return {
            "tally_company_identifier": self.first.external_id, "source_snapshot_at": self.as_of.isoformat(),
            "expected_batches": 1, "total_ledger_count": count, FINANCIAL: capture,
        }

    def connector_post(self, path, payload=None, *, token=None):
        return self.connector_api(token or self.token).post(path, payload or {}, format="json", **headers(self.brand))

    def start(self, **options):
        payload = self.make_capture(**options)
        started = self.connector_post("/api/tally/sync/start/", payload)
        self.assertEqual(started.status_code, 201, started.data)
        return started.data["sync_id"], payload

    def row(self, amount="75000.00", kind="DEBIT", currency="INR", ledger=None, **extra):
        return {"ledger_guid": (ledger or self.ledger).external_id, "amount": amount,
                "balance_type": kind, "currency": currency, **extra}

    def batch(self, run, rows, **overrides):
        sync_id, payload = run
        capture = payload[FINANCIAL]
        return self.connector_post(f"/api/tally/sync/{sync_id}/ledgers/", {
            "batch_index": 0, "company_guid": capture["company_guid"],
            "envelope_sha256": capture["envelope_sha256"], "rows": rows, **overrides,
        })

    def endpoint(self, run, name):
        return self.connector_post(f"/api/tally/sync/{run[0]}/{name}/")

    def summary(self):
        result = self.admin_api().get("/api/tally/outstanding/summary/", **headers(self.brand))
        self.assertEqual(result.status_code, 200, result.data)
        return result.data

    def linked_customer(self, name):
        ledger = TallyLedger.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
            name=name, parent_group=self.group, is_customer=True, party_type="CUSTOMER")
        customer = Customer.objects.create(company=self.brand, dataset=self.a, name=name, source="TALLY", tally_ledger=ledger,
            tally_ancestry=[self.group.pk], import_status="ACTIVE", tally_synced_at=timezone.now())
        ledger.customer = customer
        ledger.save(update_fields=["customer"])
        return customer, ledger

    def test_independent_supplier_capture_reconciles_goods_payments_aging_and_zero(self):
        from datetime import date
        from decimal import Decimal
        from apps.business.datasets import operating_context
        from .models import TallyLedgerGroup, TallyMasterCheckpoint
        from .serializers import SupplierBalanceBatchSerializer
        from .supplier_finance import CATEGORIES
        from .test_voucher_history import VoucherHistoryTests

        group = TallyLedgerGroup.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
                                                name="Sundry Creditors")
        supplier, zero = [TallyLedger.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
                          name=name, parent_group=group, party_type="SUPPLIER") for name in ("Supplier A", "Supplier Zero")]
        self.counter = TallyLedger.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
                                                 name="Purchase and payment control")
        self.master = 10
        self.company = self.first.external_id
        self.allocation = lambda *args, **kwargs: VoucherHistoryTests.allocation(self, *args, **kwargs)
        prior = {**VoucherHistoryTests.bill(self, "Prior bill", "-40.00", ledger=supplier,
                                            due_date="2026-09-30"), "bill_date": "2026-09-23"}
        current = {**VoucherHistoryTests.bill(self, "Current bill", "-65.00", ledger=supplier,
                                              due_date="2026-10-18"), "bill_date": "2026-10-15"}
        vouchers = [VoucherHistoryTests.make_voucher(self, name, kind, amount, [
            self.allocation(amount, bill, classification),
        ], ledger=supplier) for name, kind, amount, bill, classification in [
            ("Purchase", "PURCHASE", "-100.00", current, "NEW_BILL"),
            ("Partial payment", "PAYMENT", "30.00", current, "AGAINST_BILL"),
            ("Return", "DEBIT_NOTE", "10.00", current, "AGAINST_BILL"),
            ("Charge", "CREDIT_NOTE", "-5.00", current, "AGAINST_BILL"),
            ("Advance", "PAYMENT", "20.00", None, "ADVANCE"),
        ]]
        categories = sorted(CATEGORIES)
        start = self.make_capture(count=2, capture_type="SUPPLIER_PAYABLES", voucher_categories=categories,
                                  bill_count=2, period_start="2026-10-01", period_end="2026-10-31",
                                  accounting_date="2026-11-01")
        start.update(expected_voucher_batches=1, total_voucher_count=5)
        scope = headers(self.brand)
        capture = start[FINANCIAL]
        envelope = {key: capture[key] for key in ("company_guid", "envelope_sha256")}
        ledger_page = {**envelope, "batch_index": 0, "rows": [
            self.row("-85.00", "CREDIT", ledger=supplier, opening_balance="-40.00", gross_payable="105.00",
                     gross_debit="20.00", on_account_payable="0.00", on_account_debit="20.00"),
            self.row("0.00", "ZERO", ledger=zero, opening_balance="0.00", gross_payable="0.00",
                     gross_debit="0.00", on_account_payable="0.00", on_account_debit="0.00"),
        ]}
        voucher_page = {**envelope, "batch_index": 0, "vouchers": vouchers, "bills": [prior, current]}
        ledger_input = SupplierBalanceBatchSerializer(data=ledger_page)
        self.assertTrue(ledger_input.is_valid(), ledger_input.errors)
        reference = {
            "scope": {"brand": self.brand.pk, "connection": self.first.pk, "dataset": self.a.pk,
                "revision": operating_context(self.brand.pk).provenance, "source_snapshot_at": self.as_of.isoformat(),
                **envelope, **{key: capture[key] for key in ("period_start", "period_end", "accounting_date",
                                                            "bill_count", "voucher_categories")}},
            "ledger_pages": [canonical_hash(ledger_input.validated_data)],
            "voucher_pages": [canonical_hash(voucher_page)],
        }
        report = "/api/tally/supplier-payables/"
        self.assertEqual(self.admin_api().get(report, **scope).data["availability"], "UNAVAILABLE")
        self.assertEqual(self.connector_post("/api/tally/sync/start/", start).status_code, 403)
        with self.settings(TALLY_SYNTHETIC_SUPPLIER_REFERENCE=reference):
            opened = self.connector_post("/api/tally/sync/start/", start)
            self.assertEqual(opened.status_code, 201, opened.data)
            run = opened.data["sync_id"], start
            url = f"/api/tally/sync/{run[0]}/"
            self.assertEqual(self.connector_post(url + "ledgers/", ledger_page).status_code, 200)
            staged = self.connector_post(url + "vouchers/", voucher_page)
            self.assertEqual(staged.status_code, 200, staged.data)
            self.assertTrue(self.connector_post(url + "vouchers/", voucher_page).data["duplicate"])
            self.assertEqual(self.admin_api().get(report, **scope).data["availability"], "UNAVAILABLE")
            done = self.endpoint(run, "finalize")
            self.assertEqual(done.status_code, 200, done.data)
        totals = self.admin_api().get(report, **scope).data["currencies"][0]
        self.assertEqual((totals["gross_payable"], totals["gross_debit"], totals["aging_overdue_1_30"]),
                         ("105.00", "20.00", "65.00"))
        details = self.admin_api().get(f"{report}{supplier.pk}/", **scope).data
        self.assertEqual((details["ledger"]["opening"], details["ledger"]["closing"]), ("-40.00", "-85.00"))
        bills = self.admin_api().get(f"{report}{supplier.pk}/", {"part": "bills"}, **scope).data["results"]
        self.assertEqual([row["bill_date"] for row in bills], [date(2026, 9, 23).isoformat(), date(2026, 10, 15).isoformat()])
        history = self.admin_api().get(f"{report}{supplier.pk}/", {"part": "vouchers"}, **scope).data["results"]
        self.assertEqual(sum(Decimal(row["supplier_posting_amount"]) for row in history), Decimal("-45.00"))
        self.assertEqual(self.admin_api().get(f"{report}{zero.pk}/", **scope).data["ledger"]["gross_payable"], "0.00")
        self.assertEqual(self.admin_api(self.agent.user).get(report, **scope).status_code, 403)
        publication = TallySyncRun.objects.get(sync_id=run[0])
        TallyMasterCheckpoint.objects.create(connection=self.first, workspace_revision=publication.workspace_revision,
            baseline=publication, publication=publication, component="ledgers", source={"epoch": "fixture"}, cursor=0,
            evidence={"usable": {ledger.external_id.replace("-", ""): True for ledger in (supplier, zero)},
                      "records": {ledger.external_id: {"bill_wise": True} for ledger in (supplier, zero)}}, digest="c" * 64)
        projection = "/api/sync/snapshot/"
        params = {"entity": "supplier-finance", "protocol": 2}
        initial = self.admin_api().get(projection, params, **scope)
        self.assertEqual(initial.status_code, 200, initial.data)
        rows = {row["id"]: row for row in initial.data["rows"]}
        self.assertEqual(rows[supplier.pk]["overview"]["ledger"]["gross_payable"], "105.00")
        self.assertEqual(rows[supplier.pk]["overview"]["aging"]["OVERDUE_1_30"], "65.00")
        self.assertEqual(rows[supplier.pk]["bill_count"], 2)
        self.assertEqual(rows[zero.pk]["overview"]["ledger"]["gross_payable"], "0.00")
        self.assertEqual(rows[zero.pk]["bill_count"], 0)
        self.assertEqual(self.admin_api(self.agent.user).get(projection, params, **scope).status_code, 403)
        self.assertEqual(self.summary()["availability"], "UNAVAILABLE")
        zero.party_type = "OTHER"
        zero.save(update_fields=["party_type"])
        self.assertEqual(self.admin_api().get(report, **scope).data["availability"], "UNAVAILABLE")

    def test_financial_publication_preserves_last_verified_capture(self):
        self.job.reconciliation_details = {"creation_receipt": {"synthetic": True, "master_id": 73}}
        self.job.save(update_fields=["reconciliation_details"])
        review = TallyInvoiceSyncAction.objects.create(job=self.job, company=self.brand, connection=self.first, actor=self.admin,
            action="INVOICE_REVIEW_DECISION", previous_status=self.job.status, new_status=self.job.status,
            details={"decision": "KEEP_INVESTIGATING"})
        before = self.preservation(review)
        empty = self.summary()
        self.assertEqual(empty["availability"], "UNAVAILABLE")
        self.assertIsNone(empty["total_receivable"])
        with self.settings(TALLY_FINANCIAL_STALE_MINUTES=15):
            opened = self.start()
            self.assertEqual(self.batch(opened, [self.row()]).status_code, 200)
            self.assertFalse(self.summary()["has_current_snapshot"])
            first = self.endpoint(opened, "finalize")
            self.assertEqual(first.status_code, 200, first.data)
            self.assertEqual(self.endpoint(opened, "finalize").data, first.data)
            original = self.summary()
            self.assertTrue(original["is_stale"])
        self.assertEqual(original["total_receivable"], "75000.00")
        self.assertEqual(original["currency"], "INR")
        usd_customer, usd_ledger = self.linked_customer("USD buyer")
        unobserved, _ = self.linked_customer("Unobserved buyer")
        unavailable = self.admin_api().get(f"/api/tally/customers/{unobserved.pk}/outstanding/", **headers(self.brand))
        self.assertEqual(unavailable.status_code, 200, unavailable.data)
        self.assertIsNone(unavailable.data["receivable_amount"])
        self.assertEqual(unavailable.data["availability"], "UNAVAILABLE")
        attempts = {}
        failed = self.start()
        self.assertEqual(self.endpoint(failed, "fail").status_code, 200)
        attempts["failed"] = self.summary()
        for label, row in (
            ("missing", {key: value for key, value in self.row().items() if key != "amount"}),
            ("malformed", self.row("invalid")),
            ("missing_currency", {key: value for key, value in self.row().items() if key != "currency"}),
            ("sign_conflict", self.row("-75000.00")),
            ("missing_sign", {key: value for key, value in self.row().items() if key != "balance_type"}),
        ):
            with self.subTest(label=label):
                attempt = self.start()
                rejected = self.batch(attempt, [row])
                self.assertEqual(rejected.status_code, 400, rejected.data)
                self.assertEqual(self.endpoint(attempt, "finalize").status_code, 409)
                attempts[label] = {"rejected_http": rejected.status_code, **self.summary()}
                expected_problem = ("currency_unverified" if label == "missing_currency" else
                                    "sign_unverified" if label in {"sign_conflict", "missing_sign"} else
                                    "invalid_financial_batch")
                self.assertEqual(attempts[label]["latest_attempt"]["diagnostic"], expected_problem)
                self.assertEqual(attempts[label]["latest_attempt"]["status"], "FAILED")
        contradictory = self.start()
        self.assertEqual(self.batch(contradictory, [self.row()]).status_code, 200)
        self.assertEqual(self.batch(contradictory, [self.row("malformed")]).status_code, 400)
        self.assertEqual(self.endpoint(contradictory, "finalize").status_code, 409)
        attempts["invalid_after_complete_transport"] = self.summary()
        for label, options in (
            ("incomplete", {"completeness": "INCOMPLETE"}),
            ("ambiguous", {"completeness": "AMBIGUOUS"}),
            ("unsupported_transport", {"completeness": "UNSUPPORTED", "transport": "ODBC"}),
            ("missing_batch", {}),
        ):
            attempt = self.start(**options)
            blocked = self.endpoint(attempt, "finalize")
            self.assertEqual(blocked.status_code, 409, blocked.data)
            attempts[label] = {"rejected_http": blocked.status_code, **self.summary()}
        foreign = Brand.objects.create(name="Other financial tenant")
        _, foreign_connection, _ = accounting_fixture(foreign)
        foreign_ledger = TallyLedger.objects.create(company=foreign, connection=foreign_connection, external_id=str(uuid4()),
            name=self.ledger.name, is_customer=True, party_type="CUSTOMER")
        rejected = self.batch(self.start(), [self.row(ledger=foreign_ledger)])
        self.assertEqual(rejected.status_code, 400, rejected.data)
        attempts["foreign_ledger"] = {"rejected_http": rejected.status_code, **self.summary()}
        self.assertTrue(all(result["total_receivable"] == "75000.00" for result in attempts.values()))
        self.assertTrue(all(result["snapshots"][0]["id"] == original["snapshots"][0]["id"] for result in attempts.values()))

        replacement = self.start(count=2)
        rows = [self.row("0.00", "ZERO"), self.row("-50.25", "CREDIT", "USD", usd_ledger,
                                                base_amount="-2000.25", base_currency="INR")]
        self.assertEqual(self.batch(replacement, rows).status_code, 200)
        self.assertTrue(self.batch(replacement, rows).data["duplicate"])
        self.assertEqual(self.batch(replacement, [self.row("1.00"), rows[1]]).status_code, 409)
        self.assertEqual(self.summary()["total_receivable"], "75000.00")
        self.assertEqual(self.endpoint(replacement, "finalize").status_code, 200)
        final = self.summary()
        self.assertIsNone(final["total_receivable"])
        self.assertCountEqual(final["totals_by_currency"], [
            {"currency": "INR", "receivable": "0.00", "credit": "0.00"},
            {"currency": "USD", "receivable": "0.00", "credit": "50.25"},
        ])
        zero = self.admin_api().get(f"/api/tally/customers/{self.customer.pk}/outstanding/", **headers(self.brand))
        self.assertEqual(zero.data["receivable_amount"], "0.00")
        assigned = self.admin_api(self.agent.user).get("/api/tally/outstanding/agent/", **headers(self.brand))
        self.assertEqual(assigned.status_code, 200, assigned.data)
        self.assertEqual(assigned.data["ledger_count"], 2)
        unassigned = fixtures.user(self.brand, "no-financial-assignment", role="AGENT")
        fixtures.Agent.objects.create(user=unassigned)
        result = self.admin_api(unassigned).get("/api/tally/outstanding/agent/", **headers(self.brand))
        self.assertEqual(result.data["ledger_count"], 0)
        foreign_actor = fixtures.user(foreign, "foreign-finance")
        denied = self.admin_api(foreign_actor).get(f"/api/tally/customers/{self.customer.pk}/outstanding/", **headers(foreign))
        self.assertIn(denied.status_code, (403, 404))
        readiness = switching_readiness(actor_id=self.admin.pk, brand_id=self.brand.pk)
        self.assertTrue(any(row["code"] == "OUTSTANDING_BALANCE_RECORD" for row in readiness["informational"]))
        self.assertNotIn("OUTSTANDING_BALANCE_RECORD", {row["code"] for row in readiness["operational"]})
        self.assertEqual(self.preservation(review), before)
        self.assertEqual(TallyOutstandingSnapshot.objects.get(pk=original["snapshots"][0]["id"]).status, "SUPERSEDED")
        retained_run = TallySyncRun.objects.get(sync_id=replacement[0])
        current_scope = {key: value for key, value in retained_run.snapshot.reconciliation[FINANCIAL].items()
                         if key != "credential_sha256"}
        stale = self.start()
        self.assertEqual(self.batch(stale, [self.row()]).status_code, 200)
        _, stale_result = self.race(
            lambda: advance_workspace_revision(tenant=self.brand, expected_revision=1),
            lambda: self.endpoint(stale, "finalize"),
        )
        self.assertIn(stale_result.status_code, (404, 409))
        self.assertFalse(self.summary()["has_current_snapshot"])
        self.assertEqual(self.preservation(review), before)
        print("PHASE9A_FINANCIAL " + json.dumps({
            "verified_scope": current_scope, "initial_verified": original, "failed_attempts": attempts,
            "no_prior_evidence": unavailable.data, "explicit_zero_record": zero.data, "published_currency_groups": final,
            "debit_source": self.row(), "credit_source": rows[1], "assigned_customer_id": usd_customer.pk,
            "duplicate_finalization": first.data, "stale_generation_rejected_http": stale_result.status_code,
            "preserved": before, "preserved_after": self.preservation(review), "additional_outbound_operations": 0,
        }, default=str), flush=True)

    def preservation(self, review):
        self.job.refresh_from_db()
        self.stock.refresh_from_db()
        self.invoice.refresh_from_db()
        review.refresh_from_db()
        return {
            "stock": self.stock.stock, "price": str(self.stock.item_variant.item.price),
            "customer_id": self.invoice.customer_id, "shipment_id": self.invoice.dispatch_order_id,
            "invoice_id": self.invoice.pk, "reservation": self.order.reservation_snapshot,
            "invoice_sha256": canonical_hash(self.invoice.approved_tally_snapshot),
            "creation_receipt": self.job.reconciliation_details["creation_receipt"], "review": review.details,
            "invoice_attempts": self.job.attempt_count, "ledger_jobs": TallyLedgerSyncJob.objects.count(),
        }

    def test_company_scope_and_atomic_publication_races(self):
        for wrong in (str(uuid4()), str(uuid4()).replace("-", "")[:7], "00000000-0000-0000-0000-000000000000"):
            start = self.connector_post("/api/tally/sync/start/", self.make_capture(company_guid=wrong))
            self.assertEqual(start.status_code, 400, start.data)
        missing = self.make_capture()
        missing[FINANCIAL].pop("company_guid")
        self.assertEqual(self.connector_post("/api/tally/sync/start/", missing).status_code, 400)
        mixed = self.start()
        self.assertEqual(self.batch(mixed, [self.row()], company_guid=str(uuid4())).status_code, 400)
        self.assertEqual(self.endpoint(mixed, "finalize").status_code, 409)
        earlier, newer = self.start(), self.start()
        with mock.patch("apps.tally.models.TallySyncBatch.objects.create", side_effect=RuntimeError("financial batch persistence")):
            self.assertEqual(self.batch(newer, [self.row()]).status_code, 500)
        self.assertFalse(TallySyncRun.objects.get(sync_id=newer[0]).snapshot.customer_outstandings.exists())
        for run in (earlier, newer):
            self.assertEqual(self.batch(run, [self.row()]).status_code, 200)
        new_run = TallySyncRun.objects.get(sync_id=newer[0])
        earlier_run = TallySyncRun.objects.get(sync_id=earlier[0])
        with mock.patch("apps.tally.models.TallySyncRun.save", side_effect=RuntimeError("finalization status")):
            with self.assertRaisesMessage(RuntimeError, "finalization status"):
                finalize_sync(new_run, actor=self.first.agent)
        self.assertFalse(self.summary()["has_current_snapshot"])
        self.assertEqual(TallyOutstandingSnapshot.objects.get(sync_run=new_run).status, "PENDING")

        def reject_stale():
            with self.assertRaises(SyncConflict):
                finalize_sync(earlier_run, actor=self.first.agent)

        _, _ = self.race(lambda: finalize_sync(new_run, actor=self.first.agent), reject_stale)
        self.assertEqual(self.summary()["total_receivable"], "75000.00")
        rerun_a, rerun_b = self.race(
            lambda: finalize_sync(new_run, actor=self.first.agent),
            lambda: finalize_sync(new_run, actor=self.first.agent),
        )
        self.assertEqual((rerun_a.status, rerun_b.status), ("COMPLETED", "COMPLETED"))
        old_credential = self.start()
        with transaction.atomic():
            TallyAgent.objects.filter(pk=self.first.agent.pk).update(is_preparation_only=True)
            self.assertIn(self.connector_post("/api/tally/sync/start/", self.make_capture()).status_code, (400, 401, 403, 404))
            transaction.set_rollback(True)
        replacement_token = self.first.agent.issue_token()
        self.first.agent.save()
        denied = self.connector_post(f"/api/tally/sync/{old_credential[0]}/finalize/", token=replacement_token)
        self.assertEqual(denied.status_code, 403, denied.data)

    def test_ledger_balance_is_separate_and_missing_opening_retains_evidence(self):
        earlier = self.start(capture_type="LEDGER_BALANCE")
        self.assertEqual(self.batch(earlier, [self.row("100.00", opening_balance="12.30")]).status_code, 200)
        self.assertEqual(self.endpoint(earlier, "finalize").status_code, 200)
        later = self.start(capture_type="LEDGER_BALANCE")
        self.assertEqual(self.batch(later, [self.row("-20.15", "CREDIT")]).status_code, 200)
        self.assertEqual(self.endpoint(later, "finalize").status_code, 200)
        self.assertFalse(self.summary()["has_current_snapshot"])
        response = self.admin_api().get(f"/api/tally/ledgers/{self.ledger.pk}/", **headers(self.brand))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["opening_balance"], "12.30")
        self.assertEqual(response.data["signed_closing_balance"], "-20.15")
        self.assertIsNone(response.data["outstanding"])
        self.assertIsNone(response.data["bills"])
        self.ledger.refresh_from_db()
        self.assertIsNone(self.ledger.opening_balance)
        empty = self.start(count=0)
        self.assertEqual(self.batch(empty, []).status_code, 200)
        self.assertEqual(self.endpoint(empty, "finalize").status_code, 200)
        self.assertEqual(self.summary()["availability"], "VERIFIED_EMPTY")
        self.assertIsNone(self.summary()["total_receivable"])
