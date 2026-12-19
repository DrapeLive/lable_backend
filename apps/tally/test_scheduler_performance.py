"""Opt-in Phase 10C measurements through the ordinary disposable rehearsal APIs."""

import json
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import date, timedelta
from math import ceil
from hashlib import sha256
from statistics import median
from threading import Barrier, Event
from time import perf_counter
from unittest import mock, skipUnless
from uuid import uuid4

from django.db import close_old_connections, connection, connections, transaction
from django.test import override_settings
from django.utils import timezone

from apps.agents.models import Agent
from apps.business.datasets import commercial_operation
from apps.business.test_dataset_operating_context import user
from apps.business.test_phase_one_cutover import headers

from . import test_financial_capture, test_financial_lifecycle, test_fleet
from .financial_capture import FINANCIAL
from .models import (
    TallyAgentGroupAssignment, TallyFleetState, TallyLedger, TallyManagementAudit, TallyOutstandingSnapshot, TallySyncBatch, TallySyncRequest,
    TallySyncRun, TallyVoucherVersion,
)
from .switching_readiness import switching_readiness
from .test_activation import ActivationFixture


def elapsed(since):
    return round((perf_counter() - since) * 1000, 3)


def distribution(values):
    result = {"samples": len(values), "median": round(median(values), 3), "max": max(values)}
    if len(values) >= 20:
        result["p95"] = sorted(values)[ceil(.95 * len(values)) - 1]
    return result


def profile(action, locking=None):
    started = perf_counter()
    waits, returned = [], []
    statements = 0
    phase12 = os.environ.get("STOCKFLOW_PHASE10C_BENCHMARK") == "phase12"
    sql_groups = Counter()
    lock_commits, transaction_times = [], []
    first_sql = None
    session = connections[connection.alias]
    commit = session.commit

    def measured_commit():
        commit()
        if first_sql:
            transaction_times.append(elapsed(first_sql))
        if returned:
            lock_commits.append(elapsed(returned[0]))

    def trace(execute, sql, params, many, context):
        nonlocal statements
        nonlocal first_sql
        statements += 1
        timing = perf_counter()
        brand_lock = "business_brand" in sql and ("FOR UPDATE" in sql or "FOR SHARE" in sql)
        if phase12:
            first_sql = first_sql or timing
            match = re.search(r'(?:FROM|UPDATE|INTO) "([^"]+)"', sql)
            sql_groups[sql.split()[0] + " " + (match[1] if match else "(transaction)")] += 1
        if brand_lock and locking is not None:
            locking.set()
        result = execute(sql, params, many, context)
        if brand_lock:
            waits.append(elapsed(timing))
            returned.append(perf_counter())
        return result

    with connection.execute_wrapper(trace), mock.patch.object(session, "commit", measured_commit) if phase12 else nullcontext():
        response = action()
        if hasattr(response, "render"):
            response.render()
    stats = {"ms": elapsed(started), "queries": statements,
             "bytes": len(response.content) if hasattr(response, "content") else None,
             "brand_lock_acquire_ms": round(sum(waits), 3), "brand_lock_entries": len(waits),
             "first_lock_return_to_response_ms": elapsed(returned[0]) if returned else None}
    if phase12:
        stats.update(sql_groups=dict(sql_groups), lock_return_to_commit_ms=lock_commits,
                     first_sql_to_commit_ms=transaction_times,
                     response_sha256=sha256(response.content).hexdigest() if hasattr(response, "content") else None)
    return response, stats


def measure_overlap(brand_id, first, second, *, lock_expected=True, shared_reader=False):
    held, waiting = Event(), Event()

    def holder():
        close_old_connections()
        try:
            if shared_reader:
                acquired = []

                def trace(execute, sql, params, many, context):
                    result = execute(sql, params, many, context)
                    if "business_brand" in sql and "FOR SHARE" in sql:
                        acquired.append(perf_counter())
                        held.set()
                        if not waiting.wait(20):
                            raise TimeoutError("Contender did not enter its Brand lock query.")
                    return result

                with connection.execute_wrapper(trace):
                    response, result = profile(first)
                if response.status_code != 200 or len(acquired) != 1:
                    raise AssertionError(response.data)
                return {**result, "lock_return_to_response_ms": elapsed(acquired[0])}
            with commercial_operation(brand_id):
                acquired = perf_counter()
                held.set()
                if not waiting.wait(20):
                    raise TimeoutError("Contender did not enter its Brand lock query.")
                response, result = profile(first)
                if getattr(response, "status_code", 200) != 200:
                    raise AssertionError(response.data)
            return {**result, "held_through_commit_ms": elapsed(acquired)}
        finally:
            close_old_connections()

    def contender():
        close_old_connections()
        try:
            if not held.wait(20):
                raise TimeoutError("Report did not acquire the Brand lock.")
            response, result = profile(second, locking=waiting if lock_expected else None)
            if not lock_expected:
                waiting.set()
            return result, getattr(response, "status_code", None)
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as workers:
        holding, contending = workers.submit(holder), workers.submit(contender)
        root = holding.result(timeout=40)
        metrics, status = contending.result(timeout=40)
    return {"holder": root, "contender": metrics, "status": status}


