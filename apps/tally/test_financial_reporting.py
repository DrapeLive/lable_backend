import json
import os
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from datetime import date, timedelta
from threading import Event
from time import perf_counter
from unittest import mock, skipUnless
from uuid import uuid4

from django.db import close_old_connections, connection
from django.test import SimpleTestCase, override_settings
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from apps.agents.models import Agent
from apps.business.datasets import advance_workspace_revision, commercial_operation, operating_context
from apps.business.models import Brand, CommercialDataset
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.orders.models import Order
from apps.sync.events import record_change
from apps.sync.visibility import visible_changes

from . import test_activation as fixtures, test_financial_capture as finance, test_voucher_history as vouchers
from .financial_reporting import aging_bucket
from .models import (TallyAgentGroupAssignment, TallyInvoiceSyncJob, TallyLedger, TallyLedgerGroup, TallyLedgerSyncJob,
                     TallyMasterCheckpoint, TallySyncRun, TallyVoucher)
from .services import canonical_hash, finalize_sync


class AgingReportingTests(SimpleTestCase):
    def test_aging_boundaries_use_the_bill_accounting_date(self):
        as_of = date(2026, 10, 31)
        for days, expected in [(-1, "CURRENT"), (0, "CURRENT"), (1, "OVERDUE_1_30"),
                               (30, "OVERDUE_1_30"), (31, "OVERDUE_31_60"), (60, "OVERDUE_31_60"),
                               (61, "OVERDUE_61_90"), (90, "OVERDUE_61_90"), (91, "OVERDUE_OVER_90")]:
            with self.subTest(days=days):
                self.assertEqual(aging_bucket({"as_of": as_of.isoformat(), "aging_status": "OVERDUE",
                    "due_date": (as_of - timedelta(days=days)).isoformat()}), expected)
        self.assertEqual(aging_bucket({"aging_status": "UNVERIFIED"}), "UNAVAILABLE")


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires disposable PostgreSQL financial reports")
@override_settings(TALLY_FINANCIAL_STALE_MINUTES=15)
class FinancialReportingTests(fixtures.ActivationFixture):
    capture = vouchers.VoucherHistoryTests.capture
    start_history = vouchers.VoucherHistoryTests.start_history
    start_payload = vouchers.VoucherHistoryTests.start_payload
    batch = vouchers.VoucherHistoryTests.batch
    complete = vouchers.VoucherHistoryTests.complete
    bill = vouchers.VoucherHistoryTests.bill
    allocation = vouchers.VoucherHistoryTests.allocation
    make_voucher = vouchers.VoucherHistoryTests.make_voucher
    original = vouchers.VoucherHistoryTests.original
    connector_post = finance.FinancialCaptureTests.connector_post
    endpoint = finance.FinancialCaptureTests.endpoint
    linked_customer = finance.FinancialCaptureTests.linked_customer
    make_capture = finance.FinancialCaptureTests.make_capture
    row = finance.FinancialCaptureTests.row

    def setUp(self):
        super().setUp()
        self.as_of = timezone.now() - timedelta(minutes=30)
        self.accounting_date = date(2026, 10, 31)
        self.company = self.first.external_id
        self.master = 100
        self.counter = TallyLedger.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
                                                  name="Private counterparty")

    def capture_balances(self, rows, kind="OUTSTANDING", publish=True):
        run = self.start_payload(self.make_capture(count=len(rows), capture_type=kind))
        staged = finance.FinancialCaptureTests.batch(self, run, rows)
        self.assertEqual(staged.status_code, 200, staged.data)
        if publish:
            output = self.endpoint(run, "finalize")
            self.assertEqual(output.status_code, 200, output.data)
        return run

    def get(self, path=None, *, actor=None, params=None, scope=None):
        url = f"/api/tally/{path or f'customers/{self.customer.pk}/outstanding/'}"
        return self.admin_api(actor).get(url, {"report": "financial", **(params or {})},
                                         **(headers(self.brand) if scope is None else scope))

    def read(self, *args, **kwargs):
        response = self.get(*args, **kwargs)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response["Cache-Control"], "private, no-store")
        return response.data

    def fingerprint(self):
        self.stock.refresh_from_db()
        self.invoice.refresh_from_db()
        return {"physical_stock": self.stock.stock, "price": str(self.stock.item_variant.item.price),
                "invoice_hash": canonical_hash(self.invoice.approved_tally_snapshot),
                "original_order": self.invoice.original_order_id, "shipment": self.invoice.dispatch_order_id,
                "invoice_jobs": TallyInvoiceSyncJob.objects.count(), "ledger_jobs": TallyLedgerSyncJob.objects.count()}

    def test_multiple_verified_jobs_do_not_multiply_a_legacy_ledger(self):
        from .financial_reporting import ledger_associations

        customer, ledger = self.linked_customer("Verified legacy ledger")
        customer.source = "LEGACY"
        customer.save(update_fields=["source"])
        self.assertNotIn(customer.pk, ledger_associations(self.brand, [customer.pk]))
        revision = operating_context(self.brand.pk).provenance
        for key, native in (("first", ledger.external_id), ("duplicate", ledger.external_id),
                            ("different-identity", str(uuid4()))):
            TallyLedgerSyncJob.objects.create(
                company=self.brand, connection=self.first, customer=customer, ledger=ledger,
                customer_name=customer.name, idempotency_key=key, status="SYNCED_VERIFIED",
                tally_ledger_identifier=native, verified_at=timezone.now(), workspace_revision=revision,
            )
        self.capture_balances([self.row("25.00", ledger=ledger)])
        self.assertEqual(ledger_associations(self.brand, [customer.pk]), {
            customer.pk: (self.first.pk, ledger.external_id, ledger.pk),
        })
        report = self.read(f"customers/{customer.pk}/outstanding/")
        self.assertEqual(report["currencies"][0]["receivable"], "25.00")

    @skipUnless(connection.vendor == "postgresql", "requires independent PostgreSQL connections")
    def test_orders_commit_during_financial_publication_and_rollback(self):
        from .contention_rehearsal import commit_while_held
        from .models import TallyOutstandingSnapshot, TallyVoucherVersion

        def create(actor, **extra):
            return self.admin_api(actor).post("/api/orders/", {"customer": self.customer.pk, **extra},
                                              format="json", **headers(self.brand))

        voucher = self.make_voucher("INDEPENDENT", "RECEIPT", "-21.00",
                                   [self.allocation("-21.00", classification="ON_ACCOUNT")])
        run = self.start_history([voucher], [])
        self.assertEqual(self.batch(run, [voucher], []).status_code, 200)
        baseline = self.fingerprint()
        publication, created = commit_while_held("voucher publication and agent order",
            lambda: self.endpoint(run, "finalize"), lambda: create(self.agent.user))
        self.assertEqual((publication.status_code, created.status_code), (200, 201))
        self.assertEqual(TallyVoucherVersion.objects.filter(voucher__external_id=voucher["voucher_guid"]).count(), 1)
        agent_order = created.data["id"]
        run = self.capture_balances([self.row("53.00")], publish=False)
        publication, created = commit_while_held("balance publication and administrator order",
            lambda: self.endpoint(run, "finalize"), lambda: create(self.admin, agent=self.agent.pk))
        self.assertEqual((publication.status_code, created.status_code), (200, 201))
        self.assertNotEqual(agent_order, created.data["id"])
        published = self.read()["currencies"]
        run = self.capture_balances([self.row("65.00")], publish=False)
        publication, created = commit_while_held("rolled-back balance publication and agent order",
            lambda: self.endpoint(run, "finalize"), lambda: create(self.agent.user), rollback=True)
        self.assertEqual((publication.status_code, created.status_code), (200, 201))
        self.assertTrue(Order.objects.filter(pk=created.data["id"]).exists())
        self.assertFalse(TallyOutstandingSnapshot.objects.filter(sync_run__sync_id=run[0], status="COMPLETE").exists())
        self.assertEqual(self.read()["currencies"], published)
        self.assertEqual(self.fingerprint(), baseline)

    @skipUnless(connection.vendor == "postgresql", "requires independent PostgreSQL connections")
    def test_order_edit_and_inventory_commit_during_report(self):
        from apps.items.models import Item
        from .contention_rehearsal import commit_while_held
        from .financial_reporting import FinancialReports

        original = FinancialReports._report

        def held_report(signal):
            def report(view, *args, **kwargs):
                result = original(view, *args, **kwargs)
                signal()
                return result
            with mock.patch.object(FinancialReports, "_report", report):
                return self.get()

        self.order.status = "PENDING"
        self.order.agent = self.agent
        self.order.save(update_fields=["status", "agent"])
        item = Item.objects.create(name="Independent catalog item", price=25, brand=self.brand, type="gents")
        def edit():
            client = self.admin_api(self.agent.user)
            path = f"/api/orders/{self.order.pk}/"
            started = client.post(path + "start-edit/", {}, format="json", **headers(self.brand))
            self.assertEqual(started.status_code, 200, started.data)
            return client.post(path + "save-edit/", {"notes": "Edited during a financial report"},
                               format="json", **headers(self.brand))
        report, edited = commit_while_held("financial report and order edit", held_report, edit, report=True)
        self.assertEqual((report.status_code, edited.status_code), (200, 200), edited.data)
        self.order.refresh_from_db()
        self.assertEqual((self.order.status, self.order.notes), ("PENDING", "Edited during a financial report"))
        change = lambda: self.admin_api().patch(f"/api/items/{item.pk}/", {"price": "27.00"},
                                                 format="json", **headers(self.brand))
        report, amended = commit_while_held("financial report and inventory administration", held_report, change, report=True)
        self.assertEqual((report.status_code, amended.status_code), (200, 200), amended.data)
        item.refresh_from_db()
        self.assertEqual(str(item.price), "27.00")

    @skipUnless(connection.vendor == "postgresql", "requires independent PostgreSQL connections")
    def test_order_rechecks_conflicting_assignment_and_workspace_changes(self):
        from .contention_rehearsal import commit_while_held

        other = Agent.objects.create(user=fixtures.user(self.brand, "different-owner", role="AGENT"))
        scope = headers(self.brand)
        order_count = Order.objects.count()

        def request(actor):
            return self.admin_api(actor).post("/api/orders/", {"customer": self.customer.pk},
                                              format="json", **scope)

        def reassign():
            with commercial_operation(self.brand.pk):
                TallyAgentGroupAssignment.objects.filter(pk=self.assignment.pk).update(agent=other)
                Customer.objects.filter(pk=self.customer.pk).update(agent=other)

        _, denied = commit_while_held("affected agent order and customer reassignment", reassign,
                                      lambda: request(self.agent.user), conflict=True)
        self.assertEqual(denied.status_code, 400, denied.data)
        _, stale = commit_while_held("stale order and workspace advancement",
            lambda: advance_workspace_revision(tenant=self.brand, expected_revision=1),
            lambda: request(other.user), conflict=True)
        self.assertEqual(stale.status_code, 409, stale.data)
        self.assertEqual(Order.objects.count(), order_count)

    def test_queued_writer_precedes_later_report_from_another_process(self):
        import subprocess
        import sys
        from time import sleep
        from django.db import connections, transaction

        def revoke():
            try:
                with commercial_operation(self.brand.pk):
                    type(self.admin).objects.filter(pk=self.agent.user_id).update(is_active=False)
            finally:
                connections.close_all()

        def wait_for_blocker(cursor, predicate, blocker):
            deadline = perf_counter() + 25
            while perf_counter() < deadline:
                cursor.execute("SELECT pg_stat_clear_snapshot()")
                cursor.execute("""
                    SELECT pid FROM pg_stat_activity WHERE datname=current_database() AND query LIKE %s
                    AND %s=ANY(pg_blocking_pids(pid))
                """, [predicate, blocker])
                row = cursor.fetchone()
                if row:
                    return row[0]
                sleep(.05)
            self.fail("The expected independent database session did not queue.")

        with ThreadPoolExecutor(max_workers=2) as pool:
            with transaction.atomic(), connection.cursor() as cursor:
                cursor.execute("SELECT id FROM business_brand WHERE id=%s FOR SHARE", [self.brand.pk])
                writer = pool.submit(revoke)
                blocked = wait_for_blocker(cursor, '%business_brand%FOR UPDATE%', connection.connection.info.backend_pid)
                later = pool.submit(subprocess.run, [sys.executable, "-m", "apps.tally.contention_rehearsal",
                    connection.settings_dict["NAME"], str(self.agent.user_id)], timeout=40, capture_output=True, text=True)
                wait_for_blocker(cursor, 'SELECT id FROM business_brand WHERE id=% FOR UPDATE', blocked)
            writer.result(timeout=15)
            response = later.result(timeout=40)
        self.assertEqual(response.returncode, 0, response.stderr)
        result = json.loads(response.stdout.strip().splitlines()[-1])
        self.assertEqual(result, {"status": 403, "financial_data": False})

    def test_source_values_coverage_history_and_exposure(self):
        before = self.fingerprint()
        _, usd = self.linked_customer("USD customer")
        self.linked_customer("Unavailable customer")
        self.capture_balances([self.row("31000.00"), self.row("-11.00", "CREDIT", "USD", ledger=usd)])
        self.capture_balances([self.row("33000.00", opening_balance="725.20")], "LEDGER_BALANCE")
        invoices, receipt, bills = self.original()
        self.complete([*invoices, receipt], bills)
        admin = self.read()
        group = self.read("outstanding/agent/", actor=self.agent.user)
        self.assertEqual(group["coverage"]["outstanding_scope"], "COVERED_SUBTOTAL")
        self.assertEqual(group["coverage"]["outstanding_unavailable"], 1)
        self.assertEqual([row["currency"] for row in group["currencies"]], ["INR", "USD"])
        self.assertEqual(group["currencies"][1]["credit"], "11.00")
        self.assertEqual(group["currencies"][0]["receivable"], "31000.00")
        self.assertEqual(admin["ledger_balance"][0]["closing_amount"], "33000.00")
        self.assertEqual(admin["ledger_balance"][0]["opening"]["amount"], "725.20")
        totals = admin["currencies"][0]
        self.assertEqual({key: totals[key] for key in ("pending_bills", "aging_covered", "aging_unavailable", "receipt")},
            {"pending_bills": "30000.00", "aging_covered": "10000.00", "aging_unavailable": "20000.00", "receipt": "45000.00"})
        self.assertEqual(admin["pending_exposure"][0]["state"], "EXECUTION_HELD")
        self.assertEqual(self.read(actor=self.agent.user)["pending_exposure"], [])
        detail = self.read(params={"part": "vouchers", "id": receipt["voucher_guid"]})["results"][0]
        self.assertCountEqual([row["amount"] for row in detail["allocations"]], ["-25000.00", "-20000.00"])
        self.assertNotIn("Private counterparty", json.dumps(detail, default=str))
        bill = self.read(params={"part": "bills", "id": bills[0]["bill_guid"]})["results"][0]
        self.assertEqual((bill["status"], bill["pending_amount"], bill["as_of"]), ("SETTLED", "0.00", "2026-10-31"))
        self.assertIn(receipt["voucher_guid"], {row["voucher_guid"] for row in bill["allocations"]})
        self.assertNotIn("original_amount", bill)
        self.assertNotEqual(bill["source"]["accounting_as_of"], str(bill["source"]["source_as_of"]))

        second = self.make_voucher("REC-POSTING", "RECEIPT", "-5000.00", [self.allocation("-5000.00", bills[1])])
        second["amount"] = "-5100.00"
        original = second["postings"][0]["allocations"][0]["source_id"]
        reversal = self.make_voucher("PAY-REV", "PAYMENT", "5000.00", [self.allocation("5000.00", bills[1],
            "REVERSAL", reverses_voucher_guid=second["voucher_guid"], reverses_allocation_guid=original)])
        cancelled = {**receipt, "alter_id": 2, "state": "CANCELLED"}
        deleted = self.make_voucher("REC-DELETED", "RECEIPT", "-600.00", [self.allocation("-600.00", classification="ADVANCE")],
                                   state="DELETED")
        self.complete([cancelled, second, deleted, reversal], bills, period_start="2026-10-14", period_end="2026-10-17")
        history = self.read(params={"part": "vouchers", "from": "2026-10-01", "to": "2026-10-31"})
        self.assertEqual(len([row for row in history["results"] if row["voucher_guid"] == receipt["voucher_guid"]]), 1)
        active = self.read(params={"from": "2026-10-01", "to": "2026-10-31"})
        self.assertEqual(active["currencies"][0]["receipt"], "5000.00")
        self.assertEqual(active["currencies"][0]["payment"], "5000.00")
        self.assertEqual(active["currencies"][0]["reversal"], "5000.00")
        record = next(row for row in history["results"] if row["voucher_guid"] == second["voucher_guid"])
        self.assertEqual((record["source_voucher_amount"], record["customer_posting_amount"]), ("-5100.00", "-5000.00"))
        for state in ("CANCELLED", "DELETED"):
            self.assertIn(state, {row["state"] for row in history["results"]})
        corrected = self.make_voucher("ADV-CORRECT", "RECEIPT", "-20.00", [self.allocation("-20.00", classification="ON_ACCOUNT")])
        self.complete([corrected], [], period_start="2026-10-15", period_end="2026-10-15")
        replacement = deepcopy(corrected)
        replacement.update(amount="-30.00", alter_id=2)
        replacement["postings"][0]["amount"] = "-30.00"
        replacement["postings"][0]["allocations"][0]["amount"] = "-30.00"
        replacement["postings"][1]["amount"] = "30.00"
        self.complete([replacement], [], period_start="2026-10-15", period_end="2026-10-15")
        unsupported = self.make_voucher("HELD", "RECEIPT", "-1.00", [self.allocation("-1.00", classification="UNSUPPORTED")])
        self.complete([unsupported], [])
        failed = self.start_history([], [])
        self.assertEqual(self.endpoint(failed, "fail").status_code, 200)
        after = self.read(params={"from": "2026-10-01", "to": "2026-11-01"})
        self.assertEqual(after["currencies"][0]["receipt"], "5030.00")
        self.assertEqual(after["currencies"][0]["on_account"], "30.00")
        self.assertEqual(after["coverage"]["activity_scope"], "COVERED_SUBTOTAL")
        self.assertEqual(after["held_count"], 1)
        self.assertEqual(after["latest_sync"]["VOUCHER_HISTORY"]["diagnostic"], "capture_failed")
        self.assertEqual(after["sources"]["receivable"][0]["freshness"], "STALE")
        self.assertEqual(self.fingerprint(), before)
        print("PHASE9C_REPORT " + json.dumps({"admin": admin, "agent": group, "receipt": detail, "bill": bill,
            "history": history, "posting": record, "corrected": after, "preservation_before": before,
            "preservation_after": self.fingerprint(), "additional_outbound_accounting_operations": 0}, default=str), flush=True)

    def test_native_projection_pages_and_scopes_current_observations(self):
        zero, zero_ledger = self.linked_customer("Projection explicit zero")
        missing, _ = self.linked_customer("Projection no evidence")
        self.capture_balances([self.row("31000.00"), self.row("0.00", "ZERO", ledger=zero_ledger)])
        self.capture_balances([self.row("33000.00", opening_balance="725.20")], "LEDGER_BALANCE")
        invoices, receipt, bills = self.original()
        self.complete([*invoices, receipt], bills)

        def page(actor=self.admin, **params):
            response = self.admin_api(actor).get("/api/sync/snapshot/", {
                "entity": "customer-finance", "protocol": "2", "limit": 1, **params,
            }, **headers(self.brand))
            self.assertEqual(response.status_code, 200, response.data)
            self.assertIn("no-store", response["Cache-Control"])
            return response.data

        first = batch = page()
        rows = {}
        while True:
            rows.update({row["id"]: row for row in batch["rows"]})
            if not batch["next_snapshot"]:
                break
            batch = page(snapshot=batch["next_snapshot"])
            self.assertEqual(batch["cursor"], first["cursor"])

        original = rows[self.customer.pk]
        self.assertEqual(original["overview"]["ledger_balance"][0]["opening"]["amount"], "725.20")
        self.assertEqual(original["overview"]["currencies"][0]["receivable"], "31000.00")
        self.assertEqual(original["bill_count"], 3)
        self.assertEqual(rows[zero.pk]["overview"]["currencies"][0]["receivable"], "0.00")
        self.assertEqual(rows[missing.pk]["overview"]["availability"], "UNAVAILABLE")
        self.assertEqual(rows[missing.pk]["overview"]["currencies"], [])
        quiet = page(since=first["cursor"], scope=first["scope"])
        self.assertEqual((quiet["mode"], quiet["rows"], quiet["removed_ids"]), ("delta", [], []))
        record_change(self.brand.pk, "financial", self.customer.pk, "invalidated", dataset_id=self.a.pk)
        changed = page(since=quiet["cursor"], scope=first["scope"])
        self.assertEqual([row["id"] for row in changed["rows"]], [self.customer.pk])
        other = Agent.objects.create(user=fixtures.user(self.brand, "projection-other", role="AGENT"))
        self.assertEqual(page(other.user, since=first["cursor"], scope=first["scope"])["mode"], "reset")
        self.assertEqual(page(other.user)["rows"], [])
        self.assertEqual(page(other.user, snapshot=first["next_snapshot"])["mode"], "reset")

        self.capture_balances([self.row("32000.00")])
        self.assertEqual(page(since=changed["cursor"], scope=first["scope"])["mode"], "reset")

    def test_native_master_projection_preserves_identity_and_agent_scope(self):
        private = TallyLedger.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
            name="Private master", bank_account_number="private fixture field")
        scope = headers(self.brand)
        publication = TallySyncRun.objects.create(company=self.brand, connection=self.first, workspace_revision=1,
            source_snapshot_at=timezone.now(), status="COMPLETED")
        for component, records in (("ledgers", [self.ledger, private]), ("ledger_groups", [self.group])):
            TallyMasterCheckpoint.objects.create(connection=self.first, workspace_revision=1, baseline=publication,
                publication=publication, component=component, source={"epoch": "fixture"}, cursor=0, digest="b" * 64,
                evidence={"usable": {row.external_id.replace("-", ""): True for row in records},
                          "records": {row.external_id: {"bill_wise": True, "revision": 11} for row in records}})

        def page(actor=self.admin, entity="ledger-masters", **params):
            result = self.admin_api(actor).get("/api/sync/snapshot/", {"entity": entity, "protocol": 2, **params}, **scope)
            self.assertEqual(result.status_code, 200, result.data)
            return result.data

        initial = page()
        self.assertEqual([row["id"] for row in initial["rows"]], [self.ledger.pk, private.pk])
        self.assertTrue(initial["rows"][0]["bill_wise"])
        self.assertEqual(initial["rows"][0]["source_revision"], 11)
        self.assertNotIn("bank_account_number", initial["rows"][1])
        agent = page(self.agent.user)
        self.assertEqual([row["id"] for row in agent["rows"]], [self.ledger.pk])
        self.assertEqual(page(self.agent.user, "ledger-groups")["rows"][0]["id"], self.group.pk)
        self.assertNotIn("assigned_agents", page(self.agent.user, "ledger-groups")["rows"][0])
        self.ledger.name = "Renamed buyer"
        self.ledger.save(update_fields=["name"])
        record_change(self.brand.pk, "ledger_master", self.ledger.pk, "invalidated", "administrators", dataset_id=self.a.pk)
        record_change(self.brand.pk, "ledger_master", 0, "invalidated", dataset_id=self.a.pk)
        changed = page(since=initial["cursor"], scope=initial["scope"])
        self.assertEqual([(row["id"], row["name"]) for row in changed["rows"]], [(self.ledger.pk, "Renamed buyer")])
        self.assertEqual(page(self.agent.user, since=agent["cursor"], scope=agent["scope"])["mode"], "reset")

    def test_authorization_matrix_and_nested_group_reassignment(self):
        nested = TallyLedgerGroup.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
            name="Nested", path="Sundry Debtors / Nested", parent=self.group)
        self.ledger.parent_group = nested
        self.ledger.save(update_fields=["parent_group"])
        self.customer.tally_ancestry = [nested.pk, self.group.pk]
        self.customer.save(update_fields=["tally_ancestry"])
        self.capture_balances([self.row("31000.00")])
        _, receipt, bills = self.original()
        self.complete([receipt], bills)
        other = Agent.objects.create(user=fixtures.user(self.brand, "reporting-other", role="AGENT"))
        foreign = fixtures.user(Brand.objects.create(name="Foreign finance"), "reporting-foreign")
        platform = fixtures.user(None, "reporting-platform")
        platform.is_superuser = True
        platform.save(update_fields=["is_superuser"])
        client = self.agent.user
        audience = {}
        for label, path, params in [
            ("customer_overview", None, {}), ("ledger_opening_closing", None, {}),
            ("bill_list", None, {"part": "bills"}), ("bill_detail", None, {"part": "bills", "id": bills[0]["bill_guid"]}),
            ("receipt_list", None, {"part": "vouchers", "category": "RECEIPT"}),
            ("voucher_detail", None, {"part": "vouchers", "id": receipt["voucher_guid"]}),
        ]:
            statuses = [self.get(path, actor=actor, params=params).status_code for actor in (self.admin, client, other.user, foreign)]
            self.assertEqual(statuses, [200, 200, 404, 409])
            audience[label] = statuses
        for path in ("outstanding/summary/", "outstanding/customers/", f"ledgers/{self.ledger.pk}/",
                     f"vouchers/{self.voucher.pk}/", f"vouchers/{self.voucher.pk}/?version=999999"):
            self.assertIn(self.get(path, actor=client).status_code, (403, 404))
        self.assertEqual(self.get("outstanding/agent/", actor=client, params={"agent": other.pk}).status_code, 404)
        self.assertEqual(self.get(actor=client, params={"part": "bills", "id": str(uuid4())}).status_code, 404)
        self.assertEqual(self.get(actor=client, params={"part": "vouchers", "id": str(uuid4())}).status_code, 404)
        self.assertEqual(self.read(actor=platform, params={"company": self.brand.pk})["name"], self.customer.name)
        self.assertEqual(self.get("outstanding/summary/", actor=client).status_code, 403)
        filtered = self.read("outstanding/agent/", actor=client, params={"part": "customers", "search": "unrelated", "page_size": 1})
        self.assertEqual(filtered["count"], 0)
        page = self.read("outstanding/agent/", actor=client, params={"part": "customers", "page_size": 1})
        self.assertEqual((page["count"], page["results"][0]["id"]), (1, self.customer.pk))
        direct = TallyAgentGroupAssignment.objects.create(company=self.brand, agent=self.agent, group=nested)
        dedup = self.read("outstanding/agent/", actor=client)
        self.assertEqual(dedup["coverage"]["customers"], 1)
        self.assertEqual(dedup["currencies"][0]["receivable"], "31000.00")
        direct.agent = other
        direct.save(update_fields=["agent"])
        self.assertEqual(self.get(actor=client).status_code, 404)
        self.assertEqual(self.get(actor=other.user).status_code, 404)
        self.assignment.delete()
        moved = self.read(actor=other.user)
        previous = self.get(actor=client)
        self.assertEqual(previous.status_code, 404)
        direct.delete()
        self.assertEqual(self.get(actor=other.user).status_code, 404)
        event = record_change(self.brand.pk, "financial", 0, "invalidated", dataset_id=self.a.pk)
        self.assertTrue(visible_changes(type(event).objects.filter(pk=event.pk), client, self.agent.pk).exists())
        self.assertEqual((event.entity_id, event.scope), ("0", "company"))
        valid_foreign = self.get(actor=foreign, scope=headers(foreign.brand))
        self.assertEqual(valid_foreign.status_code, 404)
        print("PHASE9C_AUTH " + json.dumps({"matrix_admin_assigned_unassigned_foreign": audience,
            "nested_deduplicated": dedup, "reassigned": moved, "old_agent_status": previous.status_code,
            "foreign_with_own_workspace_status": valid_foreign.status_code, "search": filtered, "authorized_page": page,
            "scoped_invalidation": {"entity": event.entity, "id": event.entity_id, "scope": event.commercial_scope}}, default=str), flush=True)

    def test_independent_publication_and_membership_races(self):
        self.capture_balances([self.row("30000.00")])
        staged = self.capture_balances([self.row("31000.00")], publish=False)
        from .models import TallySyncRun

        other_admin = fixtures.user(Brand.objects.create(name="Unrelated reporting tenant"), "independent-report")

        def unrelated():
            close_old_connections()
            try:
                return self.get("outstanding/summary/", actor=other_admin, scope=headers(other_admin.brand))
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as worker:
            def publish():
                result = finalize_sync(TallySyncRun.objects.get(sync_id=staged[0]), actor=self.first.agent)
                separate = worker.submit(unrelated).result(timeout=15)
                self.assertEqual((separate.status_code, separate.data["availability"]), (200, "UNAVAILABLE"))
                return result

            _, current = self.race(publish, lambda: self.get("outstanding/agent/", actor=self.agent.user))
        self.assertEqual(current.data["currencies"][0]["receivable"], "31000.00")

        def revoke():
            with commercial_operation(self.brand.pk):
                Agent.objects.filter(pk=self.agent.pk).update(is_active=False)

        _, inactive = self.race(revoke, lambda: self.get(actor=self.agent.user))
        self.assertEqual(inactive.status_code, 404)
        Agent.objects.filter(pk=self.agent.pk).update(is_active=True)
        another = Agent.objects.create(user=fixtures.user(self.brand, "report-reassign", role="AGENT"))

        def reassign():
            with commercial_operation(self.brand.pk):
                TallyAgentGroupAssignment.objects.filter(pk=self.assignment.pk).update(agent=another)

        _, revoked = self.race(reassign, lambda: self.get(actor=self.agent.user))
        self.assertEqual(revoked.status_code, 404)
        self.assertEqual(self.read(actor=another.user)["currencies"][0]["receivable"], "31000.00")

        def invalidate_attribution():
            with commercial_operation(self.brand.pk):
                Customer.objects.filter(pk=self.customer.pk).update(import_status="REVIEW")

        _, unavailable = self.race(invalidate_attribution, lambda: self.get())
        self.assertEqual(unavailable.data["availability"], "UNAVAILABLE")
        self.assertEqual(unavailable.data["currencies"], [])
        workspace = headers(self.brand)
        _, stale = self.race(lambda: advance_workspace_revision(tenant=self.brand, expected_revision=1),
                             lambda: self.get(scope=workspace))
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(self.read("outstanding/summary/")["currencies"], [])
        CommercialDataset.objects.filter(pk=self.a.pk).update(status="ARCHIVED")
        self.assertEqual(self.get().status_code, 404)
        self.assertEqual(self.read("outstanding/summary/")["availability"], "UNAVAILABLE")
        CommercialDataset.objects.create(brand=self.brand, name="Independent standalone", mode="STANDALONE", status="ACTIVE")
        standalone = self.read("outstanding/summary/")
        self.assertEqual((standalone["mode"], standalone["results"]), ("STANDALONE", []))
        print("PHASE9C_WORKSPACE " + json.dumps({"published": current.status_code, "disabled": inactive.status_code,
            "reassigned": revoked.status_code, "attribution": unavailable.data["availability"],
            "old_workspace": stale.status_code, "standalone_finance": standalone}, default=str), flush=True)

    def test_phase12_readers_share_scope_and_keep_exact_report_materialization(self):
        from django.urls import resolve

        before = self.fingerprint()
        self.capture_balances([self.row("120.00")])
        bill = self.bill("Synthetic exact balance", "50.00")
        voucher = self.make_voucher("Synthetic exact receipt", "RECEIPT", "-10.00",
            [self.allocation("-10.00", bill)])
        capture, _ = self.complete([voucher], [bill])
        cases = [
            ("outstanding/agent/", self.agent.user, {}),
            ("outstanding/agent/", self.agent.user, {"part": "customers"}),
            ("outstanding/summary/", self.admin, {"part": "agents"}),
            (f"customers/{self.customer.pk}/outstanding/", self.agent.user, {"part": "bills"}),
            (f"customers/{self.customer.pk}/outstanding/", self.agent.user, {"part": "vouchers"}),
        ]
        digests = {}
        for path, actor, query in cases:
            with commercial_operation(self.brand.pk):
                baseline = self.get(path, actor=actor, params=query)
            with CaptureQueriesContext(connection) as queries:
                shared = self.get(path, actor=actor, params=query)
            self.assertEqual(shared.status_code, 200)
            self.assertEqual(shared.content, baseline.content)
            self.assertTrue(any("business_brand" in row["sql"] and "FOR SHARE" in row["sql"] for row in queries))
            self.assertFalse(any("FOR UPDATE" in row["sql"] for row in queries))
            digests[query.get("part", "overview")] = canonical_hash(shared.data)

        url = "/api/tally/outstanding/agent/"
        match = resolve(url)
        request = APIRequestFactory().get(url, {"report": "financial"}, **headers(self.brand))
        force_authenticate(request, user=self.agent.user)
        response = match.func(request, **match.kwargs)
        with CaptureQueriesContext(connection) as late:
            response.render()
        self.assertEqual(len(late), 0)

        held, release = Event(), Event()

        def read(hold=False):
            close_old_connections()
            try:
                def trace(execute, sql, params, many, context):
                    result = execute(sql, params, many, context)
                    if hold and "agents_agent" in sql and "FOR SHARE" in sql:
                        held.set()
                        self.assertTrue(release.wait(20))
                    return result

                with connection.execute_wrapper(trace):
                    return self.get("outstanding/agent/", actor=self.agent.user)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as workers:
            first = workers.submit(read, True)
            try:
                self.assertTrue(held.wait(15))
                second = workers.submit(read).result(timeout=15)
                self.assertEqual(second.status_code, 200)
            finally:
                release.set()
            self.assertEqual(first.result(timeout=15).content, second.content)

        self.first.refresh_from_db()
        self.retire_current(self.first, 1)
        archive = {"report": "archive", "company": self.brand.pk, "part": "bills", "dataset": self.a.pk,
                   "connection": self.first.pk, "component": "VOUCHER_HISTORY", "capture": capture[0]}
        with commercial_operation(self.brand.pk):
            original = self.get("outstanding/summary/", params=archive)
        retained = self.get("outstanding/summary/", params=archive)
        self.assertEqual(retained.status_code, 200)
        self.assertEqual(retained.content, original.content)
        self.assertEqual(self.get("outstanding/summary/", actor=self.agent.user, params=archive).status_code, 403)
        self.assertEqual(self.fingerprint(), before)
        print("PHASE12A_REPORT_SAFETY " + json.dumps({"equivalent": digests, "archive_sha256": canonical_hash(retained.data),
            "late_render_queries": len(late), "two_concurrent_same_agent_requests": 2,
            "stock_before_after": [before["physical_stock"], self.stock.stock], "protected_invoice": before["invoice_hash"],
            "outbound_operations": 0}), flush=True)

    def test_dashboard_query_count_does_not_grow_per_customer_or_bill(self):
        self.capture_balances([self.row("120.00")])

        def measure():
            started = perf_counter()
            with CaptureQueriesContext(connection) as queries:
                response = self.read("outstanding/agent/", actor=self.agent.user)
            return len(queries), response, (perf_counter() - started) * 1000

        few, initial, _ = measure()
        rows = [self.row("120.00")]
        activity, bills = [], []
        for index in range(30):
            _, ledger = self.linked_customer(f"Scale customer {index}")
            rows.append(self.row("120.00", ledger=ledger))
            bill = self.bill(f"BILL-{index}", "80.00", ledger=ledger, due_date="2026-10-20")
            bills.append(bill)
            activity.append(self.make_voucher(f"RECEIPT-{index}", "RECEIPT", "-40.00",
                                              [self.allocation("-40.00", bill)], ledger=ledger))
        self.capture_balances(rows)
        self.complete(activity, bills)
        many, result, duration = measure()
        self.assertEqual(initial["coverage"]["customers"], 1)
        self.assertEqual(result["coverage"]["customers"], 31)
        self.assertEqual(result["currencies"][0]["receivable"], "3720.00")
        self.assertEqual(result["currencies"][0]["receipt"], "1200.00")
        self.assertLessEqual(many, few + 2)
        print("PHASE9C_SCALE " + json.dumps({"customers": 31, "vouchers": 30, "bills": 30,
            "queries_small": few, "queries_scaled": many, "synthetic_latency_ms": round(duration, 2)}, default=str), flush=True)
