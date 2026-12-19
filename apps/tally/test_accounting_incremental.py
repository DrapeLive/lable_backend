import json
import os
from copy import deepcopy
from datetime import date
from unittest import mock, skipUnless
from uuid import uuid4

from django.test import override_settings
from django.utils import timezone

from apps.business.datasets import operating_context
from apps.business.models import Brand
from apps.business.test_commercial_relationships import accounting_fixture
from apps.business.test_phase_one_cutover import headers

from . import accounting_incremental as inc, test_financial_capture, test_fleet, test_voucher_history
from .financial_capture import FINANCIAL
from .master_sync import COMPONENTS
from .models import TallyFinancialCheckpoint, TallyLedger, TallyOutstandingSnapshot, TallyVoucher, TallyVoucherVersion
from .services import canonical_hash
from .test_activation import ActivationFixture
from .test_master_sync import MasterSyncTests

VOUCHER_FIXTURE = test_voucher_history.VoucherHistoryTests


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires verified disposable PostgreSQL")
@override_settings(TALLY_SYNTHETIC_MASTER_ENABLED=True, TALLY_SYNTHETIC_ACCOUNTING_ENABLED=True,
                   TALLY_SYNTHETIC_FLEET_ENABLED=True)
class IncrementalAccountingTests(ActivationFixture):
    fleet_url = test_fleet.FleetTests.fleet_url
    claims_url = test_fleet.FleetTests.claims_url
    clear = test_fleet.FleetTests.clear
    admin_fleet = test_fleet.FleetTests.admin_fleet
    post = test_fleet.FleetTests.post
    get = test_fleet.FleetTests.get
    initialize = test_fleet.FleetTests.initialize
    operate = test_fleet.FleetTests.operate
    window = test_fleet.FleetTests.window
    close = test_fleet.FleetTests.close
    queue = test_fleet.FleetTests.queue
    acquire = test_fleet.FleetTests.acquire
    independent = test_fleet.FleetTests.independent
    send = MasterSyncTests.send
    bill = VOUCHER_FIXTURE.bill
    allocation = VOUCHER_FIXTURE.allocation

    def setUp(self):
        super().setUp()
        self.owner, self.other = self.initialize(2)
        self.epoch = str(uuid4())
        self.company = self.first.external_id
        self.accounting_date = date(2026, 10, 31)
        self.master = 100
        self.type_guid = str(uuid4())
        self.counter = TallyLedger.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
                                                  name="Counterparty", parent_group=self.group)
        self.benchmark_party_ids = [str(uuid4()) for _ in range(11)] if int(
            os.environ.get("STOCKFLOW_PHASE12D2_BENCHMARK") or "0",
        ) > 1000 else []
        self.master_baseline()

    def master_baseline(self):
        window = self.window(self.owner)
        lease = self.acquire(self.owner, window)
        start = self.post(self.fleet_url, {"action": "start_master", "request": lease["id"], "synthetic_master": True},
                          self.owner, window=window, lease=lease)
        self.assertEqual(start.status_code, 200, start.data)
        self.headers = {"device": self.owner, "window": window, "lease": lease}
        u = MasterSyncTests.upsert
        rows = dict.fromkeys(COMPONENTS, [])
        counter_group = str(uuid4())
        rows.update(ledger_groups=[u(self.group_id, "Sundry Debtors"), u(counter_group, "Sales Accounts")],
                    ledgers=[u(self.ledger_id, "A Buyer", group_external_id=self.group_id),
                             u(self.counter.external_id, self.counter.name, group_external_id=counter_group)],
                    voucher_types=[u(self.type_guid, "Configured label", guid=self.type_guid)])
        rows["ledgers"].extend(u(identity, f"Scalability buyer {index}", group_external_id=self.group_id)
                              for index, identity in enumerate(self.benchmark_party_ids))
        args = MasterSyncTests.envelope(self, {}, rows, "FULL", 5)
        MasterSyncTests.publish(self, *args)

    def open_request(self):
        window = self.window(self.owner)
        lease = self.acquire(self.owner, window)
        self.headers = {"device": self.owner, "window": window, "lease": lease}
        response = self.send(self.fleet_url, {"action": "start_master", "request": lease["id"], inc.ADMISSION: True})
        self.assertEqual(response.status_code, 200, response.data)
        response = self.checkpoints()
        self.assertEqual(response.status_code, 200, response.data)
        self.checkpoint_response_bytes = len(response.content)
        return response.data["checkpoint"]

    def checkpoints(self, **parameters):
        return self.send("/api/tally/sync/financial-checkpoint/", {
            "sync_request_id": self.headers["lease"]["id"], **parameters,
        })

    def new_voucher(self, number, kind, amount, allocations, **fields):
        return VOUCHER_FIXTURE.make_voucher(self, number, kind, amount, allocations,
                                            voucher_type_guid=self.type_guid, **fields)

    def envelope(self, old, vouchers, bills, strategy, upper, *, coverage=None, epoch=None, page_size=500):
        epoch = epoch or self.epoch
        lower = 0 if strategy == "FULL" else old["cursor"]
        window = str(uuid4())
        # The envelope only supplies a top-level marker. Nested source evidence remains read-only.
        records = sorted(({**row, "change_marker": row.get("change_marker", 0)} for row in vouchers),
                         key=lambda row: (row["change_marker"], row["voucher_guid"]))
        batches = [records[i:i + page_size] for i in range(0, len(records), page_size)] or [[]]
        bill_batches = [bills[index:index + 1000] for index in range(0, len(bills), 1000)]
        if len(bill_batches) > len(batches):
            batches.extend([] for _ in range(len(bill_batches) - len(batches)))
        if len(records) > 1000:
            # Match canonical_hash one row at a time without materializing another complete source JSON string.
            from hashlib import sha256

            digest_builder = sha256()
            digest_builder.update(("[" + json.dumps(window) + ",[").encode())
            for index, collection in enumerate((records, bills)):
                if index:
                    digest_builder.update(b"],[")
                for position, row in enumerate(collection):
                    if position:
                        digest_builder.update(b",")
                    digest_builder.update(json.dumps(row, sort_keys=True, separators=(",", ":"), default=str).encode())
            digest_builder.update(b"]]")
            digest = digest_builder.hexdigest()
        else:
            digest = canonical_hash([window, records, bills])
        packets = [{"batch_index": i, "company_guid": self.company, "envelope_sha256": digest,
                    "window": window, "lower": lower, "upper": upper, "terminal": i == len(batches) - 1,
                    "vouchers": page, "bills": bill_batches[i] if i < len(bill_batches) else []} for i, page in enumerate(batches)]
        census = coverage if coverage is not None else records
        count = len(census)
        if strategy == "NATIVE":
            proof = {row["voucher_guid"]: [inc.fingerprint(row), row["alter_id"]] for row in records}
        else:
            proof = {row["voucher_guid"]: [inc.fingerprint(row), row["alter_id"]] for row in census}
        sync_id = str(uuid4())
        manifest = {
            "tally_company_identifier": self.company, "source_snapshot_at": timezone.now().isoformat(),
            "sync_request_id": self.headers["lease"]["id"], "sync_id": sync_id, "expected_batches": 0,
            "total_ledger_count": 0, "expected_voucher_batches": len(packets), "total_voucher_count": len(records),
            FINANCIAL: {
                "protocol": "SYNTHETIC_FINANCE_V1", "company_guid": self.company, "capture_type": "VOUCHER_HISTORY",
                "transport": "XML", "completeness": "COMPLETE", "period_start": "2026-10-01", "period_end": "2026-10-31",
                "accounting_date": self.accounting_date.isoformat(), "bill_count": len(bills),
                "voucher_categories": sorted(inc.CATEGORIES), "envelope_sha256": digest,
                inc.WINDOW: {"profile": inc.PROFILE, "scope": "COMPANY_ALL_DATES", "epoch": epoch, "window": window,
                    "strategy": strategy, "previous": old["publication"] if old else None, "lower": lower, "upper": upper,
                    "page_digest": canonical_hash([canonical_hash(page) for page in packets]),
                    "coverage_count": count, "coverage_digest": canonical_hash(proof)},
            },
        }
        return manifest, "/api/tally/sync/" + sync_id, packets

    def stage(self, body, url, pages):
        started = self.send("/api/tally/sync/start/", body)
        self.assertEqual(started.status_code, 201, started.data)
        for page in pages:
            result = self.send(url + "/vouchers/", page)
            self.assertEqual(result.status_code, 200, result.data)

    def publish(self, body, url, pages):
        self.stage(body, url, pages)
        response = self.send(url + "/finalize/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "COMPLETED")
        self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
        return response

    def committed(self):
        return TallyFinancialCheckpoint.objects.get(connection=self.first)

    def current(self):
        return {row.external_id: row for row in inc.current_versions(self.committed())}

    def summary(self, **period):
        return self.admin_api().get("/api/tally/outstanding/summary/", period, **headers(self.brand))

    def independently_verify_balance(self, kind, rows, completeness="COMPLETE"):
        from datetime import timedelta

        self.as_of = timezone.now() - timedelta(seconds=2)
        fixture = test_financial_capture.FinancialCaptureTests
        start = fixture.make_capture(self, capture_type=kind, count=len(rows), completeness=completeness)
        window = self.window(self.owner)
        self.headers = {"device": self.owner, "window": window}
        opened = self.send("/api/tally/sync/start/", start)
        self.assertEqual(opened.status_code, 201, opened.data)
        result = opened
        if completeness == "COMPLETE":
            url = "/api/tally/sync/" + opened.data["sync_id"]
            staged = self.send(url + "/ledgers/", {"batch_index": 0, "company_guid": self.company,
                               "envelope_sha256": start[FINANCIAL]["envelope_sha256"], "rows": rows})
            self.assertEqual(staged.status_code, 200, staged.data)
            result = self.send(url + "/finalize/")
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(self.close(self.owner, window).status_code, 200)
        return result.data

    def test_continuous_history_recovery_and_independent_balances(self):
        original_stock = self.stock.stock
        approval = canonical_hash(self.invoice.approved_tally_snapshot)
        bill = {**self.bill("Invoice-100", "100.00"), "bill_date": "2025-09-04"}
        sale = self.new_voucher("Invoice-100", "SALES", "100.00", [self.allocation("100.00", bill, "NEW_BILL")])
        body, url, pages = self.envelope(self.open_request(), [sale], [bill], "FULL", 10)
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
        for target in ("TallyBillOutstanding", "TallyVoucherVersion"):
            with mock.patch(f"apps.tally.voucher_history.{target}.objects.bulk_create", side_effect=RuntimeError("stage rollback")):
                self.assertEqual(self.send(url + "/vouchers/", pages[0]).status_code, 500)
            staged = TallyOutstandingSnapshot.objects.get(sync_run__sync_id=body["sync_id"])
            self.assertFalse(staged.bills.exists())
            self.assertFalse(staged.sync_run.voucher_versions.exists())
            self.assertFalse(staged.sync_run.voucher_batches.exists())
        self.assertEqual(self.send(url + "/vouchers/", pages[0]).status_code, 200)
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 200)
        self.assertTrue(self.send(url + "/vouchers/", pages[0]).data["duplicate"])
        conflicting = deepcopy(pages[0])
        conflicting["vouchers"][0]["voucher_number"] = "Conflicting"
        self.assertEqual(self.send(url + "/vouchers/", conflicting).status_code, 409)
        self.assertFalse(TallyFinancialCheckpoint.objects.exists())
        self.assertEqual(self.send(url + "/finalize/").status_code, 200)
        self.assertEqual(self.send(url + "/finalize/").status_code, 200)
        baseline = self.committed()
        self.assertEqual(baseline.cursor, 10)
        initial_version = self.current()[sale["voucher_guid"]]
        old_hash = canonical_hash(initial_version.evidence)
        self.assertEqual(self.operate(self.owner, "recover_accounting_capture", completion=self.clear).data,
                         {"recovered": True, "published": True})

        previous = self.open_request()
        retained = self.checkpoints(publication=previous["publication"])
        self.assertEqual(retained.data["fingerprints"][sale["voucher_guid"]], [inc.fingerprint(sale), 1])
        receipt = self.new_voucher("Receipt-1", "RECEIPT", "-40.00", [self.allocation("-40.00", bill)], change_marker=11)
        foreign = self.new_voucher("USD advance", "RECEIPT", "-5.00",
            [self.allocation("-5.00", classification="ADVANCE")], currency="USD", voucher_date="2025-09-28", change_marker=11)
        for row, base in zip(foreign["postings"], ("-420.00", "420.00")):
            row.update(base_currency="INR", base_amount=base)
        bill_after = {**bill, "amount": "60.00"}
        body, url, pages = self.envelope(previous, [receipt, foreign], [bill_after], "NATIVE", 11,
                                         coverage=[sale, receipt, foreign], page_size=1)
        self.assertEqual(self.send("/api/tally/sync/start/", body).status_code, 201)
        self.assertEqual(self.send(url + "/vouchers/", pages[1]).status_code, 409)
        self.assertEqual(self.send(url + "/vouchers/", pages[0]).status_code, 200)
        self.assertEqual(self.send(url + "/finalize/").status_code, 400)
        self.assertEqual(self.send(url + "/vouchers/", pages[1]).status_code, 200)
        with mock.patch("apps.tally.accounting_incremental.advance", side_effect=RuntimeError("checkpoint rollback")):
            self.assertEqual(self.send(url + "/finalize/").status_code, 500)
        self.assertEqual(self.committed().publication_id, baseline.publication_id)
        self.assertFalse(TallyVoucher.objects.filter(connection=self.first, external_id=receipt["voucher_guid"]).exists())
        self.assertEqual(self.send(url + "/finalize/").status_code, 200)
        self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
        self.assertEqual(self.committed().cursor, 11)

        previous = self.open_request()
        changed = deepcopy(receipt)
        changed.update(alter_id=2, change_marker=12, voucher_number="Receipt-1 amended", voucher_date="2025-09-30")
        changed["postings"][0]["allocations"] = [self.allocation("-35.00", bill),
            self.allocation("-5.00", classification="ON_ACCOUNT")]
        cancelled = {**sale, "state": "CANCELLED", "alter_id": 2, "change_marker": 12}
        deleted = {**foreign, "state": "DELETED", "alter_id": 2, "change_marker": 12}
        debit = self.new_voucher("Adjustment", "DEBIT_NOTE", "7.00",
            [self.allocation("7.00", classification="ON_ACCOUNT")], change_marker=12)
        expected = [changed, cancelled, deleted, debit]
        self.publish(*self.envelope(previous, expected, [{**bill, "amount": "65.00"}], "NATIVE", 12, coverage=expected))
        self.assertEqual(canonical_hash(TallyVoucherVersion.objects.get(pk=initial_version.pk).evidence), old_hash)
        self.assertEqual([(row.evidence["state"], row.voucher_id) for row in self.current().values()
                          if row.external_id == sale["voucher_guid"]], [("CANCELLED", initial_version.voucher_id)])
        self.assertEqual(self.current()[foreign["voucher_guid"]].evidence["state"], "DELETED")
        october = self.summary(report="financial", **{"from": "2026-10-01", "to": "2026-10-31"})
        september = self.summary(report="financial", **{"from": "2025-09-01", "to": "2025-09-30"})
        self.assertEqual(october.status_code, 200, october.data)
        self.assertEqual(september.status_code, 200, september.data)
        oct_inr = next(entry for entry in october.data["currencies"] if entry["currency"] == "INR")
        sep_inr = next(entry for entry in september.data["currencies"] if entry["currency"] == "INR")
        self.assertNotIn("receipt", oct_inr)
        self.assertNotIn("sales", oct_inr)
        self.assertEqual(sep_inr["receipt"], "40.00")
        self.assertEqual(oct_inr["debit_note"], "7.00")
        self.assertNotIn("receivable", oct_inr)

        previous = self.open_request()
        reset = str(uuid4())
        obsolete = self.envelope(previous, [], [], "NATIVE", 12, epoch=reset, coverage=expected)
        self.assertEqual(self.send("/api/tally/sync/start/", obsolete[0]).status_code, 409)
        restored = self.envelope(previous, [{**row, "change_marker": 0} for row in expected], [], "FULL", 1, epoch=reset)
        self.assertEqual(self.send("/api/tally/sync/start/", restored[0]).status_code, 409)
        window = restored[0][FINANCIAL][inc.WINDOW]
        reset_approval = {key: window[key] for key in ("previous", "upper", "coverage_count", "coverage_digest", "page_digest")}
        reset_approval["source"] = {**previous["source"], "epoch": reset}
        with override_settings(TALLY_SYNTHETIC_ACCOUNTING_REBASELINE_APPROVAL={**reset_approval, "page_digest": "0" * 64}):
            self.assertEqual(self.send("/api/tally/sync/start/", restored[0]).status_code, 409)
        from django.db import connection

        projection_updates = []

        def count_projection_updates(execute, sql, params, many, context):
            if sql.startswith('UPDATE "tally_tallyvoucher"'):
                projection_updates.append(sql)
            return execute(sql, params, many, context)

        with (override_settings(TALLY_SYNTHETIC_ACCOUNTING_REBASELINE_APPROVAL=reset_approval),
              connection.execute_wrapper(count_projection_updates)):
            self.publish(*restored)
        self.assertEqual(len(projection_updates), 1)
        self.epoch = reset
        previous = self.open_request()
        omitted = self.envelope(previous, [], [], "FINGERPRINT", 2, coverage=expected[:-1])
        self.stage(*omitted)
        failed = self.send(omitted[1] + "/finalize/")
        self.assertEqual(failed.status_code, 400, failed.data)
        self.assertEqual(self.committed().cursor, 1)
        self.assertEqual(self.operate(self.owner, "recover_accounting_capture", completion=self.clear).status_code, 200)

        previous = self.open_request()
        self.publish(*self.envelope(previous, [], [], "FINGERPRINT", 2, coverage=expected))
        after = self.current()
        # This expectation is calculated from the fixture, independently of report selection.
        self.assertEqual({key: (row.evidence["voucher_number"], row.evidence["state"],
                                 len(row.evidence["postings"][0]["allocations"])) for key, row in after.items()}, {
            changed["voucher_guid"]: ("Receipt-1 amended", "REGULAR", 2),
            cancelled["voucher_guid"]: ("Invoice-100", "CANCELLED", 1),
            deleted["voucher_guid"]: ("USD advance", "DELETED", 1),
            debit["voucher_guid"]: ("Adjustment", "REGULAR", 1),
        })
        self.assertEqual(self.committed().cursor, 2)
        untouched = Brand.objects.create(name="Isolated tenant")
        _, other, _ = accounting_fixture(untouched)
        self.assertFalse(TallyFinancialCheckpoint.objects.filter(connection=other).exists())
        self.stock.refresh_from_db()
        self.invoice.refresh_from_db()
        self.assertEqual(self.stock.stock, original_stock)
        self.assertEqual(canonical_hash(self.invoice.approved_tally_snapshot), approval)
        self.assertFalse(TallyOutstandingSnapshot.objects.filter(connection=self.first,
                         reconciliation__financial_capture__capture_type="OUTSTANDING", status="COMPLETE").exists())
        f = test_financial_capture.FinancialCaptureTests
        rejected = self.independently_verify_balance("OUTSTANDING", [], "FAILED")
        self.assertEqual(rejected["status"], "FAILED")
        self.assertEqual(self.summary().data["availability"], "UNAVAILABLE")
        verified = self.independently_verify_balance("OUTSTANDING", [f.row(self, "0.00", "ZERO")])
        self.assertEqual(verified["status"], "COMPLETED")
        self.assertEqual(self.summary().data["total_receivable"], "0.00")
        closing = self.independently_verify_balance("LEDGER_BALANCE", [f.row(self, "65.00", opening_balance="100.00")])
        self.assertEqual(closing["status"], "COMPLETED")
        self.assertEqual(self.committed().cursor, 2)
        print("PHASE12D2_SCENARIO " + json.dumps({
            "baseline": 10, "native": 12, "new_epoch_checkpoint": 2, "voucher_count": len(after),
            "native_and_fingerprint": True, "omission_rejected": True, "lost_ack_recovered": True,
            "incomplete_and_conflicting_batches_rejected": True, "rollback_preserved_prior_projection": True,
            "bill_and_voucher_staging_rollback": True,
            "frozen_version_sha256": old_hash, "approval_sha256": approval, "physical_stock": original_stock,
            "previous_financial_year_receipt": sep_inr["receipt"], "multiple_currencies": True,
            "previous_financial_year_posting_date": changed["voucher_date"],
            "cancelled_and_deleted": True, "exact_reference_matched": True, "tenant_isolation": True,
            "official_zero_verified": True, "unavailable_after_failed_balance_capture": True,
            "independent_ledger_opening_and_closing": ["100.00", "65.00"],
        }), flush=True)

    def test_uncommitted_restart_and_pause_keep_exact_admission(self):
        original = self.new_voucher("Original", "SALES", "25.00", [])
        self.publish(*self.envelope(self.open_request(), [original], [], "FULL", 3))
        prior = self.open_request()
        changed = {**original, "voucher_number": "Changed", "alter_id": 2, "change_marker": 4}
        args = self.envelope(prior, [changed], [], "NATIVE", 4, coverage=[changed])
        self.stage(*args)
        self.assertEqual(self.operate(self.owner, "recover_accounting_capture",
            completion={**self.clear, "ledger": "POSSIBLE_SEND"}).status_code, 409)
        self.assertFalse(self.operate(self.other, "recover_accounting_capture", completion=self.clear).data["recovered"])
        restored = self.operate(self.owner, "recover_accounting_capture", completion=self.clear)
        self.assertEqual(restored.data, {"recovered": True, "published": False})
        self.assertEqual(self.committed().cursor, 3)
        self.assertEqual(self.send(args[1] + "/finalize/").status_code, 409)
        args = self.envelope(self.open_request(), [changed], [], "NATIVE", 4, coverage=[changed])
        pause = self.admin_fleet("pause", purpose="RETIREMENT")
        self.assertEqual(pause.status_code, 200, pause.data)
        self.assertEqual(self.operate(self.other, "open").status_code, 409)
        self.stage(*args)
        url = args[1]
        responses = self.independent(lambda: self.send(url + "/finalize/"), lambda: self.send(url + "/finalize/"))
        self.assertEqual([item.status_code for item in responses], [200, 200])
        self.assertEqual(self.committed().cursor, 4)
        self.assertEqual(self.operate(self.owner, "recover_published", pause=pause.data["pause"],
                                     completion=self.clear).status_code, 200)
        self.assertEqual(TallyVoucherVersion.objects.filter(run__connection=self.first, external_id=original["voucher_guid"],
            run__status__in=("COMPLETED", "SUPERSEDED")).count(), 2)

    @skipUnless(os.environ.get("STOCKFLOW_13B2C_REHEARSAL"), "requires the installed synthetic whole-voucher captures")
    def test_installed_s03_voucher_replay(self):
        from decimal import Decimal
        from hashlib import sha256
        from pathlib import Path
        from uuid import NAMESPACE_URL, uuid5
        from xml.etree import ElementTree

        root = Path(os.environ["STOCKFLOW_13B2C_REHEARSAL"])
        proof = json.loads((root / "verified-rewind-private.json").read_text())

        def observed(key, marker, amount):
            content = (root / key).read_bytes()
            self.assertEqual(sha256(content).hexdigest(), proof["evidence_sha256"][key])
            voucher, = (row for row in ElementTree.fromstring(content).iter("VOUCHER") if row.findtext("GUID"))
            self.assertEqual(voucher.findtext("GUID"), proof["voucher"])
            self.assertEqual(int(voucher.findtext("MASTERID")), proof["master_id"])
            self.assertEqual(int(voucher.findtext("ALTERID")), marker)
            self.assertEqual((voucher.findtext("ISOPTIONAL"), voucher.findtext("ISCANCELLED")), ("No", "No"))
            legs = {row.findtext("LEDGERNAME"): Decimal(row.findtext("AMOUNT"))
                    for row in voucher.findall("ALLLEDGERENTRIES.LIST") if row.findtext("LEDGERNAME")}
            self.assertEqual(legs, {"SF13B2 Buyer B": -amount, "SF13B2 Sales": amount})
            allocations = [row for row in voucher.findall(".//BILLALLOCATIONS.LIST") if row.findtext("BILLTYPE")]
            self.assertEqual([(row.findtext("BILLTYPE"), Decimal(row.findtext("AMOUNT"))) for row in allocations],
                             [("On Account", -amount)])
            normalized = self.new_voucher("SF13B2-S03", "SALES", f"{amount:.2f}",
                [self.allocation(f"{amount:.2f}", classification="ON_ACCOUNT")], alter_id=marker,
                voucher_guid=str(uuid5(NAMESPACE_URL, proof["voucher"])), master_id=proof["master_id"],
                voucher_date=date.fromisoformat(voucher.findtext("DATE")).isoformat())
            return normalized

        original = observed("alter-evidence/baseline-voucher-response.xml", 17, 21)
        changed = observed("alter-evidence/updated-voucher-response.xml", 18, 22)
        restored_voucher = observed("rewind-evidence/baseline-voucher-response.xml", 17, 21)
        self.publish(*self.envelope(self.open_request(), [original], [], "FULL", 17))
        previous = self.committed()
        changes = self.envelope(self.open_request(), [{**changed, "change_marker": 18}], [], "NATIVE", 18)
        self.stage(*changes)
        self.assertEqual(self.committed().publication_id, previous.publication_id)
        self.assertEqual(self.operate(self.owner, "recover_accounting_capture", completion=self.clear).data,
                         {"recovered": True, "published": False})
        self.assertEqual(self.send(changes[1] + "/finalize/").status_code, 409)
        self.publish(*self.envelope(self.open_request(), [{**changed, "change_marker": 18}], [], "NATIVE", 18))
        self.assertEqual(self.committed().cursor, 18)
        old = self.open_request()
        rewind = self.envelope(old, [restored_voucher], [], "FULL", 17)
        self.assertEqual(self.send("/api/tally/sync/start/", rewind[0]).status_code, 409)
        new_epoch = str(uuid4())
        rebaseline = self.envelope(old, [restored_voucher], [], "FULL", 17, epoch=new_epoch)
        self.assertEqual(self.send("/api/tally/sync/start/", rebaseline[0]).status_code, 409)
        window = rebaseline[0][FINANCIAL][inc.WINDOW]
        approved = {key: window[key] for key in ("previous", "upper", "coverage_count", "coverage_digest", "page_digest")}
        approved["source"] = {**old["source"], "epoch": new_epoch}
        with override_settings(TALLY_SYNTHETIC_ACCOUNTING_REBASELINE_APPROVAL=approved):
            self.publish(*rebaseline)
        self.assertEqual((self.committed().source["epoch"], self.committed().cursor), (new_epoch, 17))
        versions = list(TallyVoucherVersion.objects.filter(external_id=changed["voucher_guid"],
            run__status__in=("COMPLETED", "SUPERSEDED")).order_by("run__source_snapshot_at"))
        self.assertEqual([(row.evidence["alter_id"], Decimal(row.evidence["amount"])) for row in versions],
                         [(17, 21), (18, 22), (17, 21)])
        self.assertEqual(len({(row.customer_id, row.party_ledger_id, row.voucher_id) for row in versions}), 1)

    def test_reversal_replacement_and_newer_held_version_in_another_period(self):
        bill = self.bill("Original bill", "80.00")
        applied = self.allocation("-20.00", bill)
        original = self.new_voucher("Original receipt", "RECEIPT", "-20.00", [applied])
        self.publish(*self.envelope(self.open_request(), [original], [bill], "FULL", 6))
        reverse = self.new_voucher("Reverse receipt", "PAYMENT", "20.00", [self.allocation("20.00", bill, "REVERSAL",
            reverses_voucher_guid=original["voucher_guid"], reverses_allocation_guid=applied["source_id"])], change_marker=7)
        self.publish(*self.envelope(self.open_request(), [reverse], [{**bill, "amount": "100.00"}], "NATIVE", 7,
                                    coverage=[original, reverse]))
        totals = self.summary(report="financial", **{"from": "2026-10-01", "to": "2026-10-31"}).data["currencies"][0]
        self.assertEqual((totals["receipt"], totals["payment"], totals["reversal"]), ("20.00", "20.00", "20.00"))

        # Hold the later payment with absent details outside October. Its old version must stay suppressed.
        held = deepcopy(reverse)
        held.update(change_marker=8, alter_id=2, voucher_date="2026-11-01")
        held["postings"][0].update(allocation_coverage="UNSUPPORTED", allocations=[])
        self.publish(*self.envelope(self.open_request(), [held], [], "NATIVE", 8, coverage=[original, held]))
        totals = self.summary(report="financial", **{"from": "2026-10-01", "to": "2026-10-31"}).data["currencies"][0]
        self.assertEqual(totals["receipt"], "20.00")
        self.assertNotIn("payment", totals)
        self.assertNotIn("reversal", totals)
        self.assertEqual(self.current()[reverse["voucher_guid"]].disposition, "HELD")

    def test_populated_checkpoint_migration_refuses_evidence_discarding_reverse(self):
        from django.db import connection
        from django.db.migrations.exceptions import IrreversibleError
        from django.db.migrations.executor import MigrationExecutor

        previous = [("tally", "0052_master_checkpoints")]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        executor.migrate(previous)
        try:
            self.assertTrue(TallyVoucher.objects.filter(pk=self.voucher.pk).exists())
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertFalse(TallyFinancialCheckpoint.objects.exists())
        self.publish(*self.envelope(self.open_request(), [], [], "FULL", 7))
        try:
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(connection).migrate(previous)
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertEqual(self.committed().cursor, 7)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE12D2_WINDOWS_ROUNDTRIP"), "opt-in Windows loopback bridge")
    def test_actual_windows_connector_http_loopback(self):
        from hashlib import sha256
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from xml.etree.ElementTree import Element, SubElement, tostring
        from subprocess import run as run_process
        from uuid import UUID

        from django.test.testcases import LiveServerThread, _StaticFilesHandler

        def xml(vouchers, bills):
            stamp = timezone.now().strftime("%Y-%m-%dT%H:%M:%S.%f") + "0+00:00"
            root = Element("STOCKFLOW_FINANCIAL_FIXTURE", {
                "company_guid": self.company, "as_of": stamp, "type": "VOUCHER_HISTORY", "completeness": "COMPLETE",
                "period_start": "2026-10-01", "period_end": "2026-10-31", "accounting_date": "2026-10-31",
                "voucher_categories": ",".join(sorted(inc.CATEGORIES)),
            })
            def attributes(row, excluded=()):
                return {key: str(value) for key, value in row.items() if key not in excluded and value is not None}

            content = SubElement(root, "VOUCHERS")
            for row in vouchers:
                item = SubElement(content, "VOUCHER", attributes(row, ("postings",)))
                for post in row["postings"]:
                    entry = SubElement(item, "POSTING", attributes(post, ("allocations",)))
                    children = SubElement(entry, "ALLOCATIONS")
                    for allocation in post["allocations"]:
                        SubElement(children, "ALLOCATION", attributes(allocation))
            content = SubElement(root, "BILLS")
            for row in bills:
                SubElement(content, "BILL", attributes(row))
            return tostring(root, encoding="unicode")

        test_project = Path(__file__).resolve().parents[3] / "tally-agent/tests/StockFlowTallyAgent.Tests/StockFlowTallyAgent.Tests.csproj"
        def start_server():
            listener = LiveServerThread("127.0.0.1", _StaticFilesHandler)
            listener.daemon = True
            listener.start()
            self.assertTrue(listener.is_ready.wait(10))
            if listener.error:
                raise listener.error
            return listener

        server = start_server()
        try:
            bill = self.bill("Windows linked bill", "100.00")
            original = self.new_voucher("Windows sale", "SALES", "100.00",
                [self.allocation("100.00", bill, "NEW_BILL")], change_marker=0)
            delta = self.new_voucher("Windows receipt", "RECEIPT", "-40.00",
                [self.allocation("-40.00", bill)], change_marker=2)
            extra_bills = [self.bill(f"Windows batch bill {index}", "100.00")
                           for index in range(int(os.environ.get("STOCKFLOW_PHASE12D3_WINDOWS_VOUCHERS", "1")) - 1)]
            baseline = sorted([original, *[self.new_voucher(f"Windows sale {index}", "SALES", "100.00",
                [self.allocation("100.00", row, "NEW_BILL")], change_marker=0) for index, row in enumerate(extra_bills)]],
                key=lambda row: row["voucher_guid"])
            full_count = len(baseline)
            evidence = []
            variants = [("FULL", 0, 1, baseline, [bill, *extra_bills], full_count, True),
                        ("NATIVE", 1, 2, [delta], [{**bill, "amount": "60.00"}], full_count + 1, False),
                        ("FINGERPRINT", 2, 3, sorted([*baseline, {**delta, "change_marker": 0}],
                            key=lambda row: row["voucher_guid"]), [], full_count + 1, False)]
            hybrid = None
            if folder := os.environ.get("STOCKFLOW_13B2D_HYBRID_FIXTURE"):
                root = Path(folder)
                proof = json.loads((root / "verified-rewind-private.json").read_text())
                inputs = {"BeforeBook": "baseline-april", "AfterBook": "updated-april", "Whole": "updated-voucher"}
                hybrid = {key: str(root / "alter-evidence" / f"{name}-response.xml") for key, name in inputs.items()}
                for path in hybrid.values():
                    saved = Path(path)
                    self.assertEqual(sha256(saved.read_bytes()).hexdigest(), proof["evidence_sha256"][saved.relative_to(root).as_posix()])
                compound = self.company + proof["voucher"][36:]
                identity = str(UUID(bytes_le=sha256(compound.encode()).digest()[:16]))
                original = self.new_voucher("SF13B2-S03", "SALES", "21.00", [self.allocation("21.00", classification="ON_ACCOUNT")],
                    voucher_guid=identity, master_id=proof["master_id"], alter_id=17, voucher_date="2026-04-01", change_marker=0)
                delta = deepcopy(original)
                delta.update(alter_id=18, change_marker=18, amount="22.00")
                delta["postings"][0]["amount"] = delta["postings"][0]["allocations"][0]["amount"] = "22.00"
                delta["postings"][1]["amount"] = "-22.00"
                variants = [("FULL", 0, 17, [original], [], 1, True), ("NATIVE", 17, 18, [delta], [], 1, False),
                            ("FINGERPRINT", 18, 19, [{**delta, "change_marker": 0}], [], 1, False)]
            with TemporaryDirectory(prefix="stockflow-d2-windows-") as directory:
                path = Path(directory)
                for strategy, lower, upper, vouchers, bills, count, lose in variants:
                    self.assertEqual(self.queue().status_code, 201)
                    (path / "source.xml").write_text(xml(vouchers, bills), encoding="utf-8")
                    fixture = {
                        "Url": f"http://127.0.0.1:{server.port}", "Company": self.company,
                        "Epoch": self.epoch, "Token": self.token, "Agent": str(self.first.agent.identifier),
                        "Installation": self.owner["installation"], "InstallationKey": self.owner["secret"],
                        "Database": str(path / "connector.sqlite3"), "Xml": str(path / "source.xml"),
                        "Report": str(path / "evidence.json"), "Strategy": strategy, "Lower": lower, "Upper": upper,
                        "CoverageCount": count, "LoseFinalize": lose,
                        "Hybrid": hybrid if strategy == "NATIVE" else None,
                    }
                    (path / "fixture.json").write_text(json.dumps(fixture), encoding="utf-8")
                    result = run_process(["dotnet", "test", str(test_project), "--no-build",
                        "--filter", "FullyQualifiedName~ActualIncrementalAccountingLoopback",
                        "--logger", "console;verbosity=normal"],
                        env={**os.environ, "STOCKFLOW_PHASE12D2_WINDOWS_FIXTURE": str(path / "fixture.json")},
                        capture_output=True, text=True, timeout=100)
                    self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                    observed = json.loads((path / "evidence.json").read_text(encoding="utf-8"))
                    self.assertEqual(observed["previous_cursor"], lower if lower else None)
                    self.assertEqual(self.committed().cursor, upper)
                    expected_versions = 2 if hybrid and strategy != "FULL" else count
                    self.assertEqual(TallyVoucherVersion.objects.filter(run__connection=self.first).count(), expected_versions)
                    observed.update(provider_rows=len(vouchers), provider_bill_rows=len(bills), checkpoint_records=count,
                                    provider_xml_bytes=(path / "source.xml").stat().st_size)
                    evidence.append(observed)
                    if lose:
                        server.terminate()
                        server.join(15)
                        self.assertFalse(server.is_alive())
                        server = start_server()
            self.assertTrue(any(row["Path"].endswith("/vouchers/") and row["Status"] == 200 for row in evidence[1]["traffic"]))
            self.assertEqual(evidence[0]["completed_acknowledgments_dropped"], 3)
            self.assertEqual(evidence[1]["hybrid"], hybrid is not None)
            self.assertEqual(self.current()[delta["voucher_guid"]].evidence["postings"][0]["amount"], "22.00" if hybrid else "-40.00")
            print("PHASE12D2_WINDOWS " + json.dumps(evidence), flush=True)
        finally:
            if server.is_ready.is_set() and not server.error:
                server.terminate()
            server.join(15)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE12D2_BENCHMARK"), "optional measured accounting workload")
    def test_matched_financial_workloads(self):
        from collections import Counter
        from decimal import Decimal

        from django.db import connection
        from .test_scheduler_performance import profile

        count = int(os.environ["STOCKFLOW_PHASE12D2_BENCHMARK"])
        parties = [self.ledger, *TallyLedger.objects.filter(connection=self.first,
                                                          external_id__in=self.benchmark_party_ids).order_by("pk")]
        bills = [self.bill(f"Bill {i}", "100.00", ledger=parties[i % len(parties)]) for i in range(count)]
        source = [self.new_voucher(f"Invoice {i}", "SALES", "100.00", [self.allocation("100.00", bill, "NEW_BILL")],
                                   ledger=parties[i % len(parties)])
                  for i, bill in enumerate(bills)]
        if count > 1000:
            for index, row in enumerate(source):
                if count >= 100_000 or index % 4 == 0:
                    party, counter = row["postings"]
                    if count >= 100_000 and index % 2 == 0:
                        amounts = ("-60.00", "-25.00", "-15.00")
                    else:
                        party["allocations"] = [self.allocation("70.00", bills[index], "NEW_BILL"),
                                                self.allocation("30.00", classification="ON_ACCOUNT")]
                        amounts = ("-80.00", "-20.00")
                    counter["amount"], *rest = amounts
                    row["postings"].extend({**counter, "posting_guid": str(uuid4()), "amount": amount}
                                           for amount in rest)
                if index % len(parties) < max(1, len(parties) // 5):
                    row["currency"] = bills[index]["currency"] = "USD"
                    for posting in row["postings"]:
                        posting["currency"] = "USD"
                if index % 7 == 0:
                    row["voucher_date"] = "2025-09-30"
        measured = []

        def measure(rows, independent, strategy, cursor):
            cp = self.open_request()
            downloads = 0
            if strategy == "FINGERPRINT":
                after = None
                while True:
                    page = self.checkpoints(publication=cp["publication"], after=after)
                    self.assertEqual(page.status_code, 200, page.data)
                    downloads += len(page.content)
                    after = page.data["next"]
                    if after is None:
                        break
            body, url, pages = self.envelope(cp, rows, independent, strategy, cursor, coverage=source)
            _, stage = profile(lambda: self.stage(body, url, pages))
            response, publish = profile(lambda: self.send(url + "/finalize/"))
            self.assertEqual(response.status_code, 200, response.data)
            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
            state = self.committed()
            with connection.cursor() as sql:
                sql.execute("SELECT pg_column_size(c) FROM tally_tallyfinancialcheckpoint c WHERE id = %s", [state.pk])
                checkpoint_bytes, = sql.fetchone()
                sql.execute("SELECT COUNT(*), COALESCE(SUM(pg_column_size(v.evidence)), 0) "
                            "FROM tally_tallyvoucherversion v JOIN tally_tallysyncrun r ON r.id = v.run_id "
                            "WHERE r.connection_id = %s AND r.status IN ('COMPLETED', 'SUPERSEDED')", [self.first.pk])
                retained_count, evidence_bytes = sql.fetchone()
            _, selector = profile(lambda: list(inc.current_versions(state).values_list("external_id", "evidence__alter_id")))
            measured.append({
                "strategy": strategy, "size": count, "extracted": len(rows) if strategy == "NATIVE" else count,
                "uploaded_vouchers": len(rows), "uploaded_bills": len(independent), "upload_pages": len(pages),
                "compact_json_bytes": sum(len(json.dumps(p, separators=(",", ":")).encode()) for p in (body, *pages)),
                "staging": stage, "publication": publish, "retained_versions": TallyVoucherVersion.objects.filter(
                    run__connection=self.first, run__snapshot__reconciliation__financial_capture__incremental__isnull=False).count(),
                "count": state.record_count,
                "checkpoint_response_bytes": self.checkpoint_response_bytes, "fingerprint_download_bytes": downloads,
                "checkpoint_row_bytes": checkpoint_bytes, "retained_row_count": retained_count,
                "retained_evidence_bytes": evidence_bytes, "current_version_selector_ms": selector["ms"],
                "current_version_selector_sql": selector["queries"],
            })
            self.assertEqual(state.record_count, count)
            if count > 1000:
                with connection.cursor() as sql:
                    sql.execute("SELECT pg_database_size(current_database()), "
                                "pg_indexes_size('tally_tallyvoucherversion'), "
                                "pg_total_relation_size('tally_tallyvoucherversion')")
                    database_bytes, indexes_bytes, version_relation_bytes = sql.fetchone()
                measured[-1]["storage"] = {"database_bytes": database_bytes, "version_indexes_bytes": indexes_bytes,
                                           "version_relation_bytes": version_relation_bytes}
                print("PHASE12D3_SCALE_PROGRESS " + json.dumps(measured[-1]), flush=True)

        measure(source, bills, "FULL", 4)
        measure([], [], "NATIVE", 5)
        for cursor, rate in enumerate((1, 5, 10), start=6):
            changed = source[:max(1, count * rate // 100)]
            for item in changed:
                item["alter_id"] += 1
                item["voucher_number"] += f"-{rate}"
                item["change_marker"] = cursor
            measure(changed, [], "NATIVE", cursor)
        measure([], [], "FINGERPRINT", 9)
        affected = source[:max(1, count // 100)]
        for item in affected:
            item["voucher_number"] += "-fingerprint"
            item["alter_id"] += 1
            item["change_marker"] = 0
        measure(affected, [], "FINGERPRINT", 10)
        if count > 1000:
            for row in source:
                row["change_marker"] = 0
            measure(source, bills, "FULL", 11)
        self.assertEqual({key: inc.passport(item) for key, item in self.current().items()},
                         {row["voucher_guid"]: [inc.fingerprint(row), row["alter_id"]] for row in source})
        if count > 1000:
            expected = Counter(row["currency"] for row in bills)
            from .test_financial_capture import FinancialCaptureTests

            amounts = Counter((row["ledger_guid"], row["currency"]) for row in bills)
            ledgers = {row.external_id: row for row in parties}
            official = self.independently_verify_balance("OUTSTANDING", [
                FinancialCaptureTests.row(self, f"{quantity * 100}.00", currency=currency, ledger=ledgers[native])
                for (native, currency), quantity in sorted(amounts.items())
            ])
            self.assertEqual(official["status"], "COMPLETED")
            reports = {}
            for day in ("2025-09-30", "2026-10-01"):
                end = day if day.startswith("2025") else "2026-10-31"
                response, timing = profile(lambda: self.summary(report="financial", **{"from": day, "to": end}))
                self.assertEqual(response.status_code, 200, response.data)
                daily = Counter(row["currency"] for row in source if day <= row["voucher_date"] <= end)
                observed = {row["currency"]: Decimal(row["sales"]) for row in response.data["currencies"] if "sales" in row}
                self.assertEqual(observed, {currency: Decimal(total * 100) for currency, total in daily.items()})
                self.assertEqual({row["currency"]: Decimal(row["receivable"]) for row in response.data["currencies"]},
                                 {currency: Decimal(total * 100) for currency, total in expected.items()})
                reports[day] = {"timing": timing, "independent_currencies": response.data["currencies"]}
            print("PHASE12D3_SCALE_FINANCIAL_REFERENCE " + json.dumps(reports), flush=True)
        print("PHASE12D2_BENCHMARK " + json.dumps(measured), flush=True)
        print("PHASE12D3_FINANCIAL_COUNTS " + json.dumps({"vouchers": len(source), "party_ledgers": len(parties),
            "postings": sum(len(row["postings"]) for row in source),
            "allocations": sum(len(entry["allocations"]) for row in source for entry in row["postings"])}), flush=True)
        if count == 100:
            self.measure_commercial_overlap(source)

    def measure_commercial_overlap(self, source):
        from apps.orders.models import Order, OrderItem
        from .test_scheduler_performance import measure_overlap, profile

        order = Order.objects.create(customer=self.customer, agent=self.agent, dataset=self.a, status="PENDING")
        line = OrderItem.objects.create(order=order, item=self.variant.item, variant=self.variant, item_name="Synthetic",
            item_price="25.00", size_group="M,L,XL", item_type="gents", quantity=1, packed_quantity=0, stock_reserved=True)

        def place_order():
            return self.admin_api().post("/api/orders/", {"customer": self.customer.pk, "agent": self.agent.pk},
                                         format="json", **headers(self.brand))

        def pack_order():
            return self.admin_api().patch(f"/api/orders/order-items/{line.pk}/", {"packed_quantity": 3},
                                          format="json", **headers(self.brand))

        output = {}
        actions = (("financial_reader", lambda: self.summary(report="financial"), 200),
                   ("order", place_order, 201), ("packing", pack_order, 200))
        for marker, (name, action, status) in enumerate(actions, start=11):
            idle_response, idle = profile(action)
            self.assertEqual(idle_response.status_code, status, idle_response.data)
            cp = self.open_request()
            row = source[0]
            row.update(alter_id=row["alter_id"] + 1, change_marker=marker, voucher_number=f"Overlap {marker}")
            body, url, pages = self.envelope(cp, [row], [], "NATIVE", marker, coverage=source)
            self.stage(body, url, pages)
            measured = measure_overlap(self.brand.pk, lambda: self.send(url + "/finalize/"), action)
            self.assertEqual(measured["status"], status)
            self.assertEqual(self.close(self.owner, self.headers["window"]).status_code, 200)
            output[name] = {"idle_ms": idle["ms"], "overlap_ms": measured["contender"]["ms"],
                            "brand_acquire_ms": measured["contender"]["brand_lock_acquire_ms"]}
        self.stock.refresh_from_db()
        self.assertEqual(self.stock.stock, 37)
        print("PHASE12D2_OVERLAP " + json.dumps(output), flush=True)