def sizes(query, columns=()):
    table = query.model._meta.db_table
    with connection.cursor() as cursor:
        fields = (" + ".join(f"pg_column_size({connection.ops.quote_name(column)})" for column in columns)
                  if columns else f"pg_column_size({connection.ops.quote_name(table)})")
        cursor.execute(f"SELECT count(*), coalesce(sum({fields}), 0) FROM {connection.ops.quote_name(table)} "
                       "WHERE id = ANY(%s)", [list(query.values_list("pk", flat=True))])
        rows, storage = cursor.fetchone()
    return {"rows": rows, "column_bytes": storage}


@skipUnless(os.environ.get("STOCKFLOW_PHASE10C_BENCHMARK") and os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"),
            "opt-in disposable PostgreSQL benchmark")
@override_settings(TALLY_SYNTHETIC_FLEET_ENABLED=True, TALLY_FINANCIAL_STALE_MINUTES=15)
class SchedulerPerformanceTests(ActivationFixture):
    fleet_url = test_fleet.FleetTests.fleet_url
    clear = test_fleet.FleetTests.clear
    admin_fleet = test_fleet.FleetTests.admin_fleet
    post = test_fleet.FleetTests.post
    initialize = test_fleet.FleetTests.initialize
    operate = test_fleet.FleetTests.operate
    window = test_fleet.FleetTests.window
    close = test_fleet.FleetTests.close
    acknowledge = test_fleet.FleetTests.acknowledge
    capture = test_financial_lifecycle.FinancialLifecycleTests.capture
    start_payload = test_financial_lifecycle.FinancialLifecycleTests.start_payload
    connector_post = test_financial_lifecycle.FinancialLifecycleTests.connector_post
    row = test_financial_lifecycle.FinancialLifecycleTests.row
    make_capture = test_financial_lifecycle.FinancialLifecycleTests.make_capture
    linked_customer = test_financial_lifecycle.FinancialLifecycleTests.linked_customer
    bill = test_financial_lifecycle.FinancialLifecycleTests.bill
    make_voucher = test_financial_lifecycle.FinancialLifecycleTests.make_voucher
    allocation = test_financial_lifecycle.FinancialLifecycleTests.allocation
    batch = test_financial_lifecycle.FinancialLifecycleTests.batch
    get = test_financial_lifecycle.FinancialLifecycleTests.get
    archive = test_financial_lifecycle.FinancialLifecycleTests.archive

    def checked(self, action, expected=200):
        response, metrics = profile(action)
        self.assertEqual(response.status_code, expected, response.data)
        return response.data, metrics

    def test_fleet_workloads(self):
        with connection.cursor() as cursor:
            cursor.execute("SHOW server_version")
            version = cursor.fetchone()[0]
        mode = os.environ["STOCKFLOW_PHASE10C_BENCHMARK"]
        if mode == "cross":
            device, = self.initialize(1)
            paused, _ = self.checked(lambda: self.admin_fleet("pause", purpose="RETIREMENT"))
            dashboard = lambda: self.get("outstanding/summary/", actor=self.admin)
            results = {"status": measure_overlap(self.brand.pk, dashboard, lambda: self.operate(device, "status")),
                "acknowledgment": measure_overlap(self.brand.pk, dashboard,
                                                lambda: self.acknowledge(device, paused["pause"]))}
            self.assertTrue(all(result["status"] == 200 for result in results.values()), results)
            print("PHASE10C_FLEET_OVERLAP " + json.dumps(results), flush=True)
            return
        operations, devices = [], []
        for count in (1, 3, 10):
            devices += self.initialize(count - len(devices))
            actor = devices[0]
            windows = []
            for _ in range(7):
                opened, opened_metrics = self.checked(lambda: self.operate(actor, "open"))
                _, closed_metrics = self.checked(lambda: self.close(actor, opened["window"]))
                windows.append({"open": opened_metrics, "close": closed_metrics})
            paused, pause_metrics = self.checked(lambda: self.admin_fleet("pause", purpose="RETIREMENT"))
            pause = paused["pause"]
            acknowledgments = [self.checked(lambda: self.acknowledge(device, pause))[1] for device in devices]
            samples = []
            for _ in range(7):
                if mode == "optimized":
                    drained, ack = self.checked(lambda: self.operate(actor, "ack", pause=pause,
                        completion=self.clear, recover_published=True))
                    samples.append([ack])
                else:
                    _, status = self.checked(lambda: self.operate(actor, "status"))
                    drained, ack = self.checked(lambda: self.acknowledge(actor, pause))
                    samples.append([status, ack])
                self.assertEqual(drained["state"], "DRAINED")
                self.assertEqual(len(drained["installations"]), count)
            state = TallyFleetState.objects.get(connection=self.first)
            snapshot = {"fleet": sizes(TallyFleetState.objects.filter(pk=state.pk), ("scope", "installations", "pause")),
                "audit": sizes(TallyManagementAudit.objects.filter(connection=self.first, action__startswith="FLEET_"), ("details",))}
            operations.append({"installations": count, "windows": windows, "pause": pause_metrics,
                "acknowledgments": acknowledgments, "paused_ticks": samples,
                "paused_tick_ms": distribution([round(sum(r["ms"] for r in sample), 3) for sample in samples]),
                "storage": snapshot})
            self.assertEqual(self.admin_fleet("resume", pause=pause).data["state"], "ACTIVE")
        print("PHASE10C_FLEET " + json.dumps({"mode": mode, "postgresql": version, "operations": operations}), flush=True)

    @override_settings(TALLY_SYNTHETIC_FLEET_ENABLED=False)
    def test_financial_scale_and_contention(self):
        self.as_of = timezone.now() - timedelta(minutes=30)
        self.accounting_date, self.company, self.master = date(2026, 10, 31), self.first.external_id, 50
        self.counter = TallyLedger.objects.create(company=self.brand, connection=self.first,
                                                  external_id=str(uuid4()), name="Benchmark counterparty")
        if os.environ["STOCKFLOW_PHASE10C_BENCHMARK"] == "cross":
            self.measure_commercial_overlap()
            return
        ledgers, bills, vouchers = [self.ledger], [], []
        results = []
        for customers, activities in ((100, 100), (300, 500), (750, 1000)):
            for i in range(len(ledgers), customers):
                ledgers.append(self.linked_customer(f"Benchmark customer {i}")[1])
            for i in range(len(bills), customers):
                bills.append(self.bill(f"Bench bill {i}", "25.00", ledger=ledgers[i]))
            for i in range(len(vouchers), activities):
                party = i % customers
                vouchers.append(self.make_voucher(f"Bench receipt {i}", "RECEIPT", "-10.00",
                    [self.allocation("-10.00", bills[party])], ledger=ledgers[party]))
            balance = self.start_payload(self.make_capture(count=customers))
            rows = [self.row("120.00", ledger=ledger) for ledger in ledgers]
            self.checked(lambda: test_financial_capture.FinancialCaptureTests.batch(self, balance, rows))
            self.checked(lambda: self.connector_post(f"/api/tally/sync/{balance[0]}/finalize/"))
            manifest = self.capture(vouchers, bills)
            manifest["expected_voucher_batches"] = ceil(activities / 500)
            capture = self.start_payload(manifest)
            stages = [self.checked(lambda i=i: self.batch(capture, vouchers[i:i+500], bills if i == 0 else [],
                batch_index=i//500))[1] for i in range(0, activities, 500)]
            _, published = self.checked(lambda: self.connector_post(f"/api/tally/sync/{capture[0]}/finalize/"))
            responses = [self.checked(lambda: self.get("outstanding/agent/", actor=self.agent.user)) for _ in range(5)]
            self.assertTrue(all(payload["coverage"]["customers"] == customers for payload, _ in responses))
            results.append({"customers": customers, "bills": len(bills), "vouchers": activities,
                            "read": [stats for _, stats in responses], "staging": stages, "publication": published})

        if os.environ["STOCKFLOW_PHASE10C_BENCHMARK"] in ("inspect", "phase12"):
            from .financial_reporting import report_voucher_versions

            if os.environ.get("STOCKFLOW_PHASE13A_PROFILE"):
                import cProfile
                import pstats
                profiler = cProfile.Profile()
                with profiler:
                    _, measured = self.checked(lambda: self.get("outstanding/agent/", actor=self.agent.user))
                functions = []
                for (file, line, name), (_, calls, own, cumulative, _) in pstats.Stats(profiler).stats.items():
                    if cumulative >= .0005:
                        functions.append([file.rsplit("\\", 1)[-1], line, name, calls, own, cumulative])
                reference = None
                if os.environ.get("STOCKFLOW_PHASE13A_COMPARE_REPORT") == "1":
                    from importlib.util import module_from_spec, spec_from_file_location
                    from pathlib import Path
                    from . import financial_reporting
                    path = Path(os.environ["STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"]).parent / "a13_before_reporting.py"
                    spec = spec_from_file_location("apps.tally.phase13a_reference", path)
                    old = module_from_spec(spec)
                    spec.loader.exec_module(old)
                    with mock.patch.object(financial_reporting, "read_reports", old.read_reports):
                        _, reference = self.checked(lambda: self.get("outstanding/agent/", actor=self.agent.user))
                    self.assertEqual(reference["response_sha256"], measured["response_sha256"])
                # A separate cold connection and line trace avoid perturbing the matched latency waves.
                import linecache
                import sys
                from .financial_reporting import read_reports, report_amounts

                lines = Counter()
                def trace(frame, event, arg):
                    if frame.f_code not in (read_reports.__code__, report_amounts.__code__):
                        return None
                    previous, started = frame.f_lineno, perf_counter()
                    def in_report(frame, event, arg):
                        nonlocal previous, started
                        now = perf_counter()
                        lines[(frame.f_code.co_filename, previous)] += now - started
                        previous, started = frame.f_lineno, now
                        return in_report
                    return in_report

                session = connections[connection.alias]
                session.close()
                connect_samples = []
                connect = session.connect
                def timed_connect():
                    start = perf_counter()
                    try:
                        return connect()
                    finally:
                        connect_samples.append(elapsed(start))
                prior_trace = sys.gettrace()
                with mock.patch.object(session, "connect", timed_connect):
                    try:
                        sys.settrace(trace)
                        _, cold = self.checked(lambda: self.get("outstanding/agent/", actor=self.agent.user))
                    finally:
                        sys.settrace(prior_trace)
                self.assertEqual(cold["response_sha256"], measured["response_sha256"])
                print("PHASE13A_STAGES " + json.dumps({"connect_ms": connect_samples, "cold_request": cold,
                    "inclusive_line_ms": [[line, linecache.getline(file, line).strip(), round(seconds * 1000, 3)]
                                          for (file, line), seconds in sorted(lines.items())]}), flush=True)
                print("PHASE13A_PROFILE " + json.dumps({"request": measured, "same_fixture_reference": reference, "functions": sorted(
                    functions, key=lambda row: -row[-1])}), flush=True)

            selector = report_voucher_versions(self.brand, [ledger.customer_id for ledger in ledgers])
            plan = json.loads(selector.explain(analyze=True, buffers=True, format="json"))[0]
            def operations(node):
                record = {"type": node["Node Type"], "rows": node["Actual Rows"], "loops": node["Actual Loops"]}
                if node.get("Index Name"):
                    record["index"] = node["Index Name"]
                return [record, *(row for child in node.get("Plans", []) for row in operations(child))]
            print("PHASE10C_PLAN " + json.dumps({"planning_ms": plan["Planning Time"], "execution_ms": plan["Execution Time"],
                "operations": operations(plan["Plan"]), "retained_versions": sizes(
                    TallyVoucherVersion.objects.filter(run__connection=self.first), ("evidence",))}), flush=True)
            if os.environ["STOCKFLOW_PHASE10C_BENCHMARK"] == "inspect":
                return

        def parallel_readers(readers):
            ready = Barrier(readers)
            def worker():
                close_old_connections()
                try:
                    ready.wait(20)
                    return self.checked(lambda: self.get("outstanding/agent/", actor=self.agent.user))[1]
                finally:
                    close_old_connections()
            with ThreadPoolExecutor(max_workers=readers) as workers:
                pending = [workers.submit(worker) for _ in range(readers)]
                return [future.result(timeout=90) for future in pending]

        order_waiting, report_locked = Event(), Event()

        def report():
            close_old_connections()
            try:
                with commercial_operation(self.brand.pk):
                    acquired = perf_counter()
                    report_locked.set()
                    self.assertTrue(order_waiting.wait(20))
                    _, report_metrics = self.checked(lambda: self.get("outstanding/agent/", actor=self.agent.user))
                return {**report_metrics, "held_through_commit_ms": elapsed(acquired)}
            finally:
                close_old_connections()

        def writer():
            close_old_connections()
            try:
                self.assertTrue(report_locked.wait(20))
                lock = {}
                def trace(execute, sql, params, many, context):
                    start = perf_counter()
                    if "business_brand" in sql and "FOR UPDATE" in sql:
                        order_waiting.set()
                        try:
                            return execute(sql, params, many, context)
                        finally:
                            lock["brand_lock_acquire_ms"] = elapsed(start)
                    return execute(sql, params, many, context)
                started = perf_counter()
                with connection.execute_wrapper(trace), commercial_operation(self.brand.pk):
                    type(self.draft).objects.filter(pk=self.draft.pk).update(notes="Disposable performance rehearsal")
                return {**lock, "transaction_ms": elapsed(started)}
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = [workers.submit(report), workers.submit(writer)]
            delays = [future.result(timeout=90) for future in pending]
        if os.environ["STOCKFLOW_PHASE10C_BENCHMARK"] == "phase12":
            readers = {}
            for count in (1, 5, 20):
                readers[count] = []
                for _ in range(3):
                    started = perf_counter()
                    wave = parallel_readers(count)
                    self.assertEqual({item["response_sha256"] for item in wave},
                                     {results[-1]["read"][-1]["response_sha256"]})
                    readers[count].append({"wave_ms": elapsed(started), "requests": wave})
        else:
            readers = {count: parallel_readers(count) for count in (1, 5, 20)}
        source = self.first
        source.refresh_from_db()
        self.retire_current(source, 1)
        page, archived = self.checked(lambda: self.archive("bills", source=source, component="VOUCHER_HISTORY",
                                                           capture=capture, params={"page_size": 25}))
        self.assertEqual((len(page["results"]), page["count"]), (25, 750))
        snapshots = sizes(TallyOutstandingSnapshot.objects.filter(connection=source), ("reconciliation",))
        versions = sizes(TallyVoucherVersion.objects.filter(run__connection=source), ("evidence",))
        print("PHASE10C_FINANCE " + json.dumps({"workloads": results, "contended": delays, "readers": readers,
            "archive": archived, "storage": {"snapshots": snapshots, "voucher_versions": versions}}), flush=True)

    def measure_commercial_overlap(self):
        balance = self.start_payload(self.make_capture(count=1))
        self.checked(lambda: test_financial_capture.FinancialCaptureTests.batch(self, balance, [self.row("120.00")]))
        master = self.start_payload({"tally_company_identifier": self.first.external_id,
            "source_snapshot_at": timezone.now().isoformat(),
            "expected_batches": 1, "total_ledger_count": 1})
        self.checked(lambda: self.connector_post(f"/api/tally/sync/{master[0]}/ledgers/", {"batch_index": 0,
            "ledgers": [{"external_id": self.ledger.external_id, "name": self.ledger.name,
                "group_external_id": self.group_id, "signed_closing_balance": "100.00", "is_customer": True}]}))

        def dashboard():
            return self.get("outstanding/summary/", actor=self.admin)

        def concurrent(action, status=None, first=dashboard, lock_expected=True):
            result = measure_overlap(self.brand.pk, first, action, lock_expected=lock_expected)
            self.assertEqual(result["status"], status, result)
            return result

        def reassign():
            with commercial_operation(self.brand.pk):
                TallyAgentGroupAssignment.objects.filter(pk=self.assignment.pk).update(agent=replacement)

        def revoke():
            with commercial_operation(self.brand.pk):
                Agent.objects.filter(pk=self.agent.pk).update(is_active=False)

        def readiness():
            return switching_readiness(actor_id=self.admin.pk, brand_id=self.brand.pk)

        replacement = Agent.objects.create(user=user(self.brand, "bench-report-replacement", role="AGENT"))
        results = {}
        for label, action in (("financial_publication", balance), ("master_publication", master)):
            results[label] = concurrent(lambda: self.connector_post(f"/api/tally/sync/{action[0]}/finalize/"), 200)
        results["agent_reassignment"] = concurrent(reassign)
        results["membership_revocation"] = concurrent(revoke)
        results["order_creation"] = concurrent(
            lambda: self.admin_api().post("/api/orders/", {"customer": self.customer.pk, "agent": replacement.pk},
                format="json", **headers(self.brand)), 201)
        results["retirement_readiness"] = concurrent(readiness, lock_expected=False)
        bill = self.bill("Overlap archived bill", "25.00")
        voucher = self.make_voucher("Overlap archived receipt", "RECEIPT", "-10.00", [self.allocation("-10.00", bill)])
        capture = self.start_payload(self.capture([voucher], [bill]))
        self.checked(lambda: self.batch(capture, [voucher], [bill]))
        self.checked(lambda: self.connector_post(f"/api/tally/sync/{capture[0]}/finalize/"))
        self.first.refresh_from_db()
        self.retire_current(self.first, 1)
        results["archive_and_readiness"] = concurrent(readiness,
            first=lambda: self.archive("bills", source=self.first, component="VOUCHER_HISTORY", capture=capture),
            lock_expected=False)
        print("PHASE10C_COMMERCIAL_OVERLAP " + json.dumps(results), flush=True)

    def test_master_batch_sizes(self):
        entries = [{"external_id": str(uuid4()), "name": f"Benchmark ledger {index}", "group_external_id": self.group_id,
                    "is_customer": True, "signed_closing_balance": "100.00"}
                   for index in range(500)]
        cases = []
        batch_sizes = (100, 250, 500)
        if os.environ["STOCKFLOW_PHASE10C_BENCHMARK"] == "phase12":
            batch_sizes *= 3
        for iteration, batch_size in enumerate(batch_sizes):
            before = timezone.now()
            manifest = {"tally_company_identifier": self.first.external_id, "source_snapshot_at": before.isoformat(),
                        "expected_batches": ceil(len(entries) / batch_size), "total_ledger_count": len(entries)}
            run = self.start_payload(manifest)
            stem = f"/api/tally/sync/{run[0]}"
            batches = []
            for offset in range(0, len(entries), batch_size):
                payload = {"batch_index": offset//batch_size, "ledgers": entries[offset:offset+batch_size]}
                _, stats = self.checked(lambda: self.connector_post(stem + "/ledgers/", payload))
                batches.append({**stats, "request_bytes": len(json.dumps(payload).encode())})
            replay = self.connector_post(stem + "/ledgers/", payload)
            self.assertEqual(replay.status_code, 200, replay.data)
            conflict = self.connector_post(stem + "/ledgers/", {**payload, "ledgers": []})
            self.assertEqual(conflict.status_code, 409)
            result, publication = self.checked(lambda: self.connector_post(stem + "/finalize/"))
            self.assertEqual(result["received_ledger_count"], len(entries))
            published = list(TallyLedger.objects.filter(
                connection=self.first, external_id__in=[row["external_id"] for row in entries],
            ).order_by("name").values_list("pk", "name", "customer_id", "is_customer", "parent_group_id", "mapping_status"))
            self.assertEqual(len(published), len(entries))
            if iteration == 0:
                first_publication = published
            else:
                self.assertEqual(published, first_publication)
            cases.append({"rows": len(entries), "batch_size": batch_size, "uploads": batches,
                "wave": iteration // 3 + 1, "existing_ledgers": 0 if iteration == 0 else len(entries),
                "published_equivalence_sha256": sha256(json.dumps(published).encode()).hexdigest(),
                "publication": publication, "rows_per_second": round(len(entries) * 1000 / sum(r["ms"] for r in batches), 2),
                "exact_replay": replay.status_code, "conflicting_replay": conflict.status_code})
        print("PHASE10C_BATCH " + json.dumps(cases), flush=True)
        if os.environ["STOCKFLOW_PHASE10C_BENCHMARK"] == "inspect":
            queued = test_fleet.FleetTests.queue(self)
            self.assertEqual(queued.status_code, 201, queued.data)
            claimed = test_fleet.FleetTests.get(self, test_fleet.FleetTests.claims_url)
            self.assertEqual(claimed.data["request"]["id"], queued.data["id"])
            runs = TallySyncRun.objects.filter(connection=self.first, status__in=("COMPLETED", "SUPERSEDED"))
            print("PHASE10C_MASTER_STORAGE " + json.dumps({
                "retained_runs": sizes(runs), "batch_receipts": sizes(TallySyncBatch.objects.filter(run__in=runs)),
                "lease_metadata": sizes(TallySyncRequest.objects.filter(pk=queued.data["id"]), ("scheduling",)),
            }), flush=True)

    @override_settings(TALLY_SYNTHETIC_FLEET_ENABLED=False, TALLY_SYNTHETIC_INCIDENTS_ENABLED=True,
                       TALLY_SYNTHETIC_INCIDENT_ALERT_REASONS=("stock_master_hsn_invalid",))
    def test_phase12_mixed_commercial_workload(self):
        if os.environ["STOCKFLOW_PHASE10C_BENCHMARK"] != "phase12":
            self.skipTest("Phase 12A mixed benchmark")
        from apps.business.test_commercial_relationships import accounting_fixture, bind
        from apps.business.datasets import advance_workspace_revision
        from apps.business.models import Brand, CommercialDataset
        from apps.notification.models import DeviceToken
        from apps.orders.models import Order, OrderItem
        from .incident_delivery import claim_delivery
        from .incident_models import DiagnosticDelivery, DiagnosticIncident, DiagnosticNotice, DiagnosticWork
        from .incident_notices import materialize_notice
        from .incidents import consume_work, enqueue_work, SWEEP_LANES
        from .test_admin_health import AdminHealthTests

        self.as_of = timezone.now() - timedelta(minutes=25)
        self.accounting_date, self.company, self.master = date(2026, 10, 31), self.first.external_id, 50
        self.run = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=1, source_snapshot_at=self.as_of, started_at=self.as_of - timedelta(seconds=30),
            completed_at=self.as_of + timedelta(seconds=30), status="COMPLETED")
        other = Brand.objects.create(name="Unrelated mixed workload")
        foreign = user(other, "phase12-mix-other")
        dataset, tech, proof = accounting_fixture(other)
        bind(other, dataset, tech, proof)
        CommercialDataset.objects.filter(pk=dataset.pk).update(status="ACTIVE")
        advance_workspace_revision(tenant=other, expected_revision=0)
        scope, independent = headers(self.brand), headers(other)
        escalation = user(self.brand, "phase12-mix-escalation")
        for actor in (self.admin, escalation):
            DeviceToken.objects.create(user=actor, token=f"synthetic-mixed-{actor.pk}")
        policy = {"version": "synthetic-mixed", "reasons": ["stock_master_hsn_invalid"], "severity": "blocking",
                  "channels": ["FCM"], "reminder_seconds": 30, "reminder_count": 1, "escalation_seconds": 120,
                  "reminder_admins": [self.admin.pk], "escalation_admins": [escalation.pk]}
        stock_id, group_id, unit_id, voucher_id = (str(uuid4()) for _ in range(4))
        before = AdminHealthTests.preservation(self)
        rounds = []
        with (self.settings(TALLY_SYNTHETIC_INCIDENT_NOTICE_POLICIES={(self.brand.pk, 1): policy}),
              mock.patch("apps.tally.tasks.evaluate_diagnostic_work.apply_async")):
            for iteration in range(3):
                item, _ = AdminHealthTests.fixture_mapping(self, category=f"Mixed HSN {iteration}")
                with transaction.atomic():
                    self.assertTrue(enqueue_work(self.brand.pk, "item", item.pk))
                pk = DiagnosticWork.objects.get(brand=self.brand, lane="item", entity_key=str(item.pk)).pk
                self.assertTrue(consume_work(pk))
                reminder = DiagnosticNotice.objects.get(revision__incident__entity_key=str(item.pk), stage="REMINDER")
                sweep, _ = DiagnosticWork.objects.get_or_create(brand=self.brand, workspace_revision=1, lane="sweep")
                DiagnosticWork.objects.filter(pk=sweep.pk).update(
                    cursor={"lane": SWEEP_LANES.index("item")}, available_at=timezone.now(),
                )
                commercial = Order.objects.create(customer=self.customer, agent=self.agent, dataset=self.a, status="PENDING")
                line = OrderItem.objects.create(order=commercial, item=self.variant.item, variant=self.variant, item_name="Synthetic",
                    item_price="25.00", size_group="M,L,XL", item_type="gents", quantity=1, packed_quantity=0, stock_reserved=True)
                finance = self.start_payload(self.make_capture(count=1))
                self.checked(lambda: test_financial_capture.FinancialCaptureTests.batch(self, finance, [self.row("120.00")]))
                master = self.start_payload({"tally_company_identifier": self.company,
                    "source_snapshot_at": timezone.now().isoformat(), "expected_batches": 1, "total_ledger_count": 1})
                root = f"/api/tally/sync/{master[0]}"
                staged = {}
                _, staged["ledger_groups"] = self.checked(lambda: self.connector_post(root + "/groups/", {
                    "groups": [{"external_id": self.group_id, "name": self.group.name, "path": self.group.path}],
                }))
                _, staged["master_extraction"] = self.checked(lambda: self.connector_post(root + "/master-extraction/", {
                    "stock_groups": [{"external_id": group_id, "name": "Synthetic stock group", "hsn": "6105"}],
                    "units": [{"external_id": unit_id, "name": "pcs", "decimal_places": 0}],
                    "voucher_types": [{"external_id": voucher_id, "name": "Synthetic Sales",
                                       "numbering_method": "Automatic", "is_inventory_voucher": False}],
                }))
                _, staged["stock"] = self.checked(lambda: self.connector_post(root + "/stock-masters/", {
                    "stock_masters": [{"external_id": stock_id, "guid": stock_id, "name": "Synthetic inventory",
                                       "hsn": "6105", "unit": "pcs", "group": "Synthetic stock group"}],
                }))
                _, staged["ledger"] = self.checked(lambda: self.connector_post(root + "/ledgers/", {"batch_index": 0,
                    "ledgers": [{"external_id": self.ledger.external_id, "name": self.ledger.name,
                                 "group_external_id": self.group_id, "is_customer": True,
                                 "signed_closing_balance": "100.00"}]}))
                operations = {
                    "finance_reader_a": (lambda: self.get("outstanding/summary/", actor=self.admin), 200),
                    "finance_reader_b": (lambda: self.get("outstanding/agent/", actor=self.agent.user), 200),
                    "diagnostics": (lambda: self.admin_api().get("/api/tally/diagnostics/", {"overview": "true"}, **scope), 200),
                    "order": (lambda: self.admin_api().post("/api/orders/", {"customer": self.customer.pk,
                        "agent": self.agent.pk}, format="json", **scope), 201),
                    "packing": (lambda: self.admin_api().patch(f"/api/orders/order-items/{line.pk}/",
                        {"packed_quantity": 3}, format="json", **scope), 200),
                    "master_publish": (lambda: self.connector_post(f"/api/tally/sync/{master[0]}/finalize/"), 200),
                    "finance_publish": (lambda: self.connector_post(f"/api/tally/sync/{finance[0]}/finalize/"), 200),
                    "discovery": (lambda: consume_work(sweep.pk), None),
                    "reminder": (lambda: materialize_notice(reminder.pk, reminder.ready_at), None),
                    "claim": (claim_delivery, None),
                    "unrelated": (lambda: self.admin_api(foreign).get("/api/tally/diagnostics/", **independent), 200),
                }
                barrier = Barrier(len(operations))

                def run(action, expected):
                    close_old_connections()
                    try:
                        barrier.wait(30)
                        result, measurements = profile(action)
                        if expected:
                            self.assertEqual(result.status_code, expected, result.data)
                        else:
                            self.assertTrue(result)
                        return measurements
                    finally:
                        close_old_connections()

                started = perf_counter()
                with ThreadPoolExecutor(max_workers=len(operations)) as workers:
                    futures = {label: workers.submit(run, *operation) for label, operation in operations.items()}
                    measured = {label: future.result(timeout=90) for label, future in futures.items()}
                rounds.append({"wave": iteration + 1, "wall_ms": elapsed(started), "operations": measured,
                               "staging": staged, "pending_source_work": DiagnosticWork.objects.count()})
        after = AdminHealthTests.preservation(self)
        self.assertEqual((before["physical_stock"], before["approval"], before["price"], before["invoices"], before["ledgers"]),
                         (after["physical_stock"], after["approval"], after["price"], after["invoices"], after["ledgers"]))
        print("PHASE12A_MIXED " + json.dumps({"waves": rounds, "stock_before_after": [before["physical_stock"], after["physical_stock"]],
            "approval_sha256": before["approval"], "pending_work": DiagnosticWork.objects.count(),
            "incidents": DiagnosticIncident.objects.count(), "endpoints": DiagnosticDelivery.objects.count(),
            "real_push": 0, "outbound_accounting_operations": 0}), flush=True)
