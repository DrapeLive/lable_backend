import os
from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from types import SimpleNamespace
from time import perf_counter
from unittest import mock, skipUnless
from uuid import UUID, uuid4

from django.db import connection, transaction
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.business.test_phase_one_cutover import headers
from apps.business.datasets import advance_workspace_revision, operating_context
from . import actual_financial as actual, routine_financial
from .contention_rehearsal import commit_while_held
from .financial_capture import FINANCIAL
from .models import (
    TallyFinancialCheckpoint, TallyInvoiceSyncJob, TallyLedger, TallyMasterCheckpoint, TallyOutstandingSnapshot,
    TallySyncRequest, TallySyncRun, TallyVoucher, TallyVoucherType, TallyVoucherVersion,
)
from .serializers import (
    ActualLedgerBalanceBatchInput, ActualVoucherBatchInput,
    OfficialOutstandingBatchInput, SyncStartSerializer,
)
from .services import SyncConflict, canonical_hash, finalize_sync, start_sync
from .test_activation import ActivationFixture
from . import test_financial_capture as finance_tests
from .voucher_history import _json


class NativeSettlementEvidenceTests(SimpleTestCase):
    def test_no_change_receipt_finishes_the_window_and_replays_only_at_the_same_checkpoint(self):
        from rest_framework.exceptions import PermissionDenied
        from . import fleet

        authority = SimpleNamespace(pk=7)
        checkpoint = SimpleNamespace(publication_id=11)
        intent = {"authority": authority.pk, "started_at": timezone.now().isoformat()}
        window = {routine_financial.CONNECTED: True, "verification_intent": intent}
        state = SimpleNamespace(connection=object(), connection_id=3, installations={"installation": {"window": window}},
                                pause={}, save=mock.Mock())
        scope = {"manual_customer_refresh": {"installation": "installation"}}
        envelope = {"observation": {"to": "2026-12-14"}}
        submit = SimpleNamespace(data={"action": "routine_finance_submit", "envelope": envelope,
                                       "finish_no_change": True}, auth=object())
        with mock.patch.object(actual, "require_actual", return_value=scope), mock.patch.object(
            fleet, "published_window", return_value=object(),
        ), mock.patch.object(fleet, "require_window"), mock.patch.object(
            routine_financial, "company_authority", return_value=authority,
        ), mock.patch.object(routine_financial, "_checkpoint", return_value=checkpoint), mock.patch.object(
            routine_financial, "connected_plan", return_value={"no_change": True},
        ) as verify:
            for _ in range(2):
                self.assertEqual(routine_financial.connector_action(state, "installation", submit),
                                 {"accepted": True, "no_change": True})
            verify.assert_called_once()
            self.assertEqual(window["verified_financial_through"], "2026-12-14")
            self.assertTrue(intent["finished"])
            checkpoint.publication_id = 12
            with self.assertRaises(PermissionDenied):
                routine_financial.connector_action(state, "installation", submit)

    def test_verified_settlements_distinguish_zero_net_from_zero_pending(self):
        from .ledger_outstandings import inactive_ledgers

        def version(day, ledger, kind, bill_id, amount, bill_date="2026-05-01"):
            return ("VERIFIED", {"voucher_date": day, "accounting_effect": "POSTED", "postings": [{"ledger_guid": ledger,
                "currency": "INR", "amount": amount, "allocations": [{"bill_id": bill_id, "bill_date": bill_date,
                    "bill_type": kind, "amount": amount, "currency": "INR"}]}]})

        rows = [
            version("2026-05-01", "fully-settled", "New Ref", "12", "-100.00"),
            version("2026-05-02", "fully-settled", "Agst Ref", "12", "40.00"),
            version("2026-05-03", "fully-settled", "Agst Ref", "12", "60.00"),
            version("2026-05-01", "offsetting", "New Ref", "1", "-100.00"),
            version("2026-05-01", "offsetting", "Advance", "2", "100.00"),
            version("2026-05-14", "carried-forward", "Agst Ref", "3", "100.00", "2026-03-14"),
            version("2026-05-01", "on-account", "New Ref", "4", "-100.00"),
            version("2026-05-02", "on-account", "On Account", "4", "100.00"),
            version("2026-05-01", "no-native-key", "New Ref", "", "50.00"),
        ]
        candidates = {row["postings"][0]["ledger_guid"] for _, row in rows} | {"new-inactive"}
        settled = set()
        inactive = inactive_ledgers(iter(rows), len(rows), "2026-04-01", "2026-12-14", candidates,
                                    settled=settled, currency="INR")
        self.assertEqual(inactive, {"new-inactive"})
        self.assertEqual(settled, {"fully-settled"})
        settled.clear()
        self.assertEqual(inactive_ledgers(iter(rows), len(rows) + 1, "2026-04-01", "2026-12-14", candidates,
                                         settled=settled, currency="INR"), set())
        self.assertEqual(settled, set())

    def test_outstanding_dependencies_follow_only_changed_posting_ledgers(self):
        from .ledger_outstandings import voucher_dependencies

        party = {"ledger_guid": "first", "amount": "50.00", "currency": "INR", "allocations": [{"bill_id": "1"}]}
        bank = {"ledger_guid": "bank", "amount": "-50.00", "currency": "INR", "allocations": []}
        original = {"accounting_effect": "POSTED", "voucher_date": "2026-11-01", "postings": [party, bank]}
        moved = {**original, "postings": [bank, {**party, "ledger_guid": "second"}]}
        self.assertEqual(voucher_dependencies(original, moved), {"first", "second"})
        self.assertEqual(voucher_dependencies(original, {**original, "postings": [bank, party]}), set())
        changed_bill = {**original, "postings": [bank, {**party, "allocations": [{"bill_id": "2"}]}]}
        self.assertEqual(voucher_dependencies(original, changed_bill), {"first"})
        self.assertEqual(voucher_dependencies(original, {**original, "voucher_date": "2026-10-30"}), {"first", "bank"})
        for state in ("OPTIONAL", "CANCELLED", "DELETED"):
            terminal = {"state": state, "voucher_date": original["voucher_date"], "postings": original["postings"]}
            self.assertEqual(voucher_dependencies(original, terminal), {"first", "bank"})
            self.assertEqual(voucher_dependencies(terminal, original), {"first", "bank"})

    def test_inactivity_needs_all_verified_versions_and_excludes_any_posted_activity(self):
        from .ledger_outstandings import inactive_ledgers

        candidates = {"new-customer", "new-supplier", "settled", "offsetting", "cancelled", "optional"}
        posted = [{"ledger_guid": key, "amount": amount} for key in ("settled", "offsetting") for amount in ("-40.00", "40.00")]
        movement = {"voucher_date": "2026-05-01", "accounting_effect": "POSTED", "postings": posted}
        inactive = {**movement, "accounting_effect": "NON_ACCOUNTING", "postings": [
            {"ledger_guid": "cancelled"}, {"ledger_guid": "optional"},
        ]}
        rows = [("VERIFIED", movement), ("VERIFIED", inactive)]

        def classify(versions, count):
            return inactive_ledgers(iter(versions), count, "2026-04-01", "2026-12-13", candidates)

        self.assertEqual(classify(rows, 2), {"new-customer", "new-supplier", "cancelled", "optional"})
        new_voucher = {**movement, "postings": [{"ledger_guid": "new-customer", "amount": "-5.00"}]}
        self.assertEqual(classify(rows + [("VERIFIED", new_voucher)], 3), {"new-supplier", "cancelled", "optional"})
        self.assertEqual(classify(rows, 3), set())
        self.assertEqual(classify(rows + [("HELD", new_voucher)], 3), set())
        self.assertEqual(classify(rows + [("VERIFIED", {**movement, "voucher_date": "2026-12-14"})], 3), set())

    def test_same_marker_allocation_enrichment_preserves_the_posting_and_bounds_settlement_links(self):
        from .financial_reporting import bill_settlements, scoped_settlement_observations

        ledger = "party-one"
        original = {"voucher_guid": "source-voucher", "voucher_type": "Receipt", "reference_number": "",
                    "voucher_date": "2026-09-10", "state": "REGULAR", "accounting_effect": "POSTED",
                    "base_currency": "INR", "postings": [{"ledger_guid": ledger, "amount": "40.00",
                        "is_deemed_positive": False, "currency": None, "allocations": [
                            {"bill_id": "", "bill_date": None, "bill_reference": "Same across years",
                             "bill_type": "Agst Ref", "currency": None, "amount": "40.00"},
                        ]}]}
        enriched = deepcopy(original)
        enriched["allocation_details_observed"] = True
        allocation = enriched["postings"][0]["allocations"][0]
        allocation.update(bill_id="2537", bill_date="2026-09-01", due_date="2026-09-30")
        self.assertTrue(actual._allocation_details_enrichment(original, enriched))
        allocation["amount"] = "-0.01"
        self.assertFalse(actual._allocation_details_enrichment(original, enriched))

        epoch = "verified-epoch"
        voucher = {"source_epoch": epoch, "ledger_guid": ledger, "state": "REGULAR",
                   "voucher_guid": original["voucher_guid"], "voucher_type": "Receipt",
                   "voucher_number": "590", "voucher_date": "2026-09-10",
                   "allocation_observations": [{"bill_id": "2537", "bill_date": "2026-09-01",
                       "bill_type": "Agst Ref", "bill_reference": "Same across years", "amount": "40.00", "currency": "INR"}]}
        bills = {"ledger_guid": ledger, "native_bill_id": "2537", "bill_date": "2026-09-01",
                 "bill_reference": "Same across years", "currency": "INR", "as_of": "2026-09-30"}
        related = scoped_settlement_observations([
            voucher, {**voucher, "ledger_guid": "other party"}, {**voucher, "source_epoch": "older epoch"},
            {**voucher, "voucher_date": "2026-10-01"}, {**voucher, "state": "CANCELLED"},
        ])
        applied, = bill_settlements(bills, epoch, related)
        self.assertEqual(applied["voucher_number"], "590")
        self.assertFalse(bill_settlements({**bills, "bill_date": "2025-09-01"}, epoch, related))
        self.assertFalse(bill_settlements({**bills, "native_bill_id": None}, epoch, related))

class InvoiceVoucherProjectionTests(ActivationFixture):
    create_financial_history = False

    def test_latest_published_identity_does_not_rewrite_creation(self):
        if connection.vendor != "postgresql":
            self.skipTest("Published versions use PostgreSQL DISTINCT ON.")
        brand, company = self.brand, self.first
        revision = operating_context(brand.pk).revision
        now = timezone.now()
        epoch = str(uuid4())
        guid = str(uuid4())
        identity = f"{guid}-0000001f"
        job = SimpleNamespace(verified_at=now, company_id=brand.pk, connection_id=company.pk,
            tally_voucher_identifier=identity, workspace_revision=revision, invoice_snapshot={"source_epoch": epoch},
            reconciliation_details={"creation_receipt": {"company_guid": guid, "master_id": 31}})

        def publish(state, offset, *, source=epoch, native_id=identity, disposition="VERIFIED"):
            stamp = now + timedelta(seconds=offset)
            run = TallySyncRun.objects.create(company=brand, connection=company,
                source_snapshot_at=stamp, status="COMPLETED", workspace_revision=revision)
            TallyOutstandingSnapshot.objects.create(company=brand, connection=company, sync_run=run,
                snapshot_at=stamp, status="COMPLETE", reconciliation={"verified": True,
                    FINANCIAL: {"source_epoch": source, "protocol": actual.PROTOCOL}})
            TallyVoucherVersion.objects.create(run=run, external_id=native_id, disposition=disposition,
                evidence={"company_guid": guid, "master_id": 31, "state": state,
                          "voucher_number": "S-31", "voucher_date": "2026-12-13"})

        publish("REGULAR", 1)
        publish("CANCELLED", 2, source=str(uuid4()))
        publish("DELETED", 3, native_id=f"{guid}-00000020")
        self.assertEqual(actual.current_invoice_voucher(job)["state"], "REGULAR")
        publish("OPTIONAL", 4)
        self.assertEqual(actual.current_invoice_voucher(job)["state"], "OPTIONAL")
        publish("CANCELLED", 5)
        self.assertEqual(actual.current_invoice_voucher(job)["state"], "CANCELLED")
        publish("DELETED", 6, disposition="HELD")
        self.assertIsNone(actual.current_invoice_voucher(job))
        publish("DELETED", 7)
        self.assertEqual(actual.current_invoice_voucher(job)["state"], "DELETED")


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires disposable PostgreSQL")
@override_settings(TALLY_OUTBOUND_WRITES_ENABLED=False, TALLY_TEST_IMPORT_ENABLED=False,
                   TALLY_OPTIONAL_VOUCHER_ENABLED=False, TALLY_LEGACY_SYNC_ENABLED=False,
                   TALLY_INVOICE_WRITES_ENABLED=False, TALLY_LEDGER_WRITES_ENABLED=False)
class ActualFinancialTests(ActivationFixture):
    create_financial_history = False
    connector_post = finance_tests.FinancialCaptureTests.connector_post
    linked_customer = finance_tests.FinancialCaptureTests.linked_customer
    summary = finance_tests.FinancialCaptureTests.summary

    def setUp(self):
        super().setUp()
        self.first.refresh_from_db()
        self.company = str(self.first.dataset_observed_guid)
        self.ledger.external_id = self.company + "-00000001"
        self.ledger.save(update_fields=["external_id"])
        self.counter = TallyLedger.objects.create(company=self.brand, connection=self.first, name="Counter",
            external_id=self.company + "-00000002")
        self.scope = {
            "database": connection.settings_dict["NAME"], "connection": self.first.pk,
            "company_guid": self.company, "agent": self.first.agent.pk, "dataset": self.a.pk,
            "workspace_revision": operating_context(self.brand.pk).provenance, "epoch": str(uuid4()),
        }
        self.clock = timezone.now() - timedelta(minutes=5)

    def prepare(self, kind, records, *, movement_currency=None, period_end="2026-11-01",
                movement_base=None, census_digest=None, movement_balances=None):
        self.clock += timedelta(seconds=1)
        history = kind == actual.HISTORY
        capture = {
            "protocol": actual.PROTOCOL, "company_guid": self.company, "capture_type": kind,
            "transport": "XML", "completeness": "COMPLETE", "accounting_date": period_end,
            "envelope_sha256": canonical_hash(records),
        }
        if history or kind == actual.LEDGER_BALANCE:
            capture.update(period_start="2026-04-01", period_end=period_end)
        if kind == actual.LEDGER_BALANCE:
            capture["base_currency"] = "INR"
        if movement_currency:
            capture.update(voucher_scope=actual.POSTED_MOVEMENTS, base_currency=movement_currency)
        if movement_base:
            capture.update(movement_base=str(movement_base), envelope_sha256=census_digest,
                           movement_balances=movement_balances)
        body = {
            "tally_company_identifier": self.company, "sync_id": str(uuid4()), "source_snapshot_at": self.clock.isoformat(),
            "expected_batches": int(not history), "total_ledger_count": len(records) if not history else 0,
            "expected_voucher_batches": int(history), "total_voucher_count": len(records) if history else 0,
            FINANCIAL: capture,
        }
        batch = {"batch_index": 0, "company_guid": self.company, "envelope_sha256": capture["envelope_sha256"],
                 "vouchers" if history else "rows": records}
        batch_types = {actual.HISTORY: ActualVoucherBatchInput, actual.OUTSTANDING: OfficialOutstandingBatchInput,
                       actual.LEDGER_BALANCE: ActualLedgerBalanceBatchInput}
        serializer = batch_types[kind](data=batch)
        serializer.is_valid(raise_exception=True)
        start = SyncStartSerializer(data=body)
        start.is_valid(raise_exception=True)
        approved = start.validated_data
        expected = (actual.voucher_batch if history else actual.ledger_batch)(serializer.validated_data)
        scope = {**self.scope, "financial_approvals": {capture.get("voucher_scope", kind): {
            "reference_sha256": "a" * 64, "batch_sha256": [canonical_hash(expected)],
            "manifest": _json({"capture": approved[FINANCIAL], "sync_id": approved["sync_id"],
                "source_snapshot_at": approved["source_snapshot_at"], "ledger_batches": approved["expected_batches"],
                "ledger_count": approved["total_ledger_count"], "voucher_batches": approved["expected_voucher_batches"],
                "voucher_count": approved["total_voucher_count"]}),
        }}}
        return scope, body, batch, f"/api/tally/sync/{body['sync_id']}"

    def voucher_row(self):
        allocation = {"bill_id": "77", "bill_reference": "shared", "bill_type": "Agst Ref",
                      "bill_date": "2026-09-01", "amount": "-5.00", "currency": "INR"}
        debit = {"ledger_guid": self.ledger.external_id, "amount": "-10.00", "currency": "INR",
                 "is_deemed_positive": False, "allocations": [allocation, deepcopy(allocation)]}
        credit = {"ledger_guid": self.counter.external_id, "amount": "20.00", "currency": "INR",
                  "is_deemed_positive": True, "allocations": []}
        return {"voucher_guid": self.company + "-000001ab", "master_id": 31, "alter_id": 73,
                "voucher_date": "2026-09-01", "voucher_type": "Journal", "voucher_number": "duplicate-number",
                "reference_number": "", "party_ledger_guid": self.ledger.external_id, "state": "REGULAR",
                "accounting_effect": "POSTED", "postings": [debit, deepcopy(debit), credit]}

    def test_initial_connected_finance_reconciles_and_publishes_without_existing_checkpoint(self):
        for with_voucher in (True, False):
            with self.subTest(with_voucher=with_voucher), transaction.atomic():
                self.check_initial_connected_finance(with_voucher)
                transaction.set_rollback(True)

    def test_reactivated_company_publishes_existing_voucher_in_new_revision(self):
        self.check_initial_connected_finance(True, reactivation=True)

    def test_initial_finance_stages_and_replays_a_company_above_the_single_packet_limits(self):
        revision = self.scope["workspace_revision"]
        voucher_type = TallyVoucherType.objects.create(company=self.brand, connection=self.first,
            external_id=self.company + "-00000010", name="Journal")
        master_run = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=revision, source_snapshot_at=self.clock, status="COMPLETED")
        extra = TallyLedger.objects.bulk_create([
            TallyLedger(company=self.brand, connection=self.first, name=f"Test ledger {key}",
                        external_id=f"{self.company}-{key:08x}") for key in range(200, 299)
        ])
        ledgers = [self.ledger, self.counter, *extra]
        for component, ids in (("ledgers", [ledger.external_id for ledger in ledgers]),
                               ("voucher_types", [voucher_type.external_id])):
            TallyMasterCheckpoint.objects.create(connection=self.first, workspace_revision=revision, component=component,
                baseline=master_run, publication=master_run, source={"epoch": self.scope["epoch"]}, cursor=0,
                evidence={"records": dict.fromkeys(ids, {})}, digest="a" * 64)
        today = timezone.localdate()
        voucher = {**self.voucher_row(), "voucher_date": today.isoformat(), "state": "OPTIONAL",
                   "accounting_effect": "NON_ACCOUNTING", "postings": []}
        rows = [{**voucher, "voucher_guid": f"{self.company}-{key:08x}", "master_id": key} for key in range(1, 1002)]
        posted = self.voucher_row()
        rows[0].update(state="REGULAR", accounting_effect="POSTED", postings=[
            {**post, "allocations": []} for post in posted["postings"]
        ])
        rows[1].update(state="CANCELLED")
        balances = [{"ledger_guid": ledger.external_id, "opening": "0.00", "report_sha256": "a" * 64,
                     "months": [{"debit": "0.00", "credit": "0.00", "closing": "0.00"}]} for ledger in ledgers]
        balances[0].update(opening="-5.00", months=[{"debit": "-20.00", "credit": "0.00", "closing": "-25.00"}])
        balances[1].update(opening="5.00", months=[{"debit": "0.00", "credit": "20.00", "closing": "25.00"}])
        fields = ("voucher_guid", "master_id", "alter_id", "voucher_date", "voucher_type", "state")
        census = canonical_hash([[row[key] for key in fields] for row in rows])
        decision = SimpleNamespace(pk=99, details={"scope": {"company_guid": self.company},
                                                  "authorization": "enrolled_company"})
        intent = {"initial": True, "initial_paged": True, "connected": True, "request": 123, "nonce": str(uuid4()),
                  "sync_id": str(uuid4()), "started_at": self.clock.isoformat()}
        payload = {"authority": decision.pk, "connection": self.first.pk, "request": intent["request"],
                   "nonce": intent["nonce"], "voucher_types": ["Journal"],
                   "observation": {"Company": self.company, "Epoch": self.scope["epoch"], "Publication": str(UUID(int=0)),
                                   "ObservedAt": timezone.now().isoformat(), "From": today.replace(day=1).isoformat(),
                                   "To": today.isoformat(), "Currency": "INR", "VoucherCount": 1001, "VoucherBatches": 11,
                                   "LedgerCount": 101, "LedgerBatches": 2, "CensusSha256": census, "ReferenceSha256": "b" * 64,
                                   "VoucherDigests": [canonical_hash(rows[index:index + 100]) for index in range(0, len(rows), 100)],
                                   "LedgerDigests": [canonical_hash(balances[:100]), canonical_hash(balances[100:])]}}
        plan = routine_financial.connected_plan(payload, intent, self.first, self.scope, decision, None)
        serializer = SyncStartSerializer(data=plan["start"])
        serializer.is_valid(raise_exception=True)
        fragmented = deepcopy(payload)
        fragmented["observation"].update(VoucherBatches=1001, VoucherDigests=[canonical_hash([row]) for row in rows])
        self.assertEqual(routine_financial.connected_plan(fragmented, intent, self.first, self.scope, decision, None)
                         ["start"]["expected_voucher_batches"], 1001)

        def upload(index, kind, records):
            resource, field = ("vouchers", "vouchers") if kind == actual.HISTORY else ("ledgers", "rows")
            return self.connector_post(f"/api/tally/sync/{run.sync_id}/{resource}/", {
                "batch_index": index, "company_guid": self.company, "envelope_sha256": census, field: records,
            })

        with mock.patch("apps.tally.actual_financial.require_actual", return_value=self.scope), mock.patch(
            "apps.tally.routine_financial.company_authority", return_value=decision,
        ):
            run, created = start_sync(self.first, self.first.agent, {**serializer.validated_data,
                "_routine_finance": {**plan, "epoch": self.scope["epoch"], "request": intent["request"]}})
            self.assertTrue(created)
            changed_balance = deepcopy(balances[:100])
            changed_balance[0]["opening"] = "-6.00"
            self.assertEqual(upload(0, actual.LEDGER_BALANCE, changed_balance).status_code, 409)
            self.assertEqual(upload(0, actual.LEDGER_BALANCE, balances[:100]).status_code, 200)
            snapshot = run.snapshot
            snapshot.reconciliation[FINANCIAL]["routine_expires"] = (timezone.now() - timedelta(seconds=1)).isoformat()
            snapshot.save(update_fields=["reconciliation"])
            self.assertTrue(upload(0, actual.LEDGER_BALANCE, balances[:100]).data["duplicate"])
            with self.assertRaises(SyncConflict):
                finalize_sync(run, actor=self.first.agent)
            self.assertFalse(TallyFinancialCheckpoint.objects.exists())
            TallySyncRun.objects.filter(pk=run.pk).update(updated_at=timezone.now() - timedelta(minutes=16))
            self.assertEqual(upload(1, actual.LEDGER_BALANCE, balances[100:]).status_code, 403)
            TallySyncRun.objects.filter(pk=run.pk).update(updated_at=timezone.now())
            self.assertEqual(upload(1, actual.LEDGER_BALANCE, balances[100:]).status_code, 200)
            for index in range(11):
                page = rows[index * 100:(index + 1) * 100]
                response = upload(index, actual.HISTORY, page)
                self.assertEqual(response.status_code, 200, response.data)
            self.assertTrue(upload(10, actual.HISTORY, rows[1000:]).data["duplicate"])
            self.assertEqual(finalize_sync(run, actor=self.first.agent).status, "COMPLETED")
        checkpoint = TallyFinancialCheckpoint.objects.get(connection=self.first, workspace_revision=revision)
        self.assertEqual((checkpoint.publication_id, checkpoint.record_count), (run.pk, 1001))
        self.assertEqual(run.snapshot.customer_outstandings.count(), 101)
        self.assertEqual(run.snapshot.customer_outstandings.get(ledger=self.ledger).signed_balance, -25)
        self.assertEqual(run.snapshot.customer_outstandings.exclude(signed_balance=0).count(), 2)
        self.assertEqual(run.voucher_versions.filter(evidence__accounting_effect="POSTED").count(), 1)
        params = {"entity": "voucher-summaries", "protocol": 2, "limit": 3}
        projected = self.admin_api().get("/api/sync/snapshot/", params, **headers(self.brand))
        self.assertEqual(projected.status_code, 200, projected.data)
        self.assertIsNotNone(projected.data["next_snapshot"])
        rows = projected.data["rows"]
        self.assertEqual([row["state"] for row in rows], ["REGULAR", "CANCELLED", "OPTIONAL"])
        self.assertEqual(rows[0]["movements"], [{"currency": "INR", "debit": "20.00", "credit": "0.00"}])
        self.assertEqual(rows[1]["movements"], [])
        self.assertEqual(rows[2]["movements"], [])
        self.assertNotIn("postings", rows[0])
        self.assertEqual(self.admin_api(self.agent.user).get("/api/sync/snapshot/", params, **headers(self.brand)).status_code, 403)

    def check_initial_connected_finance(self, with_voucher, *, reactivation=False):
        from rest_framework.exceptions import PermissionDenied, ValidationError

        archived_revision = self.scope["workspace_revision"]
        if reactivation:
            self.check_initial_connected_finance(True)
            old_version = TallyVoucherVersion.objects.get(run__connection=self.first, run__workspace_revision=archived_revision,
                                                          disposition="VERIFIED")
            advance_workspace_revision(tenant=self.brand, expected_revision=archived_revision)
            self.scope["workspace_revision"] = operating_context(self.brand.pk).provenance
            self.clock += timedelta(seconds=1)
        revision = self.scope["workspace_revision"]
        voucher_type, _ = TallyVoucherType.objects.get_or_create(company=self.brand, connection=self.first,
            external_id=self.company + "-00000010", defaults={"name": "Journal"})
        master_run = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=revision, source_snapshot_at=self.clock, status="COMPLETED")
        catalog = {"ledgers": (self.ledger.external_id, self.counter.external_id),
                   "voucher_types": (voucher_type.external_id,)}
        for component, identities in catalog.items():
            TallyMasterCheckpoint.objects.create(connection=self.first, workspace_revision=revision, component=component,
                baseline=master_run, publication=master_run, source={"epoch": self.scope["epoch"]}, cursor=0,
                evidence={"records": dict.fromkeys(identities, {})}, digest="a" * 64)
        self.assertTrue(routine_financial.initial_basis(self.first, self.scope)["Initial"])
        self.assertFalse(TallyFinancialCheckpoint.objects.filter(connection=self.first, workspace_revision=revision).exists())
        today = timezone.localdate()
        voucher = {**self.voucher_row(), "voucher_date": today.isoformat()}
        for posting in voucher["postings"]:
            posting["allocations"] = []
        fields = ("voucher_guid", "master_id", "alter_id", "voucher_date", "voucher_type", "state")
        amount = 20 if with_voucher else 0
        balances = [{"ledger_guid": ledger.external_id, "opening": f"{opening:.2f}", "report_sha256": "a" * 64,
                     "months": [{"debit": f"{min(movement, 0):.2f}", "credit": f"{max(movement, 0):.2f}",
                                 "closing": f"{opening + movement:.2f}"}]}
                    for ledger, opening, movement in ((self.ledger, -5, -amount), (self.counter, 5, amount))]
        decision = SimpleNamespace(pk=99, details={"scope": {"company_guid": self.company},
                                                  "authorization": "enrolled_company"})
        intent = {"initial": True, "connected": True, "request": 123, "nonce": str(uuid4()),
                  "sync_id": str(uuid4()), "started_at": self.clock.isoformat()}
        observation = {"Company": self.company, "Epoch": self.scope["epoch"], "Publication": str(UUID(int=0)),
                       "ObservedAt": timezone.now().isoformat(), "From": today.replace(day=1).isoformat(),
                       "To": today.isoformat(), "Currency": "INR", "VoucherCount": int(with_voucher),
                       "Vouchers": [voucher] if with_voucher else [], "AffectedLedgers": balances,
                       "CensusSha256": canonical_hash([[voucher[key] for key in fields]] if with_voucher else []),
                       "ReferenceSha256": "b" * 64}
        payload = {"authority": decision.pk, "connection": self.first.pk, "request": intent["request"],
                   "nonce": intent["nonce"], "voucher_types": ["Journal"], "observation": observation}
        with self.assertRaises(ValidationError):
            routine_financial.connected_plan({**payload, "observation": {**observation, "AffectedLedgers": balances[:1]}},
                                             intent, self.first, self.scope, decision, None)
        with self.assertRaises(PermissionDenied):
            routine_financial.connected_plan({**payload, "observation": {**observation, "Currency": "?"}},
                                             intent, self.first, self.scope, decision, None)
        # A bad financial report survives the shape checks, then fails atomic reconciliation.
        wrong_balances = deepcopy(balances)
        wrong_balances[0]["months"][0]["closing"] = "0.00"
        with mock.patch("apps.tally.actual_financial.require_actual", return_value=self.scope), mock.patch(
            "apps.tally.routine_financial.company_authority", return_value=decision,
        ):
            for good, report in ((False, wrong_balances), (True, balances)):
                attempt = {**intent, "sync_id": str(uuid4())}
                plan = routine_financial.connected_plan({**payload, "observation": {**observation, "AffectedLedgers": report}},
                                                       attempt, self.first, self.scope, decision, None)
                serializer = SyncStartSerializer(data=plan["start"])
                serializer.is_valid(raise_exception=True)
                run, created = start_sync(self.first, self.first.agent, {**serializer.validated_data,
                    "_routine_finance": {**plan, "epoch": self.scope["epoch"], "request": intent["request"]}})
                self.assertTrue(created)
                for batch in plan["batches"]:
                    serializer = ActualVoucherBatchInput(data=batch)
                    serializer.is_valid(raise_exception=True)
                    actual.stage(run, self.first.agent, serializer.validated_data, actual.HISTORY)
                if not good:
                    with self.assertRaises(SyncConflict):
                        finalize_sync(run, actor=self.first.agent)
                    self.assertFalse(TallyFinancialCheckpoint.objects.filter(connection=self.first, workspace_revision=revision).exists())
                    self.assertEqual(TallyVoucher.objects.filter(connection=self.first).count(), int(reactivation))
            if reactivation:
                staged = run.voucher_versions.get()
                with transaction.atomic():
                    run.voucher_versions.update(evidence={**staged.evidence, "reference_number": "changed at same AlterID"})
                    with self.assertRaisesMessage(SyncConflict, "overlaps protected execution or reconciliation evidence"):
                        finalize_sync(run, actor=self.first.agent)
                    transaction.set_rollback(True)
            self.assertEqual(finalize_sync(run, actor=self.first.agent).status, "COMPLETED")
            self.assertEqual(finalize_sync(run, actor=self.first.agent).status, "COMPLETED")
        if reactivation:
            published = run.voucher_versions.get()
            self.assertEqual((published.voucher_id, published.disposition), (old_version.voucher_id, "VERIFIED"))
            self.assertEqual(published.evidence, old_version.evidence)
            self.assertEqual(TallyVoucher.objects.filter(connection=self.first).count(), 1)
            old_version.refresh_from_db()
            self.assertEqual((old_version.run.workspace_revision, old_version.disposition), (archived_revision, "VERIFIED"))
        checkpoint = TallyFinancialCheckpoint.objects.get(connection=self.first, workspace_revision=revision)
        self.assertEqual((checkpoint.publication_id, checkpoint.record_count, checkpoint.cursor),
                         (run.pk, int(with_voucher), 0))
        observed = run.snapshot.customer_outstandings.get(ledger=self.ledger)
        self.assertEqual((observed.source_evidence["opening_balance"], observed.signed_balance),
                         ("-5.00", -5 - amount))
        with self.assertRaises(PermissionDenied):
            routine_financial.initial_basis(self.first, self.scope)

    def test_ledger_report_publishes_scoped_credit_and_does_not_verify_zero(self):
        from .ledger_outstandings import publish, report_amounts

        plan = {"sync_id": str(uuid4()), "created_at": self.clock.isoformat(), "as_of": "2026-11-01"}
        report = {"ledgerGuid": self.ledger.external_id, "reportSha256": "a" * 64,
                  "rows": [{"reference": "Bill 1", "reportedBillDate": date(2026, 9, 1),
                            "dueDate": date(2026, 9, 15), "pending": Decimal("-100.00")},
                           {"reference": "On Account", "reportedBillDate": date(2026, 10, 1),
                            "dueDate": None, "pending": Decimal("150.00")}]}
        row = report_amounts(report, "INR")
        self.assertIsNone(report_amounts({**report, "rows": []}, "INR"))
        self.assertEqual((row["receivable"], row["credit"], row["on_account_credit"]), (100, 150, 150))
        state = SimpleNamespace(connection=self.first)
        decision = SimpleNamespace(pk=99, details={})
        with transaction.atomic(), self.settings(TALLY_ACTUAL_MASTER_BASELINE=self.scope), mock.patch(
            "apps.tally.routine_financial.company_authority", return_value=decision,
        ), mock.patch("apps.tally.master_sync.require_actual", return_value=self.scope), mock.patch(
            "apps.tally.actual_financial.require_actual", return_value=self.scope,
        ):
            publication = publish(state, self.scope, decision, SimpleNamespace(pk=123), self.first.agent,
                                  plan, [row], "b" * 64)
        self.assertTrue(TallyOutstandingSnapshot.objects.get(sync_run_id=publication).reconciliation[FINANCIAL]["ledger_report"])
        path = f"/api/tally/customers/{self.customer.pk}/outstanding/"
        for actor in (self.admin, self.agent.user):
            response = self.admin_api(actor).get(path, {"report": "financial", "part": "bills"}, **headers(self.brand))
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(response.data["coverage"], "COVERED_SUBTOTAL")
            self.assertNotIn("verified_zero_bills", response.data)
            self.assertEqual(response.data["ledger_outstandings"]["on_account_credit"], "150.00")
            bill, = response.data["results"]
            self.assertEqual(bill["bill_reference"], "Bill 1")
            self.assertNotIn("original_amount", bill)
        self.assertEqual(self.admin_api().get(path, {"report": "financial"}, **headers(self.brand)).data["outstanding"], [])

    def test_inactive_opening_publication_replays_and_expires_on_checkpoint_or_source_change(self):
        from rest_framework.exceptions import ValidationError
        from .ledger_outstandings import BULK, INACTIVE, basis, publish_inactive, verified_inactive

        revision = self.scope["workspace_revision"]
        epoch = self.scope["epoch"]
        ledger = self.ledger.external_id
        as_of = "2026-11-01"
        run = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=revision, source_snapshot_at=self.clock, status="COMPLETED")
        TallyOutstandingSnapshot.objects.create(company=self.brand, connection=self.first, sync_run=run,
            status="COMPLETE", snapshot_at=self.clock, reconciliation={"movements_verified": True, "verified": True,
                FINANCIAL: {"transport": "XML", "capture_type": actual.HISTORY, "source_epoch": epoch}})
        checkpoint = TallyFinancialCheckpoint.objects.create(connection=self.first, workspace_revision=revision,
            baseline=run, publication=run, source={"epoch": epoch}, cursor=0, record_count=0, manifest_digest="a" * 64)
        master = TallyMasterCheckpoint.objects.create(connection=self.first, workspace_revision=revision, component="ledgers",
            baseline=run, publication=run, source={"epoch": epoch}, cursor=0, digest="b" * 64)
        terminal = TallySyncRequest.objects.create(company=self.brand, connection=self.first,
            workspace_revision=revision, status="COMPLETED")
        state = SimpleNamespace(connection=self.first, connection_id=self.first.pk, workspace_revision=revision, save=mock.Mock())
        plan = {"inactive": {ledger: {"name": self.ledger.name}}, "master": master.digest, "from": "2026-04-01",
                "as_of": as_of, "currency": "INR", "eligible": 2}
        report = {ledger: {"revision": 4, "sha256": "c" * 64}}
        published = publish_inactive(state, self.scope, terminal, checkpoint, plan, report)
        self.assertEqual(published["verified"], [ledger])
        self.assertEqual(publish_inactive(state, self.scope, terminal, checkpoint, plan, report), published)
        with self.assertRaises(ValidationError):
            publish_inactive(state, self.scope, terminal, checkpoint, plan, {})
        with self.assertRaises(ValidationError):
            publish_inactive(state, self.scope, terminal, checkpoint, plan, {self.counter.external_id: report[ledger]})
        verified, source = verified_inactive(self.brand, self.first.pk, revision, [ledger])
        self.assertEqual(verified, {ledger})
        self.assertEqual(source["accounting_as_of"], as_of)
        repeat = TallySyncRequest.objects.create(company=self.brand, connection=self.first,
            workspace_revision=revision, status="COMPLETED")
        new_plan = {key: value for key, value in plan.items() if key != "results"}
        self.assertEqual(publish_inactive(state, self.scope, repeat, checkpoint, new_plan, report), published)
        self.assertEqual(repeat.scheduling["ledger_inactivity"]["reuses"], terminal.pk)
        self.assertEqual(verified_inactive(self.brand, self.first.pk, revision, [ledger])[0], {ledger})
        self.assertEqual(verified_inactive(self.brand, self.first.pk, revision + 1, [ledger]), (set(), None))
        master.digest = "d" * 64
        master.save(update_fields=["digest"])
        self.assertEqual(verified_inactive(self.brand, self.first.pk, revision, [ledger]), (set(), None))
        master.digest = plan["master"]
        master.save(update_fields=["digest"])
        run.completed_at = timezone.now()
        run.save(update_fields=["completed_at"])
        checkpoint.source = {"epoch": epoch, "period_start": "2026-04-01", "period_end": as_of, "movement_currency": "INR"}
        checkpoint.save(update_fields=["source"])
        master.evidence = {"records": {ledger: {}}}
        master.save(update_fields=["evidence"])
        for tracking in ({ledger: True}, {}):
            bulk = {"at": timezone.now().isoformat(), "master": master.digest, "epoch": epoch, "tracking": tracking}
            scheduling = {BULK: bulk}
            if not tracking:
                scheduling[INACTIVE] = {**terminal.scheduling[INACTIVE], "verified": {}}
            TallySyncRequest.objects.create(company=self.brand, connection=self.first, workspace_revision=revision,
                status="COMPLETED", completed_at=timezone.now(), scheduling=scheduling)
        repaired = basis(state, self.scope, checkpoint, {}, supports_inactive=True, revisions={ledger: 4}, change_driven=True)
        self.assertEqual(repaired["carry_inactive"], report)
        self.assertTrue(repaired["carry_changed"])
        self.assertEqual(repaired["inactive"], {})
        checkpoint.source = {"epoch": str(uuid4())}
        checkpoint.save(update_fields=["source"])
        self.assertEqual(verified_inactive(self.brand, self.first.pk, revision, [ledger]), (set(), None))

    def test_outstanding_plan_prioritizes_changed_revisions_and_reserves_reconciliation_work(self):
        from .ledger_outstandings import ATTEMPTS, DIRECT_PROFILE, GROUPED_WINDOW_SIZE, basis

        revision, epoch = (self.scope[key] for key in ("workspace_revision", "epoch"))
        run = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=revision, source_snapshot_at=self.clock, completed_at=self.clock, status="COMPLETED")
        ledger_keys = [self.linked_customer(f"Party {index}")[1].external_id for index in range(56)]
        master_row = {"bill_wise": True}
        TallyMasterCheckpoint.objects.create(connection=self.first, workspace_revision=revision, component="ledgers",
            baseline=run, publication=run, source={"epoch": epoch}, cursor=0, digest="b" * 64,
            evidence={"records": dict.fromkeys(ledger_keys, master_row)})
        checkpoint = TallyFinancialCheckpoint.objects.create(connection=self.first, workspace_revision=revision,
            baseline=run, publication=run, source={"epoch": epoch, "period_start": "2026-04-01",
                "period_end": "2026-11-01", "movement_currency": "INR"}, cursor=0, record_count=0, manifest_digest="a" * 64)
        moment = timezone.now().isoformat()
        prior = dict(digest=canonical_hash(master_row), epoch=epoch, through=moment, at=moment, published=False,
                     direct="UNSUPPORTED_FORMAT", profile=DIRECT_PROFILE, provider="7.1", revision=1)
        terminal = TallySyncRequest.objects.create(company=self.brand, connection=self.first,
            workspace_revision=revision, status="COMPLETED", completed_at=timezone.now(),
            scheduling={ATTEMPTS: dict.fromkeys(ledger_keys, prior)})
        scope = {**self.scope, "manual_customer_refresh": {"provider_version": "7.1"}}
        state = SimpleNamespace(connection=self.first, connection_id=self.first.pk, workspace_revision=revision)
        for changed in (0, 1, 12, 50):
            marks = {key: 2 if index < changed else 1 for index, key in enumerate(ledger_keys)}
            self.assertEqual(set(basis(state, scope, checkpoint, {}, revisions=marks)["ledgers"]), set(ledger_keys[:changed]))
        # A fresh failure in a scope with the same format waits, while an ordinary unusable result can be retried sooner.
        terminal.scheduling[ATTEMPTS][ledger_keys[-1]] = {**prior, "direct": "UNAVAILABLE",
            "at": (timezone.now() - timedelta(minutes=21)).isoformat()}
        terminal.save(update_fields=["scheduling"])
        rerun = basis(state, scope, checkpoint, {}, revisions=dict.fromkeys(ledger_keys, 1))
        self.assertEqual(list(rerun["ledgers"]), [ledger_keys[-1]])
        changed_format = {**scope, "manual_customer_refresh": {"provider_version": "7.2"}}
        self.assertEqual(len(basis(state, changed_format, checkpoint, {}, revisions=marks)["ledgers"]), GROUPED_WINDOW_SIZE)
        terminal.scheduling[ATTEMPTS] = dict.fromkeys(ledger_keys[:50], prior)
        terminal.save(update_fields=["scheduling"])
        refresh = basis(state, scope, checkpoint, {}, revisions=marks)
        self.assertEqual(len(refresh["ledgers"]), GROUPED_WINDOW_SIZE)
        self.assertTrue(set(refresh["ledgers"]) & set(ledger_keys[50:]))

    def test_settled_zero_requires_independent_closing_and_current_opening_evidence(self):
        from .ledger_outstandings import basis, publish_inactive, verified_inactive
        from .models import TallyCustomerOutstanding

        revision, epoch = (self.scope[key] for key in ("workspace_revision", "epoch"))
        key = self.ledger.external_id
        day = "2026-11-01"
        run = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=revision, source_snapshot_at=self.clock, completed_at=self.clock, status="COMPLETED")
        snapshot = TallyOutstandingSnapshot.objects.create(company=self.brand, connection=self.first, sync_run=run,
            snapshot_at=self.clock, status="COMPLETE", reconciliation={"movements_verified": True, "verified": True,
                FINANCIAL: {"capture_type": actual.HISTORY, "source_epoch": epoch, "protocol": actual.PROTOCOL,
                            "accounting_date": day, "transport": "XML"}})
        TallyMasterCheckpoint.objects.create(connection=self.first, workspace_revision=revision, component="ledgers",
            baseline=run, publication=run, source={"epoch": epoch}, cursor=0, digest="b" * 64,
            evidence={"records": {key: {"bill_wise": True}}})
        checkpoint = TallyFinancialCheckpoint.objects.create(connection=self.first, workspace_revision=revision,
            baseline=run, publication=run, source={"epoch": epoch, "period_start": "2026-04-01", "period_end": day,
                "movement_currency": "INR"}, cursor=0, record_count=2, manifest_digest="a" * 64)
        for number, (kind, amount) in enumerate((("New Ref", "-100.00"), ("Agst Ref", "100.00")), 1):
            TallyVoucherVersion.objects.create(run=run, external_id=f"{self.company}-{number:08x}", disposition="VERIFIED",
                evidence={"accounting_effect": "POSTED", "voucher_date": day, "postings": [{"ledger_guid": key,
                    "amount": amount, "currency": "INR", "allocations": [{"bill_id": "77", "bill_date": day,
                        "bill_type": kind, "amount": amount, "currency": "INR"}]}]})
        state = SimpleNamespace(connection=self.first, connection_id=self.first.pk, workspace_revision=revision, save=mock.Mock())
        options = {"supports_inactive": True, "revisions": {key: 2}, "change_driven": True}
        self.assertNotIn(key, basis(state, self.scope, checkpoint, {}, **options)["inactive"])
        TallyCustomerOutstanding.objects.create(company=self.brand, snapshot=snapshot, ledger=self.ledger,
            customer=self.customer, currency="INR", signed_balance=0, last_synced_at=self.clock,
            source_evidence={"opening_balance": "0.00"})
        plan = basis(state, self.scope, checkpoint, {}, **options)
        self.assertEqual(plan["inactive"][key]["basis"], "SETTLED")
        terminal = TallySyncRequest.objects.create(company=self.brand, connection=self.first, workspace_revision=revision,
            status="COMPLETED", completed_at=timezone.now())
        self.assertEqual(verified_inactive(self.brand, self.first.pk, revision, [key]), (set(), None))
        self.assertEqual(publish_inactive(state, self.scope, terminal, checkpoint, plan,
            {key: {"revision": 2, "sha256": "c" * 64}})["verified"], [key])
        verified, source = verified_inactive(self.brand, self.first.pk, revision, [key])
        self.assertEqual((verified, source["zero_basis"]), ({key}, "SETTLED"))

    def test_split_carry_in_zeros_require_verified_predecessor_gross_zero(self):
        from .ledger_outstandings import eligible_carry_in_zeros
        from .models import TallyCustomerOutstanding
        from .source_reviews import SPLIT_CONTRACT

        revision, epoch = (self.scope[key] for key in ("workspace_revision", "epoch"))
        predecessors = {
            key: TallyLedger.objects.create(company=self.brand, connection=self.first, name=key,
                external_id=f"{self.company}-{number:08x}")
            for number, key in enumerate(("zero", "gross pair", "named only", "missing", "unproven zero"), 50)
        }
        run = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=revision, source_snapshot_at=self.clock, completed_at=self.clock, status="COMPLETED")
        snapshot = TallyOutstandingSnapshot.objects.create(
            company=self.brand, connection=self.first, sync_run=run, snapshot_at=self.clock, status="COMPLETE",
            reconciliation={"verified": True, FINANCIAL: {
                "protocol": actual.PROTOCOL, "source_epoch": epoch, "capture_type": actual.OUTSTANDING,
                "accounting_date": "2027-03-31", "completeness": "COMPLETE",
            }},
        )
        on_account_zero = {"on_account_receivable": "0.00", "on_account_credit": "0.00"}
        for key, amount, evidence in (("zero", 0, on_account_zero), ("gross pair", 1000, on_account_zero),
                                       ("named only", 0, {"report_scope": "NAMED_BILLS_ONLY"}), ("unproven zero", 0, {})):
            TallyCustomerOutstanding.objects.create(
                company=self.brand, snapshot=snapshot, ledger=predecessors[key], currency="INR",
                signed_balance=0, receivable_amount=amount, credit_amount=amount,
                last_synced_at=self.clock, source_evidence=evidence,
            )
        review = SimpleNamespace(connection_id=self.first.pk, details={
            "finding": "split_verified", "source_revision": revision,
            "successor": {"contract": SPLIT_CONTRACT, "predecessor_epoch": epoch, "books_from": "2027-04-01",
                          "provider_version": "fixture", "provider_edition": "Fixture", "qualification_digest": "c" * 64},
        })
        successor = SimpleNamespace(company_id=self.brand.pk, successor_review_id=1, successor_review=review)
        candidates = {ledger.external_id for ledger in predecessors.values()}
        self.assertEqual(eligible_carry_in_zeros(successor, candidates), set())
        with self.settings(TALLY_SPLIT_SUCCESSOR_QUALIFICATIONS={
            "fixture": {"edition": "Fixture", "evidence_digest": "c" * 64},
        }):
            self.assertEqual(eligible_carry_in_zeros(successor, candidates), {predecessors["zero"].external_id})
            self.assertEqual(eligible_carry_in_zeros(self.first, candidates), candidates)

    def test_change_driven_outstanding_persists_affected_work_without_rescanning_unrelated_ledgers(self):
        from .ledger_outstandings import ATTEMPTS, PLAN, PROGRESS, SUBMIT, connector_action, scoped_report_date

        revision, epoch = (self.scope[key] for key in ("workspace_revision", "epoch"))
        ledgers = [self.linked_customer(f"Outstanding party {index}")[1].external_id for index in range(5)]
        first, second, zero, unrelated, non_bill = ledgers
        records = {key: {"bill_wise": key != non_bill} for key in ledgers}
        original_time = timezone.now() - timedelta(hours=1)
        baseline = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=revision, source_snapshot_at=original_time, completed_at=original_time, status="COMPLETED")
        master = TallyMasterCheckpoint.objects.create(connection=self.first, workspace_revision=revision,
            component="ledgers", baseline=baseline, publication=baseline, source={"epoch": epoch}, cursor=0,
            digest="a" * 64, evidence={"records": records})
        source = {"epoch": epoch, "period_start": "2026-04-01", "period_end": "2026-11-01", "movement_currency": "INR"}
        checkpoint = TallyFinancialCheckpoint.objects.create(connection=self.first, workspace_revision=revision,
            baseline=baseline, publication=baseline, source=source, cursor=0, record_count=0, manifest_digest="a" * 64)
        state = SimpleNamespace(connection=self.first, connection_id=self.first.pk, workspace_revision=revision, save=mock.Mock())
        stamp = timezone.now().isoformat()
        receipt = {key: {"digest": canonical_hash(record), "epoch": epoch, "through": stamp, "at": stamp,
                         "published": True} for key, record in records.items()}

        def request(data, terminal=None, window=None):
            terminal = terminal or TallySyncRequest.objects.create(company=self.brand, connection=self.first,
                workspace_revision=revision, status="COMPLETED", completed_at=timezone.now())
            window = window or {"verification_intent": {"finished": True}, "verified_financial_through": "2026-11-02"}
            return connector_action(state, self.scope, None, terminal, window,
                                    SimpleNamespace(data=data, auth=self.first.agent), checkpoint)

        terminal = TallySyncRequest.objects.create(company=self.brand, connection=self.first, workspace_revision=revision,
            status="COMPLETED", completed_at=timezone.now(), scheduling={ATTEMPTS: receipt})
        plan_request = {"action": PLAN, "ledger_revisions": dict.fromkeys(ledgers, 1), "change_driven": True}
        with CaptureQueriesContext(connection) as initial_queries:
            self.assertEqual(request(plan_request, terminal)["ledgers"], {})
        next_request = TallySyncRequest.objects.create(company=self.brand, connection=self.first,
            workspace_revision=revision, status="COMPLETED", completed_at=timezone.now())
        with CaptureQueriesContext(connection) as repeat_queries:
            no_change = request({**plan_request, "supports_bulk": True, "supports_inactive": True}, next_request)
            self.assertEqual((no_change["ledgers"], no_change["bulk"], no_change["inactive"]), ({}, {}, {}))
        self.assertLess(len(repeat_queries), len(initial_queries))
        self.assertFalse(any('FROM "tally_tallyledger"' in query["sql"] for query in repeat_queries))
        print(f"OUTSTANDING_CHANGE_PLAN initial_sql={len(initial_queries)} no_change_sql={len(repeat_queries)}")

        published_at = timezone.now() + timedelta(seconds=1)
        updated = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=revision, source_snapshot_at=published_at, completed_at=published_at, status="COMPLETED")
        TallyOutstandingSnapshot.objects.create(company=self.brand, connection=self.first, sync_run=updated,
            snapshot_at=published_at, status="COMPLETE", reconciliation={"movements_verified": True,
                "outstanding_affected": [first, second, non_bill], FINANCIAL: {"source_epoch": epoch}})
        checkpoint.publication = updated
        checkpoint.save(update_fields=["publication"])
        terminal = TallySyncRequest.objects.create(company=self.brand, connection=self.first, workspace_revision=revision,
            status="COMPLETED", completed_at=timezone.now())
        window = {"verification_intent": {"finished": True}}
        plan = request(plan_request, terminal, window)
        self.assertEqual(set(plan["ledgers"]), {first, second})
        terminal.refresh_from_db()
        self.assertEqual(set(terminal.scheduling[PROGRESS]["pending"]), {first, second})
        request({"action": SUBMIT, "sync_id": plan["sync_id"], "ledger": "group",
                 "attempts": {first: "UNAVAILABLE"}, "reports": []}, terminal, window)
        after_restart = request(plan_request)
        self.assertEqual(set(after_restart["ledgers"]), {second})
        self.assertFalse(set(after_restart["ledgers"]) & {zero, unrelated, non_bill})

        old_scope = SimpleNamespace(snapshot_at=original_time, reconciliation={FINANCIAL: {"source_epoch": epoch,
            "accounting_date": "2026-11-01", "ledger_digests": {first: canonical_hash(records[first])}}})
        dependencies = (epoch, records, {first: published_at}, "2026-11-20")
        self.assertEqual(scoped_report_date(old_scope, first, dependencies), (date(2026, 11, 1), True))
        self.assertEqual(scoped_report_date(old_scope, unrelated, dependencies), (date(2026, 11, 20), False))

    def test_grouped_outstanding_publication_compares_equivalent_single_runs(self):
        from rest_framework.exceptions import ValidationError
        from .ledger_outstandings import ATTEMPTS, GROUP_SIZE, publish, publish_group, report_amounts

        state = SimpleNamespace(connection=self.first, connection_id=self.first.pk,
                                workspace_revision=self.scope["workspace_revision"], save=mock.Mock())
        decision = SimpleNamespace(pk=99, details={})
        checkpoint = SimpleNamespace(publication=SimpleNamespace(completed_at=self.clock))
        ledger_keys = []
        for index in range(12):
            _, ledger = self.linked_customer(f"Outstanding control {index}")
            ledger.external_id = f"{self.company}-{index + 256:08x}"
            ledger.save(update_fields=["external_id"])
            ledger_keys.append(ledger.external_id)
        as_of = "2026-11-01"
        ledgers = {key: {"digest": "b" * 64, "revision": 1, "party": ["CUSTOMER", index]}
                   for index, key in enumerate(ledger_keys)}
        reports = [{"ledgerGuid": ledger, "asOf": as_of, "reportSha256": "a" * 64, "rows": [
            {"reference": "Bill 1", "reportedBillDate": "2026-09-01", "dueDate": "2026-09-15", "pending": "-100.00"},
            {"reference": "On Account", "reportedBillDate": "2026-10-01", "dueDate": None, "pending": "50.00"},
        ]} for ledger in ledger_keys]
        statuses = dict.fromkeys(ledger_keys, "OBSERVED")
        with transaction.atomic(), self.settings(TALLY_ACTUAL_MASTER_BASELINE=self.scope), mock.patch(
            "apps.tally.routine_financial.company_authority", return_value=decision,
        ), mock.patch("apps.tally.master_sync.require_actual", return_value=self.scope), mock.patch(
            "apps.tally.actual_financial.require_actual", return_value=self.scope,
        ):
            terminal = TallySyncRequest.objects.create(company=self.brand, connection=self.first, status="COMPLETED",
                workspace_revision=state.workspace_revision)
            savepoint = transaction.savepoint()
            baseline_started = perf_counter()
            with CaptureQueriesContext(connection) as singles:
                for report in reports:
                    row = {**report, "rows": [{**value,
                        "reportedBillDate": date.fromisoformat(value["reportedBillDate"]), "pending": Decimal(value["pending"]),
                        "dueDate": date.fromisoformat(value["dueDate"]) if value["dueDate"] else None,
                    } for value in report["rows"]]}
                    plan = {"sync_id": str(uuid4()), "as_of": as_of, "created_at": timezone.now().isoformat()}
                    publish(state, self.scope, decision, terminal, self.first.agent, plan, [report_amounts(row, "INR")], "b" * 64)
            single_ms = (perf_counter() - baseline_started) * 1000
            transaction.savepoint_rollback(savepoint)
            plan = {"sync_id": str(uuid4()), "as_of": as_of, "currency": "INR", "provider": "7.1",
                    "batch_size": GROUP_SIZE, "ledgers": ledgers}
            group_started = perf_counter()
            with CaptureQueriesContext(connection) as grouped:
                result = publish_group(state, self.scope, decision, terminal, self.first.agent, checkpoint, plan, reports, statuses)
            group_ms = (perf_counter() - group_started) * 1000
            self.assertEqual((result["ledgers"], result["published"]), (12, 12))
            self.assertLess(len(grouped), len(singles))
            print(f"OUTSTANDING_PUBLICATION ledgers=12 single_sql={len(singles)} grouped_sql={len(grouped)} "
                  f"single_ms={single_ms:.1f} grouped_ms={group_ms:.1f}")
            self.assertEqual(publish_group(state, self.scope, decision, terminal, self.first.agent, checkpoint, plan, reports, statuses), result)
            with self.assertRaises(ValidationError):
                publish_group(state, self.scope, decision, terminal, self.first.agent, checkpoint, plan, [], {ledger_keys[0]: "SKIPPED"})
            with self.assertRaises(ValidationError):
                publish_group(state, self.scope, decision, terminal, self.first.agent, checkpoint, plan, reports,
                              {**statuses, str(uuid4()): "UNAVAILABLE"})
            next_plan = {**plan, "sync_id": str(uuid4()), "results": {}, "ledgers": {
                key: {**value, "prior_amounts": terminal.scheduling[ATTEMPTS][key]["amounts"]} for key, value in ledgers.items()}}
            same_amounts = [{**report, "reportSha256": "c" * 64} for report in reports]
            repeated = publish_group(state, self.scope, decision, terminal, self.first.agent, checkpoint, next_plan,
                                     same_amounts, statuses)
            self.assertEqual((repeated["ledgers"], repeated["published"], repeated["publication"]), (12, 0, None))

        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=self.scope), mock.patch(
            "apps.tally.routine_financial.company_authority", return_value=decision,
        ), mock.patch("apps.tally.master_sync.require_actual", return_value=self.scope), mock.patch(
            "apps.tally.actual_financial.require_actual", return_value=self.scope,
        ):
            concurrent_plan = {**plan, "sync_id": str(uuid4()), "results": {}}
            publication, order = commit_while_held("grouped outstanding publication and agent order",
                lambda: publish_group(state, self.scope, decision, terminal, self.first.agent, checkpoint,
                                      concurrent_plan, reports, statuses),
                lambda: self.admin_api(self.agent.user).post("/api/orders/", {"customer": self.customer.pk},
                                                            format="json", **headers(self.brand)))
        self.assertEqual(publication["published"], 12)
        self.assertEqual(order.status_code, 201, order.data)

    def test_supplier_ledger_balance_does_not_claim_zero_outstanding(self):
        self.counter.parent_group = self.group
        self.counter.party_type = "SUPPLIER"
        self.counter.save(update_fields=["parent_group", "party_type"])
        balances = [{"ledger_guid": ledger.external_id, "amount": "0.00", "closing_basis": "REPORTED"}
                    for ledger in (self.ledger, self.counter)]
        scope, body, batch, url = self.prepare(actual.LEDGER_BALANCE, balances)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url, history=False)
            result = self.connector_post(url + "/finalize/")
            self.assertEqual(result.status_code, 200, result.data)

        path = "/api/tally/supplier-payables/"
        admin = self.admin_api()
        listed = admin.get(path, {"part": "ledgers"}, **headers(self.brand))
        self.assertEqual(listed.data["results"], [{"id": self.counter.pk, "name": self.counter.name}])
        detail = admin.get(f"{path}{self.counter.pk}/", **headers(self.brand))
        self.assertEqual(detail.data["coverage"], "UNAVAILABLE")
        self.assertEqual(detail.data["ledger_balance"]["closing"], "0.00")
        self.assertEqual(detail.data["ledger_balance"]["closing_side"], "ZERO")
        self.assertNotIn("ledger", detail.data)
        agent = self.admin_api(self.agent.user)
        self.assertEqual(agent.get(f"{path}{self.counter.pk}/", **headers(self.brand)).status_code, 403)

    def test_customer_statement_derives_opening_from_exact_dated_closing_and_movements(self):
        balances = [{"ledger_guid": self.ledger.external_id, "amount": "-45.00", "closing_basis": "REPORTED"},
                    {"ledger_guid": self.counter.external_id, "amount": "45.00", "closing_basis": "REPORTED"}]
        scope, body, batch, url = self.prepare(actual.LEDGER_BALANCE, balances)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url, history=False)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 200)
        scope, body, batch, url = self.prepare(actual.HISTORY, [self.voucher_row()], movement_currency="INR")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 200)
        response = self.admin_api().get(f"/api/tally/ledgers/{self.ledger.pk}/statement/", **headers(self.brand))
        summary = response.data["summary"]
        self.assertEqual((summary["opening"], summary["closing"], summary["opening_basis"]),
                         ("-25.00", "-45.00", "RECONCILED_FROM_CLOSING"))

    def test_imported_invoice_keeps_quantity_rates_tax_and_original_party(self):
        from .customer_ledger import _imported_invoice

        items = [
            {"tally_stock_item_name": "Junior Shirt", "billed_quantity": f"{quantity}.00 pcs",
             "actual_quantity": f"{quantity}.00 pcs", "source_rate": f"{rate}.00/pcs",
             "source_amount": f"{quantity * rate}.00", "discount": "", "hsn": "", "direction": ""}
            for quantity, rate in ((189, 330), (54, 340), (27, 350), (18, 360), (9, 370))
        ]
        source = {"item_lines": items, "entry_mode": "Item Invoice", "voucher_class": "5%", "narration": "Sample note",
                  "party_address": "Original address", "party_gstin": "", "party_name": "Original buyer",
                  "ledger_lines": [
                      {"ledger": "Customer", "amount": "-104990.00", "tax_rate": "", "is_party": True},
                      {"ledger": "IGST 5%", "amount": "4999.50", "tax_rate": "0", "is_party": False},
                      {"ledger": "Rounding", "amount": "0.50", "tax_rate": "0", "is_party": False},
                  ]}
        doc = _imported_invoice(source, "Tally company", "Customer")
        self.assertEqual([item["rate"] for item in doc["item_lines"]], ["330.00", "340.00", "350.00", "360.00", "370.00"])
        self.assertEqual(doc["total_quantity"], "297 pcs")
        self.assertEqual(doc["totals"], {"subtotal": "99990.00", "total": "104990.00"})
        self.assertEqual((doc["taxes"][0]["rate"], doc["taxes"][0]["amount"], doc["rounding"][0]["amount"]), ("5", "4999.50", "0.50"))
        self.assertEqual(doc["customer"], {"name": "Original buyer", "address": "Original address", "gstin": ""})
        self.assertEqual(doc["narration"], "Sample note")
        accounting = _imported_invoice({**source, "entry_mode": "Accounting Invoice", "item_lines": [],
            "ledger_lines": [*source["ledger_lines"], {"ledger": "Sales", "amount": "99990.00", "tax_rate": "", "is_party": False}]},
            "Tally company", "Customer")
        self.assertEqual(accounting["particulars"][0]["ledger"], "Sales")
        self.assertEqual(accounting["totals"], doc["totals"])
        purchase = {**source, "item_lines": [{**item, "source_amount": f"-{item['source_amount']}"} for item in items],
                    "ledger_lines": [dict(row, amount=str(-Decimal(row["amount"]))) for row in source["ledger_lines"]]}
        purchase["ledger_lines"].append({"ledger": "Purchase", "amount": "-99990.00", "tax_rate": "",
                                         "is_party": False, "represented_by_items": True})
        purchase_doc = _imported_invoice(purchase, "Tally company", "Customer", category="purchases")
        self.assertEqual(purchase_doc["totals"], doc["totals"])
        self.assertEqual(purchase_doc["taxes"][0]["amount"], "4999.50")
        self.assertEqual(purchase_doc["charges"], [])

    def test_receipt_from_customer_does_not_display_the_receiving_bank_as_payer(self):
        from .models import TallyLedgerGroup

        self.counter.parent_group = TallyLedgerGroup.objects.create(company=self.brand, connection=self.first,
            external_id=self.company + "-00000003", name="Bank Accounts", path="Bank Accounts")
        self.counter.save(update_fields=["parent_group"])
        row = {**self.voucher_row(), "voucher_type": "Receipt", "party_ledger_guid": self.counter.external_id}
        row["postings"] = [
            {"ledger_guid": ledger.external_id, "amount": amount, "currency": "INR",
             "is_deemed_positive": deemed, "allocations": []}
            for ledger, amount, deemed in ((self.counter, "-20.00", False), (self.ledger, "20.00", True))
        ]
        row["invoice"] = {"source_observed": True, "item_lines": [], "entry_mode": "Accounting Voucher View",
                          "voucher_class": "", "narration": "", "party_name": self.counter.name,
                          "party_address": "", "party_gstin": "",
                          "ledger_lines": [{"ledger": ledger.name, "amount": amount, "tax_rate": "", "is_party": party}
                                           for ledger, amount, party in ((self.counter, "-20.00", True),
                                                                         (self.ledger, "20.00", False))]}
        scope, body, batch, url = self.prepare(actual.HISTORY, [row], movement_currency="INR")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            finalized = self.connector_post(url + "/finalize/")
            self.assertEqual(finalized.status_code, 200, finalized.data)
        version = TallyFinancialCheckpoint.objects.get().publication.voucher_versions.get()
        path = f"/api/tally/ledgers/{self.ledger.pk}/vouchers/{version.voucher_id}/"
        response = self.admin_api().get(path, {"version": version.pk, "kind": "capture"}, **headers(self.brand))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data["customer"]["name"], response.data["bank_ledger"], response.data["receipt_amount"]),
                         (self.ledger.name, self.counter.name, "20.00"))

    def test_unchanged_voucher_backfill_preserves_postings_and_document_reference(self):
        original = {**self.voucher_row(), "voucher_type": "Receipt"}
        scope, body, batch, url = self.prepare(actual.HISTORY, [original], movement_currency="INR")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            finalized = self.connector_post(url + "/finalize/")
            self.assertEqual(finalized.status_code, 200, finalized.data)
        checkpoint = TallyFinancialCheckpoint.objects.get()
        previous = checkpoint.publication.voucher_versions.get()
        document = f"/api/tally/ledgers/{self.ledger.pk}/vouchers/{previous.voucher_id}/"
        query = {"version": previous.pk, "kind": "capture"}
        api = self.admin_api()
        pending = api.get(document, query, **headers(self.brand))
        self.assertEqual(pending.status_code, 200, pending.data)
        self.assertEqual(pending.data["business"], {"name": self.first.name})
        self.assertEqual(pending.data["source_detail_state"], "PENDING")

        details = {"source_observed": True, "entry_mode": "Accounting Voucher View", "voucher_class": "",
                   "narration": "Original receipt narration", "party_name": "Imported party", "party_address": "",
                   "party_gstin": "", "item_lines": [], "ledger_lines": [
                       {"ledger": self.ledger.name, "amount": "-20.00", "tax_rate": "", "is_party": True},
                       {"ledger": self.counter.name, "amount": "20.00", "tax_rate": "", "is_party": False}]}
        restored = {**deepcopy(original), "invoice": details, "voucher_number": "provider-display-renumbered"}
        for post in restored["postings"]:
            post["allocations"] = []
        digest = actual._movement_census({previous.external_id: previous}, ())
        scope, body, batch, url = self.prepare(actual.HISTORY, [restored], movement_currency="INR",
            movement_base=checkpoint.publication.sync_id, census_digest=digest, movement_balances=[])
        publish = actual.publish_vouchers
        with (self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope),
              mock.patch.object(actual, "publish_vouchers", side_effect=lambda run, capture:
                                publish(run, {**capture, "authorization": "enrolled_company"}))):
            self.start_batch(body, batch, url)
            finalized = self.connector_post(url + "/finalize/")
            self.assertEqual(finalized.status_code, 200, finalized.data)
        checkpoint.refresh_from_db()
        current = checkpoint.publication.voucher_versions.get()
        self.assertEqual(checkpoint.record_count, 1)
        self.assertEqual(current.voucher_id, previous.voucher_id)
        self.assertEqual(actual.movement_without_details(current.evidence), previous.evidence)
        loaded = api.get(document, query, **headers(self.brand))
        self.assertEqual(loaded.status_code, 200, loaded.data)
        self.assertEqual(loaded.data["source_detail_state"], "AVAILABLE")
        self.assertEqual(loaded.data["narration"], details["narration"])
        self.assertEqual(actual.voucher_detail_state({"invoice": {**details, "entry_mode": "Item Invoice"}}),
                         "SOURCE_UNAVAILABLE")

    def test_customer_statement_export_and_voucher_documents(self):
        from apps.business.datasets import commercial_operation

        rows = []
        for index in range(61):
            row = self.voucher_row()
            row.update(voucher_guid=f"{self.company}-{0x1000 + index:08x}", master_id=100 + index)
            row["voucher_type"] = ("Receipt", "Receipt", "Bank settlement")[index] if index < 3 else "Journal"
            rows.append(row)
        bank_receipt = rows[0]
        bank_receipt["party_ledger_guid"] = self.counter.external_id
        cancelled = {**self.voucher_row(), "state": "CANCELLED", "accounting_effect": "NON_ACCOUNTING", "postings": []}
        rows.append(cancelled)
        for row in rows:
            for post in row["postings"]:
                post["currency"] = None
                for allocation in post["allocations"]:
                    allocation["currency"] = None
        for kind, values, currency in (
            (actual.HISTORY, rows, "INR"),
            (actual.LEDGER_BALANCE, [
                {"ledger_guid": self.ledger.external_id, "amount": "-1245.00",
                 "opening_balance": "-25.00", "closing_basis": "REPORTED"},
                {"ledger_guid": self.counter.external_id, "amount": "1245.00",
                 "opening_balance": "25.00", "closing_basis": "REPORTED"},
            ], None),
        ):
            scope, body, batch, url = self.prepare(kind, values, movement_currency=currency)
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
                self.start_batch(body, batch, url, history=kind == actual.HISTORY)
                finalized = self.connector_post(url + "/finalize/")
                self.assertEqual(finalized.status_code, 200, finalized.data)
        api = self.admin_api()
        request_headers = headers(self.brand)
        activity = api.get(f"/api/tally/customers/{self.customer.pk}/outstanding/",
                           {"report": "financial", "part": "vouchers", "category": "RECEIPT"}, **request_headers)
        self.assertEqual(activity.status_code, 200, activity.data)
        receipt = next(row for row in activity.data["results"] if row["voucher_guid"] == bank_receipt["voucher_guid"])
        self.assertEqual(receipt["ledger_guid"], self.ledger.external_id)
        self.assertEqual(receipt["customer_posting_amount"], "-20.00")
        self.assertEqual(receipt["allocation_coverage"], "UNSUPPORTED")
        self.assertEqual(receipt["allocations"], [])
        path = f"/api/tally/ledgers/{self.ledger.pk}/statement/"
        first = api.get(path, {"page_size": 10}, **request_headers)
        self.assertEqual(first.status_code, 200, first.data)
        body = first.data
        self.assertTrue(body["complete"])
        self.assertEqual((body["count"], len(body["results"])), (62, 10))
        self.assertEqual(body["summary"]["opening"], "-25.00")
        self.assertEqual(body["summary"]["closing"], "-1245.00")
        self.assertEqual(body["summary"]["debit"], "1220.00")
        self.assertIsNone(body["summary"]["outstanding"])
        self.assertIsNotNone(body["next"])
        second = api.get(path, {"page": 2, "page_size": 10, "version": body["version"]}, **request_headers)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertTrue({x["id"] for x in body["results"]}.isdisjoint(x["id"] for x in second.data["results"]))
        self.assertEqual(api.get(path, {"version": "old", "export": "statement"}, **request_headers).status_code, 409)
        filtered = api.get(path, {"category": "receipts", "search": "duplicate"}, **request_headers)
        self.assertEqual(filtered.data["count"], 2)
        with mock.patch("apps.tally.customer_ledger.qualified_catalog", return_value={
            "categories": {"bank settlement": "payments"}, "run": "test-classification",
        }):
            payments = api.get(path, {"category": "payment_activity", "search": "duplicate"}, **request_headers)
        self.assertEqual(payments.status_code, 200, payments.data)
        self.assertEqual(payments.data["count"], 3)
        self.assertEqual({row["category"] for row in payments.data["results"]}, {"receipts", "payments"})
        self.assertIsNone(payments.data["summary"]["outstanding"])
        export = api.get(path, {"category": "receipts", "page_size": 10,
                                "version": filtered.data["version"], "export": "statement"}, **request_headers)
        self.assertEqual(len(export.data["results"]), 62)
        self.assertIsNone(next(x for x in export.data["results"] if x["state"] == "CANCELLED").get("debit"))
        self.assertEqual(export["Cache-Control"], "private, no-store")
        partial = api.get(path, {"from": "2026-09-01", "to": "2026-11-30"}, **request_headers)
        self.assertFalse(partial.data["complete"])
        self.assertIsNone(partial.data["summary"]["debit"])
        denied_export = api.get(path, {"from": "2026-09-01", "to": "2026-11-30", "export": "statement",
                                       "version": partial.data["version"]}, **request_headers)
        self.assertEqual(denied_export.status_code, 400)
        agent = self.admin_api(self.agent.user)
        assigned = {"customer": self.customer.pk}
        voucher_query = {"report": "financial", "part": "vouchers", "category": "RECEIPT"}
        assigned_activity = agent.get(f"/api/tally/customers/{self.customer.pk}/outstanding/",
                                      voucher_query, **request_headers)
        self.assertEqual(assigned_activity.status_code, 200, assigned_activity.data)
        self.assertEqual({row["ledger_guid"] for row in assigned_activity.data["results"]}, {self.ledger.external_id})
        self.assertIn(bank_receipt["voucher_guid"], {row["voucher_guid"] for row in assigned_activity.data["results"]})
        self.assertEqual(agent.get(path, assigned, **request_headers).status_code, 200)
        self.assertEqual(agent.get(path, **request_headers).status_code, 404)
        other, other_ledger = self.linked_customer("Unassigned customer")
        other.tally_ancestry = []
        other.save(update_fields=["tally_ancestry"])
        self.assertEqual(agent.get(f"/api/tally/ledgers/{other_ledger.pk}/statement/",
                                   {"customer": other.pk}, **request_headers).status_code, 404)
        self.assertEqual(agent.get(f"/api/tally/customers/{other.pk}/outstanding/", voucher_query,
                                   **request_headers).status_code, 404)
        for row in filtered.data["results"]:
            document = f"/api/tally/ledgers/{self.ledger.pk}/vouchers/{row['id']}/"
            args = {**assigned, "version": row["version"], "kind": row["kind"]}
            detail = agent.get(document, args, **request_headers)
            self.assertEqual(detail.status_code, 200, detail.data)
            self.assertEqual(detail.data["voucher_number"], "duplicate-number")
            self.assertEqual(detail.data["receipt_amount"], "20.00")
            self.assertIsNone(detail.data["bank_ledger"])
            self.assertEqual(detail.data["source_detail_state"], "RESTRICTED")
            self.assertEqual({p["ledger_name"] for p in detail.data["postings"]}, {self.ledger.name})
            self.assertEqual(detail.data["allocations"], [])
            self.assertEqual(detail.data["item_lines"], [])
            self.assertEqual(agent.get(document, {**args, "version": 999999}, **request_headers).status_code, 409)
            self.assertEqual(agent.get(f"/api/tally/ledgers/{other_ledger.pk}/vouchers/{row['id']}/",
                                       {**args, "customer": other.pk}, **request_headers).status_code, 404)

        self.counter.is_customer = True
        self.counter.save(update_fields=["is_customer"])
        protected = agent.get(document, args, **request_headers)
        self.assertEqual(protected.status_code, 200, protected.data)
        self.assertEqual(protected.data["receipt_amount"], "20.00")
        self.assertTrue(all(p["ledger_name"] == self.ledger.name for p in protected.data["postings"]))

        def hold_publication(signal):
            with commercial_operation(self.brand.pk, lane="accounting"):
                signal()

        def full_export():
            return self.admin_api().get(path, {"export": "statement", "version": body["version"]}, **request_headers)

        _, concurrent = commit_while_held("complete ledger export during financial publication", hold_publication,
                                         full_export, report=True)
        self.assertEqual(concurrent.status_code, 200, concurrent.data)
        self.assertEqual(len(concurrent.data["results"]), 62)

    def start_batch(self, body, batch, url, *, history=True):
        started = self.connector_post("/api/tally/sync/start/", body)
        self.assertEqual(started.status_code, 201, started.data)
        staged = self.connector_post(url + ("/vouchers/" if history else "/ledgers/"), batch)
        self.assertEqual(staged.status_code, 200, staged.data)

    def test_complete_compound_version_replacement_replay_and_conflict(self):
        row = self.voucher_row()
        scope, body, batch, url = self.prepare(actual.HISTORY, [row])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=self.scope):
            self.assertEqual(self.connector_post("/api/tally/sync/start/", body).status_code, 403)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            initial = self.connector_post("/api/tally/sync/start/", body)
            self.assertEqual(initial.status_code, 201, initial.data)
            self.assertGreaterEqual(self.connector_post(url + "/finalize/").status_code, 400)
            self.assertFalse(TallyFinancialCheckpoint.objects.exists())
            staged = self.connector_post(url + "/vouchers/", batch)
            self.assertEqual(staged.status_code, 200, staged.data)
            flipped = deepcopy(batch)
            flipped["vouchers"][0]["postings"].reverse()
            self.assertTrue(self.connector_post(url + "/vouchers/", flipped).data["duplicate"])
            finalized = self.connector_post(url + "/finalize/")
            self.assertEqual(finalized.status_code, 200, finalized.data)
            self.assertEqual(self.connector_post("/api/tally/sync/start/", body).status_code, 200)
            self.assertTrue(self.connector_post(url + "/vouchers/", flipped).data["duplicate"])
        retained = TallyVoucherVersion.objects.get()
        original = deepcopy(retained.evidence)
        self.assertEqual(original["source_epoch"], self.scope["epoch"])
        self.assertEqual(len(original["postings"]), 3)
        self.assertEqual(sum(len(p["allocations"]) for p in original["postings"]), 4)
        self.assertTrue(all("posting_guid" not in p for p in original["postings"]))
        voucher = TallyVoucher.objects.get()
        cp_before = TallyFinancialCheckpoint.objects.get().publication_id

        modified = deepcopy(row)
        modified["postings"].pop(0)
        modified["postings"][1]["amount"] = "10.00"
        modified["postings"][0]["allocations"].pop()
        scope, body, batch, url = self.prepare(actual.HISTORY, [modified])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 409)

        self.assertEqual(TallyFinancialCheckpoint.objects.get().publication_id, cp_before)
        self.assertEqual(TallyVoucher.objects.get().sync_run_id, cp_before)
        self.assertEqual(TallyOutstandingSnapshot.objects.filter(status="COMPLETE").count(), 1)

        modified["alter_id"] += 1
        scope, body, batch, url = self.prepare(actual.HISTORY, [modified])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            publication, order = commit_while_held("actual-profile fixture and administrator order",
                lambda: self.connector_post(url + "/finalize/"), lambda: self.admin_api().post(
                    "/api/orders/", {"customer": self.customer.pk, "agent": self.agent.pk},
                    format="json", **headers(self.brand)))
            self.assertEqual(publication.status_code, 200, publication.data)
            self.assertEqual(order.status_code, 201, order.data)
        voucher.refresh_from_db()
        self.assertEqual(voucher.external_id, row["voucher_guid"])
        self.assertEqual(voucher.alter_id, modified["alter_id"])
        self.assertEqual(TallyFinancialCheckpoint.objects.get().publication_id, voucher.sync_run_id)
        self.assertEqual(TallyVoucherVersion.objects.get(pk=retained.pk).evidence, original)
        active = voucher.sync_run.voucher_versions.get()
        self.assertEqual(len(active.evidence["postings"]), 2)
        self.assertEqual(sum(len(p["allocations"]) for p in active.evidence["postings"]), 1)

        scope, body, batch, url = self.prepare(actual.HISTORY, [modified])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 200)
        self.assertEqual(TallyVoucher.objects.count(), 1)
        self.assertEqual(TallyVoucherVersion.objects.filter(disposition="VERIFIED").count(), 2)
        self.assertEqual(TallyVoucherVersion.objects.get(disposition="REPLAY").evidence, {"replays_version": active.pk})

    def test_movement_observes_a_regularized_invoice_without_rewriting_verified_execution(self):
        movement = self.voucher_row()
        movement["reference_number"] = "INV-13-01"
        original = TallyVoucher.objects.create(company=self.brand, connection=self.first,
            external_id=movement["voucher_guid"], reference_number=movement["reference_number"],
            source_transport="XML", alter_id=72, is_optional=True, raw_xml="Original readback")
        job = TallyInvoiceSyncJob.objects.create(company=self.brand, connection=self.first, order=self.order,
            customer=self.customer, invoice_number=original.reference_number, idempotency_key="financial-readback",
            workspace_revision=operating_context(self.brand.pk).revision, verified_at=self.clock,
            tally_voucher_identifier=original.external_id, status="OPTIONAL_PENDING",
            invoice_snapshot={"source_epoch": self.scope["epoch"]},
            reconciliation_details={"creation_receipt": {"master_id": movement["master_id"], "company_guid": self.company}})
        original_values = TallyVoucher.objects.values().get(pk=original.pk)
        job_values = TallyInvoiceSyncJob.objects.values().get(pk=job.pk)

        mismatched = {**movement, "reference_number": "Different reference"}
        scope, start, batch, url = self.prepare(actual.HISTORY, [mismatched], movement_currency="INR")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(start, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 409)
            self.assertFalse(TallyFinancialCheckpoint.objects.exists())

        scope, start, batch, url = self.prepare(actual.HISTORY, [movement], movement_currency="INR")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(start, batch, url)
            response = self.connector_post(url + "/finalize/")
            self.assertEqual(response.status_code, 200, response.data)
        version = TallyVoucherVersion.objects.get(disposition="VERIFIED")
        self.assertEqual((version.voucher_id, version.evidence["state"]), (original.pk, "REGULAR"))
        self.assertEqual(TallyFinancialCheckpoint.objects.get().publication_id, version.run_id)
        self.assertEqual(TallyVoucher.objects.values().get(pk=original.pk), original_values)
        self.assertEqual(TallyInvoiceSyncJob.objects.values().get(pk=job.pk), job_values)
        current_voucher = actual.current_invoice_voucher(job)
        self.assertEqual((current_voucher["state"], current_voucher["number"]), ("REGULAR", movement["voucher_number"]))
        job.invoice_snapshot = {"source_epoch": str(uuid4())}
        self.assertIsNone(actual.current_invoice_voucher(job))
        admin = self.admin_api()
        listed = admin.get("/api/tally/vouchers/", {"ledger": self.counter.pk}, **headers(self.brand))
        self.assertEqual(listed.status_code, 200, listed.data)
        row, = listed.data["results"]
        self.assertEqual((row["id"], row["is_optional"], row["voucher_number"]),
                         (original.pk, False, movement["voucher_number"]))
        detail = admin.get(f"/api/tally/vouchers/{original.pk}/", **headers(self.brand))
        self.assertEqual(detail.status_code, 200, detail.data)
        self.assertEqual(detail.data["financial_verification"], "VERIFIED_FINANCIAL")
        self.assertEqual(len(detail.data["postings"]), 3)
        self.assertFalse(detail.data.get("raw_xml"))
        self.assertNotIn("allocations", detail.data["postings"][0])

        closing_rows = [
            {"ledger_guid": self.ledger.external_id, "amount": "-20.00", "closing_basis": "REPORTED"},
            {"ledger_guid": self.counter.external_id, "amount": "20.00", "closing_basis": "REPORTED"},
        ]
        scope, start, batch, url = self.prepare(actual.LEDGER_BALANCE, closing_rows)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(start, batch, url, history=False)
            response = self.connector_post(url + "/finalize/")
            self.assertEqual(response.status_code, 200, response.data)
        statement = f"/api/tally/ledgers/{self.ledger.pk}/statement/"
        current = admin.get(statement, **headers(self.brand)).data["summary"]
        self.assertEqual((current["closing"], current["closing_basis"]), ("-20.00", "TALLY_REPORTED"))
        self.assertEqual((current["opening"], current["opening_basis"]), ("0.00", "RECONCILED_FROM_CLOSING"))
        earlier = admin.get(statement, {"from": "2026-04-01", "to": "2026-10-31"}, **headers(self.brand)).data["summary"]
        self.assertEqual((earlier["opening"], earlier["closing"]), ("0.00", "-20.00"))

    def test_new_approved_financial_period_extends_the_same_baseline(self):
        original = self.voucher_row()
        added = {**original, "voucher_guid": self.company + "-000001ac", "master_id": 32, "voucher_date": "2026-11-02"}
        for records, end, expected in (([original], "2026-11-01", 200), ([original, added], "2026-11-03", 200),
                                      ([original, added], "2026-11-02", 409)):
            scope, start, batch, url = self.prepare(actual.HISTORY, records, movement_currency="INR", period_end=end)
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
                self.start_batch(start, batch, url)
                response = self.connector_post(url + "/finalize/")
                self.assertEqual(response.status_code, expected, response.data)
        checkpoint = TallyFinancialCheckpoint.objects.get()
        self.assertEqual((checkpoint.source["period_end"], checkpoint.record_count, checkpoint.cursor), ("2026-11-03", 2, 0))
        self.assertNotEqual(checkpoint.baseline_id, checkpoint.publication_id)
        self.assertEqual(TallyVoucherVersion.objects.filter(disposition="VERIFIED").count(), 2)
        self.assertEqual(TallyVoucherVersion.objects.filter(disposition="REPLAY").count(), 1)

    def test_older_settlement_edit_stays_pending_after_a_newer_publication(self):
        from types import SimpleNamespace
        from .ledger_outstandings import changed_party_ledgers

        original = self.voucher_row()
        changed = deepcopy(original)
        changed["alter_id"] += 1
        changed["postings"][0]["allocations"][0]["bill_reference"] = "Changed reference"
        for record in (original, changed):
            scope, start, batch, url = self.prepare(actual.HISTORY, [record], movement_currency="INR")
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
                self.start_batch(start, batch, url)
                response = self.connector_post(url + "/finalize/")
                self.assertEqual(response.status_code, 200, response.data)
        checkpoint = TallyFinancialCheckpoint.objects.get()
        change_date = checkpoint.publication.completed_at
        scope, start, batch, url = self.prepare(actual.HISTORY, [changed], movement_currency="INR", period_end="2026-11-02")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(start, batch, url)
            response = self.connector_post(url + "/finalize/")
            self.assertEqual(response.status_code, 200, response.data)
        checkpoint.refresh_from_db()
        state = SimpleNamespace(connection_id=self.first.pk, workspace_revision=self.scope["workspace_revision"])
        scope = {"epoch": checkpoint.source["epoch"]}
        pending = changed_party_ledgers(state, scope, checkpoint, checkpoint.baseline.completed_at)
        self.assertEqual(pending[self.ledger.external_id], change_date)
        self.assertEqual(changed_party_ledgers(state, scope, checkpoint, change_date), {})

        _, new_ledger = self.linked_customer("Amended voucher destination")
        new_ledger.external_id = self.company + "-00000003"
        new_ledger.save(update_fields=["external_id"])
        moved = deepcopy(changed)
        moved["alter_id"] += 1
        moved["party_ledger_guid"] = new_ledger.external_id
        for posting in moved["postings"]:
            if posting["ledger_guid"] == self.ledger.external_id:
                posting["ledger_guid"] = new_ledger.external_id
        approval, start, batch, url = self.prepare(actual.HISTORY, [moved], movement_currency="INR", period_end="2026-11-02")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=approval):
            self.start_batch(start, batch, url)
            response = self.connector_post(url + "/finalize/")
            self.assertEqual(response.status_code, 200, response.data)
        checkpoint.refresh_from_db()
        affected = changed_party_ledgers(state, scope, checkpoint, change_date)
        self.assertEqual(set(affected), {self.ledger.external_id, new_ledger.external_id})

    def test_movement_scope_preserves_allocations_and_requires_exact_enrichment(self):
        whole = self.voucher_row()
        movement = deepcopy(whole)
        for post in movement["postings"]:
            post["currency"] = None
            for allocation in post["allocations"]:
                allocation["currency"] = None
        whole_scope, _, _, _ = self.prepare(actual.HISTORY, [whole])
        scope, body, batch, url = self.prepare(actual.HISTORY, [movement], movement_currency="INR")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=whole_scope):
            self.assertEqual(self.connector_post("/api/tally/sync/start/", body).status_code, 403)
        mixed = deepcopy(movement)
        mixed["postings"][0]["currency"] = "USD"
        rejected_scope, rejected_start, rejected_batch, rejected_url = self.prepare(actual.HISTORY, [mixed], movement_currency="INR")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=rejected_scope):
            self.assertEqual(self.connector_post("/api/tally/sync/start/", rejected_start).status_code, 201)
            self.assertEqual(self.connector_post(rejected_url + "/vouchers/", rejected_batch).status_code, 400)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertFalse(TallyFinancialCheckpoint.objects.exists())
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 200)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 200)
            self.assertTrue(self.connector_post(url + "/vouchers/", batch).data["duplicate"])
        self.assertEqual(TallyVoucher.objects.count(), 1)
        checkpoint = TallyFinancialCheckpoint.objects.get()
        original = TallyVoucherVersion.objects.get(disposition="VERIFIED")
        self.assertEqual(checkpoint.cursor, 0)
        self.assertEqual(checkpoint.publication_id, original.run_id)
        self.assertTrue(original.run.snapshot.reconciliation["allocation_evidence_held"])
        self.assertEqual(sum(len(p["allocations"]) for p in original.evidence["postings"]), 4)

        admin = self.admin_api()
        params = {"part": "vouchers", "from": "2026-09-01", "to": "2026-09-01"}
        posted_urls = [f"/api/tally/ledgers/{ledger.pk}/" for ledger in (self.ledger, self.counter)]
        for path, sides in zip(posted_urls, (("20.00", "0.00"), ("0.00", "20.00"))):
            response = admin.get(path, params, **headers(self.brand))
            self.assertEqual(response.status_code, 200, response.data)
            row, = response.data["results"]
            self.assertEqual((row["debit"], row["credit"]), sides)
            self.assertEqual((row["id"], row["version"], row["currency"]), (original.voucher_id, original.pk, "INR"))
            self.assertEqual(response.data["source"]["period_start"], "2026-04-01")
        self.assertEqual(admin.get(posted_urls[0], {**params, "capture": "stale"}, **headers(self.brand)).status_code, 409)
        self.assertEqual(admin.get(posted_urls[0], {**params, "customer": self.customer.pk + 1}, **headers(self.brand)).status_code, 404)
        self.assertEqual(admin.get(posted_urls[0], {**params, "from": "2026-01-01"}, **headers(self.brand)).status_code, 400)
        detail_path = f"/api/tally/vouchers/{original.voucher_id}/"
        posted = admin.get(detail_path, {"part": "postings", "version": original.pk}, **headers(self.brand))
        self.assertEqual(posted.status_code, 200, posted.data)
        self.assertCountEqual([(p["debit"], p["credit"]) for p in posted.data["postings"]],
                              [("10.00", "0.00"), ("10.00", "0.00"), ("0.00", "20.00")])
        self.assertIn(self.counter.name, [p["ledger_name"] for p in posted.data["postings"]])
        self.assertFalse(any("allocations" in p for p in posted.data["postings"]))
        self.assertEqual(self.admin_api(self.agent.user).get(detail_path, {"part": "postings", "version": original.pk},
                                                               **headers(self.brand)).status_code, 403)

        report_url = f"/api/tally/customers/{self.customer.pk}/outstanding/"
        detail = {"report": "financial", "part": "vouchers", "id": whole["voucher_guid"]}
        for api in (self.admin_api(), self.admin_api(self.agent.user)):
            response = api.get(report_url, detail, **headers(self.brand))
            self.assertEqual(response.status_code, 200, response.data)
            row, = response.data["results"]
            self.assertEqual((row["currency"], row["customer_posting_amount"]), ("INR", "-20.00"))
            self.assertEqual(row["allocations"], [])
            self.assertNotIn("allocation_observations", row)
            bills = api.get(report_url, {"report": "financial", "part": "bills"}, **headers(self.brand))
            self.assertEqual((bills.data["count"], bills.data["coverage"]), (0, "UNAVAILABLE"))
        unassigned, _ = self.linked_customer("Unassigned movement customer")
        denied = self.admin_api(self.agent.user).get(f"/api/tally/customers/{unassigned.pk}/outstanding/", detail, **headers(self.brand))
        self.assertEqual(denied.status_code, 404)

        changed = deepcopy(whole)
        changed["postings"][0]["amount"] = "-11.00"
        changed["postings"][2]["amount"] = "21.00"
        scope, body, batch, url = self.prepare(actual.HISTORY, [changed])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 409)
        self.assertEqual(TallyFinancialCheckpoint.objects.get().publication_id, original.run_id)
        scope, body, batch, url = self.prepare(actual.HISTORY, [whole])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            finalized = self.connector_post(url + "/finalize/")
            self.assertEqual(finalized.status_code, 200, finalized.data)
        self.assertEqual(TallyVoucher.objects.count(), 1)
        checkpoint.refresh_from_db()
        self.assertEqual(checkpoint.baseline_id, original.run_id)
        self.assertNotEqual(checkpoint.publication_id, original.run_id)
        self.assertFalse(checkpoint.publication.snapshot.reconciliation["allocation_evidence_held"])
        original.refresh_from_db()
        self.assertIn("base_currency", original.evidence)
        self.assertEqual(original.run.snapshot.status, "SUPERSEDED")
        enriched = self.admin_api(self.agent.user).get(report_url, detail, **headers(self.brand)).data["results"]
        self.assertEqual(len(enriched), 1)
        self.assertEqual(enriched[0]["allocation_coverage"], "QUALIFIED_HISTORY")
        self.assertEqual(len(enriched[0]["allocation_observations"]), 4)
        scope, body, batch, url = self.prepare(actual.HISTORY, [movement], movement_currency="INR")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 409)
        self.assertEqual(TallyFinancialCheckpoint.objects.get().publication_id, checkpoint.publication_id)

    def test_reviewed_movement_display_change_preserves_history_at_same_alter_id(self):
        original = self.voucher_row()
        corrected = {**original, "voucher_type": "JOURNAL", "voucher_number": "renumbered"}
        base = None
        fields = ("voucher_guid", "master_id", "alter_id", "voucher_date", "voucher_type", "state")
        for row in (original, corrected):
            digest = canonical_hash([[row[field] for field in fields]])
            scope, body, batch, url = self.prepare(actual.HISTORY, [row], movement_currency="INR",
                                                  movement_base=base, census_digest=digest, movement_balances=[])
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
                self.start_batch(body, batch, url)
                result = self.connector_post(url + "/finalize/")
                self.assertEqual(result.status_code, 200, result.data)
            base = body["sync_id"]
        self.assertEqual(list(TallyVoucherVersion.objects.filter(disposition="VERIFIED").order_by("pk")
                              .values_list("evidence__voucher_number", flat=True)), ["duplicate-number", "renumbered"])
        checkpoint = TallyFinancialCheckpoint.objects.get()
        statement = self.admin_api().get(f"/api/tally/ledgers/{self.ledger.pk}/statement/", **headers(self.brand))
        self.assertEqual(statement.data["summary"]["debit"], "20.00")

        changed = deepcopy(corrected)
        changed["postings"][0]["amount"] = "-15.00"
        changed["postings"][2]["amount"] = "25.00"
        scope, body, batch, url = self.prepare(actual.HISTORY, [changed], movement_currency="INR")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 409)
        self.assertEqual(TallyFinancialCheckpoint.objects.get().publication_id, checkpoint.publication_id)
        changed["alter_id"] += 1
        digest = canonical_hash([[changed[field] for field in fields]])
        scope, body, batch, url = self.prepare(actual.HISTORY, [changed], movement_currency="INR",
                                              movement_base=base, census_digest=digest, movement_balances=[])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 409)
        self.assertEqual(TallyFinancialCheckpoint.objects.get().publication_id, checkpoint.publication_id)

    def test_reviewed_delta_publishes_only_changed_details_against_the_current_full_census(self):
        initial = self.voucher_row()
        _, unchanged = self.linked_customer("Unchanged ledger")
        unchanged.external_id = self.company + "-00000201"
        unchanged.save(update_fields=["external_id"])
        previous_balances = [
            {"ledger_guid": ledger.external_id, "amount": amount, "opening_balance": "0.00", "closing_basis": "REPORTED"}
            for ledger, amount in ((self.ledger, "-20.00"), (self.counter, "20.00"))
        ] + [{"ledger_guid": unchanged.external_id, "amount": "-125.00", "opening_balance": "-125.00",
              "closing_basis": "REPORTED"}]
        scope, body, batch, url = self.prepare(actual.LEDGER_BALANCE, previous_balances)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url, history=False)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 200)
        scope, body, batch, url = self.prepare(actual.HISTORY, [initial], movement_currency="INR")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 200)
        cp = TallyFinancialCheckpoint.objects.get()
        base = cp.publication.sync_id
        extra = {**initial, "voucher_guid": self.company + "-0000000f", "master_id": 15,
                 "alter_id": initial["alter_id"] + 1, "voucher_number": "new-voucher"}
        optional = {**extra, "voucher_guid": self.company + "-00000010", "master_id": 16,
                    "alter_id": extra["alter_id"] + 1, "state": "OPTIONAL", "accounting_effect": "NON_ACCOUNTING"}
        fields = ("voucher_guid", "master_id", "alter_id", "voucher_date", "voucher_type", "state")
        digest = canonical_hash([[row[field] for field in fields]
                                 for row in sorted([initial, extra, optional], key=lambda row: row["voucher_guid"])])
        reports = []
        for ledger, debit, credit, closing in ((self.ledger, "-40.00", "0.00", "-40.00"),
                                                (self.counter, "0.00", "40.00", "40.00")):
            zero = {"debit": "0.00", "credit": "0.00", "closing": "0.00"}
            months = [deepcopy(zero) for _ in range(8)]
            months[5] = {"debit": debit, "credit": credit, "closing": closing}
            months[6:] = [{**zero, "closing": closing}, {**zero, "closing": closing}]
            reports.append({"ledger_guid": ledger.external_id, "opening": "0.00", "months": months,
                            "report_sha256": "e" * 64})
        wrong = deepcopy(reports)
        wrong[0]["months"][7]["closing"] = "0.00"
        for candidate, evidence, status in (("0" * 64, reports, 409), (digest, wrong, 409), (digest, reports, 200)):
            scope, body, batch, url = self.prepare(actual.HISTORY, [extra, optional], movement_currency="INR",
                                                  movement_base=base, census_digest=candidate, movement_balances=evidence)
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
                self.start_batch(body, batch, url)
                self.assertEqual(self.connector_post(url + "/finalize/").status_code, status)
                if status == 200:
                    self.assertTrue(self.connector_post(url + "/vouchers/", batch).data["duplicate"])
                    self.assertEqual(self.connector_post(url + "/finalize/").status_code, 200)
            cp.refresh_from_db()
            self.assertEqual(cp.record_count, 3 if status == 200 else 1)
        self.assertEqual(cp.cursor, 0)
        self.assertEqual(cp.publication.voucher_versions.count(), 2)
        self.assertEqual(cp.publication.snapshot.customer_outstandings.count(), 2)
        statement = self.admin_api().get(f"/api/tally/ledgers/{self.ledger.pk}/statement/", **headers(self.brand))
        self.assertEqual(statement.data["count"], 3)
        self.assertEqual(statement.data["summary"]["debit"], "40.00")
        self.assertEqual(statement.data["summary"]["closing"], "-40.00")
        with transaction.atomic():
            # Park the exact dataset and retain the enabled connector, as in a year switch.
            from apps.business.models import CommercialDataset

            CommercialDataset.objects.filter(pk=self.a.pk).update(status="ARCHIVED", archived_at=timezone.now())
            path = "/api/tally/outstanding/summary/"
            params = {"report": "archive", "company": self.brand.pk, "part": "vouchers",
                      "dataset": self.a.pk, "connection": self.first.pk, "component": actual.HISTORY,
                      "capture": str(cp.publication.sync_id)}
            history = self.admin_api().get(path, params, **headers(self.brand))
            self.assertEqual(history.status_code, 200, history.data)
            self.assertEqual({row["voucher_guid"] for row in history.data["results"]},
                             {initial["voucher_guid"], extra["voucher_guid"], optional["voucher_guid"]})
            retained = next(row for row in history.data["results"] if row["voucher_guid"] == initial["voucher_guid"])
            document_params = {**params, "part": "voucher_document", "version": retained["version_id"]}
            document = self.admin_api().get(path, document_params, **headers(self.brand))
            self.assertEqual(document.status_code, 200, document.data)
            self.assertEqual(document.data["document"]["voucher_number"], initial["voucher_number"])
            self.assertEqual(document.data["document"]["business"]["name"], self.first.name)
            self.assertCountEqual(
                [(row["ledger_name"], row["debit"], row["credit"], row["currency"])
                 for row in document.data["document"]["postings"]],
                [(self.ledger.name, "10.00", "0.00", "INR")] * 2
                + [(self.counter.name, "0.00", "20.00", "INR")],
            )
            self.assertEqual(self.admin_api(self.agent.user).get(path, document_params, **headers(self.brand)).status_code, 403)
            self.assertEqual(self.admin_api().get(path, {**document_params, "version": 999999},
                                                 **headers(self.brand)).status_code, 404)
            self.assertEqual(self.admin_api().get(path, {**params, "from": "2027-04-01", "to": "2028-03-31"},
                                                 **headers(self.brand)).data["count"], 0)
            balances = self.admin_api().get(path, {**params, "part": "balances", "component": actual.LEDGER_BALANCE},
                                           **headers(self.brand))
            self.assertEqual(balances.status_code, 200, balances.data)
            self.assertEqual(balances.data["results"][0]["signed_amount"], "-40.00")
            transaction.set_rollback(True)
        scope, body, batch, url = self.prepare(actual.HISTORY, [extra, optional], movement_currency="INR",
                                              movement_base=base, census_digest=digest, movement_balances=reports)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 409)
        self.assertEqual(TallyFinancialCheckpoint.objects.get().publication_id, cp.publication_id)

        # A later Optional-only delta has no affected-ledger report to replace the witness.
        new_optional = {**optional, "voucher_guid": self.company + "-00000011", "master_id": 17,
                        "alter_id": optional["alter_id"] + 1, "voucher_date": "2026-11-02"}
        rows = [initial, extra, optional, new_optional]
        digest = canonical_hash([[row[field] for field in fields]
                                 for row in sorted(rows, key=lambda row: row["voucher_guid"])])
        scope, body, batch, url = self.prepare(actual.HISTORY, [new_optional], movement_currency="INR",
                                              period_end="2026-11-02", movement_base=cp.publication.sync_id,
                                              census_digest=digest, movement_balances=[])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 200)
        path = f"/api/tally/ledgers/{self.ledger.pk}/statement/"
        statement = self.admin_api().get(path, **headers(self.brand)).data
        self.assertEqual(statement["summary"]["opening"], "0.00")
        self.assertEqual(statement["summary"]["closing"], "-40.00")
        self.assertEqual(statement["summary"]["latest_as_of"], "2026-11-01")
        self.assertEqual({row["balance"] for row in statement["results"] if row["accounting_effect"] == "POSTED"},
                         {"-20.00", "-40.00"})
        overview = self.admin_api().get(f"/api/tally/customers/{self.customer.pk}/outstanding/",
                                        {"report": "financial", "part": "overview"}, **headers(self.brand))
        balance, = overview.data["ledger_balance"]
        self.assertEqual(balance["closing_basis"], "RECONCILED_MOVEMENTS")
        self.assertEqual(balance["closing_amount"], "-40.00")
        self.assertEqual(balance["opening"]["amount"], "0.00")
        self.assertEqual(balance["source"]["accounting_as_of"], "2026-11-01")
        self.assertEqual(overview.data["outstanding"], [])
        unchanged_path = f"/api/tally/ledgers/{unchanged.pk}/statement/"
        unchanged_summary = self.admin_api().get(unchanged_path, **headers(self.brand)).data["summary"]
        self.assertEqual((unchanged_summary["opening"], unchanged_summary["closing"]), ("-125.00", "-125.00"))
        self.assertEqual(unchanged_summary["latest_as_of"], "2026-11-01")

        # A replacement full movement capture is outside the reviewed delta chain.
        scope, body, batch, url = self.prepare(actual.HISTORY, rows, movement_currency="INR", period_end="2026-11-03")
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 200)
        summary = self.admin_api().get(path, **headers(self.brand)).data["summary"]
        self.assertIsNone(summary["opening"])
        self.assertIsNone(summary["closing"])
        self.assertEqual(summary["latest_closing"], "-40.00")
        unchanged_summary = self.admin_api().get(unchanged_path, **headers(self.brand)).data["summary"]
        self.assertIsNone(unchanged_summary["opening"])
    def test_all_ledger_balance_preserves_zero_without_claiming_official_outstanding(self):
        zero = {"ledger_guid": self.ledger.external_id, "closing_basis": "RECONCILED_ZERO",
                "amount": "0.00", "opening_balance": "-25.00"}
        other = {"ledger_guid": self.counter.external_id, "closing_basis": "REPORTED", "amount": "25.00"}
        scope, body, batch, url = self.prepare(actual.LEDGER_BALANCE, [zero])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url, history=False)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 409)
        scope, body, batch, url = self.prepare(actual.LEDGER_BALANCE, [zero, other])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=self.scope):
            self.assertEqual(self.connector_post("/api/tally/sync/start/", body).status_code, 403)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url, history=False)
            result = self.connector_post(url + "/finalize/")
            self.assertEqual(result.status_code, 200, result.data)
            self.assertTrue(self.connector_post(url + "/ledgers/", batch).data["duplicate"])
        snapshot = TallyOutstandingSnapshot.objects.get(status="COMPLETE")
        self.assertEqual(snapshot.customer_outstandings.count(), 2)
        self.assertIsNone(snapshot.customer_outstandings.get(ledger=self.counter).customer)
        self.assertEqual(snapshot.bills.count(), 0)
        self.assertFalse(TallyFinancialCheckpoint.objects.exists())
        for api in (self.admin_api(), self.admin_api(self.agent.user)):
            report = api.get(f"/api/tally/customers/{self.customer.pk}/outstanding/", {"report": "financial"},
                             **headers(self.brand))
            self.assertEqual(report.status_code, 200, report.data)
            balance, = report.data["ledger_balance"]
            self.assertEqual((balance["closing_amount"], balance["currency"], balance["closing_basis"]),
                             ("0.00", "INR", "RECONCILED_ZERO"))
            self.assertEqual(balance["opening"]["amount"], "-25.00")
            self.assertEqual(balance["source"]["accounting_as_of"], "2026-11-01")
            self.assertEqual(report.data["coverage"]["outstanding_scope"], "UNAVAILABLE")
            bills = api.get(f"/api/tally/customers/{self.customer.pk}/outstanding/",
                            {"report": "financial", "part": "bills"}, **headers(self.brand))
            self.assertEqual(bills.data["availability"], "UNAVAILABLE")
            self.assertNotIn("verified_zero_bills", bills.data)

    def test_later_movement_capture_does_not_show_old_reported_closing_as_current(self):
        initial = self.voucher_row()
        changed = deepcopy(initial)
        changed["alter_id"] += 1
        changed["postings"][0]["amount"] = "-15.00"
        changed["postings"][2]["amount"] = "25.00"
        balances = [{"ledger_guid": ledger.external_id, "closing_basis": "REPORTED", "amount": amount}
                    for ledger, amount in ((self.ledger, "-20.00"), (self.counter, "20.00"))]
        path = f"/api/tally/ledgers/{self.ledger.pk}/statement/"
        for kind, records, currency, closing in (
            (actual.LEDGER_BALANCE, balances, None, None),
            (actual.HISTORY, [initial], "INR", "-20.00"),
            (actual.HISTORY, [changed], "INR", None),
        ):
            scope, body, batch, url = self.prepare(kind, records, movement_currency=currency)
            with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
                self.start_batch(body, batch, url, history=kind == actual.HISTORY)
                finalized = self.connector_post(url + "/finalize/")
                self.assertEqual(finalized.status_code, 200, finalized.data)
            if kind == actual.HISTORY:
                statement = self.admin_api().get(path, **headers(self.brand))
                self.assertEqual(statement.data["summary"]["closing"], closing)
                self.assertEqual(statement.data["summary"]["latest_closing"], "-20.00")

    def test_official_outstanding_requires_complete_ledger_census_and_separate_approval(self):
        other, second = self.linked_customer("Explicit zero buyer")
        second.external_id = self.company + "-00000003"
        second.save(update_fields=["external_id"])
        row = {"ledger_guid": self.ledger.external_id, "currency": "INR", "receivable": "80.00", "credit": "25.00",
               "on_account_receivable": "5.00", "on_account_credit": "15.00",
               "bills": [{"bill_reference": "B-1", "bill_date": "2026-03-31", "due_date": "2026-10-15",
                          "side": "RECEIVABLE", "amount": "75.00", "original_amount": "100.00"},
                         {"bill_reference": "OFFSET", "bill_date": "2026-10-01", "due_date": None,
                          "side": "CREDIT", "amount": "10.00"}]}
        scope, body, batch, url = self.prepare(actual.OUTSTANDING, [row])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url, history=False)
            self.assertEqual(self.connector_post(url + "/finalize/").status_code, 409)
        self.assertEqual(self.summary()["availability"], "UNAVAILABLE")
        zero = {"ledger_guid": second.external_id, "currency": "INR", "receivable": "0.00", "credit": "0.00", "bills": [],
                "on_account_receivable": "0.00", "on_account_credit": "0.00"}
        scope, body, batch, url = self.prepare(actual.OUTSTANDING, [row, zero])
        missing_side = {key: value for key, value in row.items() if key != "on_account_credit"}
        self.assertFalse(OfficialOutstandingBatchInput(data={**batch, "rows": [missing_side, zero]}).is_valid())
        inferred_zero = {key: value for key, value in zero.items() if not key.startswith("on_account_")}
        self.assertFalse(OfficialOutstandingBatchInput(data={**batch, "rows": [row, inferred_zero]}).is_valid())
        mismatched = {**row, "on_account_credit": "14.00"}
        wrong_scope, wrong_body, wrong_batch, wrong_url = self.prepare(actual.OUTSTANDING, [mismatched, zero])
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=wrong_scope):
            self.assertEqual(self.connector_post("/api/tally/sync/start/", wrong_body).status_code, 201)
            self.assertEqual(self.connector_post(wrong_url + "/ledgers/", wrong_batch).status_code, 400)
        with self.settings(TALLY_ACTUAL_MASTER_BASELINE=scope):
            self.start_batch(body, batch, url, history=False)
            publication, order = commit_while_held("official-outstanding fixture and agent order",
                lambda: self.connector_post(url + "/finalize/"), lambda: self.admin_api(self.agent.user).post(
                    "/api/orders/", {"customer": self.customer.pk}, format="json", **headers(self.brand)))
            self.assertEqual(publication.status_code, 200, publication.data)
            self.assertEqual(order.status_code, 201, order.data)
            self.assertTrue(self.connector_post(url + "/ledgers/", batch).data["duplicate"])
        self.assertEqual(self.summary()["total_receivable"], "80.00")
        self.assertEqual(self.summary()["total_credit"], "25.00")
        admin = self.admin_api().get(f"/api/tally/customers/{other.pk}/outstanding/", **headers(self.brand))
        self.assertEqual(admin.data["receivable_amount"], "0.00")
        self.assertEqual(admin.data["lines"][0]["on_account_credit"], "0.00")
        empty_bills = self.admin_api().get(f"/api/tally/customers/{other.pk}/outstanding/",
            {"report": "financial", "part": "bills"}, **headers(self.brand))
        self.assertEqual(empty_bills.status_code, 200, empty_bills.data)
        self.assertEqual((empty_bills.data["availability"], empty_bills.data["coverage"], empty_bills.data["results"]),
                         ("VERIFIED", "COMPLETE", []))
        self.assertEqual(empty_bills.data["verified_zero_bills"]["accounting_as_of"], "2026-11-01")
        agent = self.admin_api(self.agent.user).get(f"/api/tally/customers/{self.customer.pk}/outstanding/",
                                                   **headers(self.brand))
        self.assertEqual(agent.status_code, 200, agent.data)
        self.assertEqual(agent.data["receivable_amount"], "80.00")
        self.assertEqual(agent.data["lines"][0]["on_account_receivable"], "5.00")
        self.assertEqual(agent.data["lines"][0]["on_account_credit"], "15.00")
        report = self.admin_api(self.agent.user).get(f"/api/tally/customers/{self.customer.pk}/outstanding/",
            {"report": "financial"}, **headers(self.brand))
        self.assertEqual(report.data["outstanding"][0]["on_account_credit"], "15.00")
        statement = self.admin_api().get(f"/api/tally/ledgers/{self.ledger.pk}/statement/", **headers(self.brand))
        totals = statement.data["summary"]["outstanding"]
        self.assertEqual((totals["amount"], totals["credit"], totals["on_account_credit"]), ("80.00", "25.00", "15.00"))
        bills = self.admin_api(self.agent.user).get(f"/api/tally/customers/{self.customer.pk}/outstanding/",
            {"report": "financial", "part": "bills"}, **headers(self.brand))
        self.assertEqual(bills.status_code, 200, bills.data)
        by_side = {row["status"]: row for row in bills.data["results"]}
        self.assertEqual(set(by_side), {"PENDING", "CREDIT"})
        self.assertEqual(by_side["PENDING"]["aging_status"], "OVERDUE")
        self.assertEqual(by_side["PENDING"]["bill_date"], "2026-03-31")
        self.assertEqual(by_side["PENDING"]["original_amount"], "100.00")
        self.assertEqual(by_side["PENDING"]["pending_amount"], "75.00")
        self.assertNotIn("original_amount", by_side["CREDIT"])
        self.assertEqual(by_side["PENDING"]["as_of"], "2026-11-01")
        self.assertIsNone(by_side["PENDING"]["bill_guid"])
        self.assertTrue(by_side["PENDING"]["snapshot_row_id"])
        self.assertFalse(TallyFinancialCheckpoint.objects.exists())
        snapshot = TallyOutstandingSnapshot.objects.get(status="COMPLETE")
        self.assertEqual(snapshot.bills.count(), 2)
        self.assertTrue(all("snapshot_row_id" in bill.source_evidence for bill in snapshot.bills.all()))
        self.assertTrue(all("bill_guid" not in bill.source_evidence for bill in snapshot.bills.all()))
        from apps.business.models import CommercialDataset

        CommercialDataset.objects.filter(pk=self.a.pk).update(status="ARCHIVED", archived_at=timezone.now())
        archive = self.admin_api().get("/api/tally/outstanding/summary/", {
            "report": "archive", "company": self.brand.pk, "part": "bills", "dataset": self.a.pk,
            "connection": self.first.pk, "component": actual.OUTSTANDING, "capture": str(snapshot.sync_run.sync_id),
        }, **headers(self.brand))
        self.assertEqual(archive.status_code, 200, archive.data)
        carried = next(bill for bill in archive.data["results"] if bill["bill_reference"] == "B-1")
        self.assertEqual((carried["bill_date"], carried["due_date"], carried["original_amount"], carried["pending_amount"]),
                         ("2026-03-31", "2026-10-15", "100.00", "75.00"))
