"""Disposable Phase 13A.1 HTTP and PostgreSQL lock observations."""
import json
import os
import re
import sys
import traceback
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
from threading import Event, Thread
from time import perf_counter, process_time, sleep, thread_time
from unittest.mock import patch

from django.conf import settings
from django.db import connection, connections, transaction
from django.test import override_settings


_request_sample = ContextVar("contention_request_sample", default=None)
_sql_relation = re.compile(r'\b(?:FROM|INTO|UPDATE) "?([a-z_][a-z_\d]*)', re.IGNORECASE)


def timed_span(operation, name):
    @wraps(operation)
    def measured(*args, **kwargs):
        sample = _request_sample.get()
        if sample is None:
            return operation(*args, **kwargs)
        start = perf_counter()
        try:
            return operation(*args, **kwargs)
        finally:
            sample["spans_s"][name] += perf_counter() - start
    return measured


def commit_while_held(label, holder, action, *, rollback=False, report=False, conflict=False):
    """Hold the actual request transaction and return only after the other session commits."""
    held, release = Event(), Event()
    evidence = {"scenario": label}

    def signal():
        evidence["holder_pid"] = connection.connection.info.backend_pid
        held.set()
        if not release.wait(25):
            raise TimeoutError(f"{label} did not release")

    def hold():
        try:
            if report:
                return holder(signal)
            with transaction.atomic():
                result = holder()
                signal()
                if rollback:
                    transaction.set_rollback(True)
                return result
        finally:
            connections.close_all()

    def run():
        try:
            connection.ensure_connection()
            evidence["commercial_pid"] = connection.connection.info.backend_pid
            start = perf_counter()
            result = action()
            if connection.in_atomic_block:
                raise AssertionError("Commercial result escaped without committing")
            evidence["commercial_ms"] = round((perf_counter() - start) * 1000, 3)
            evidence["status"] = getattr(result, "status_code", None)
            return result
        finally:
            connections.close_all()

    with ThreadPoolExecutor(max_workers=2) as pool:
        waiting = pool.submit(hold)
        try:
            if not held.wait(20):
                waiting.result(timeout=5)
                raise AssertionError(f"{label} did not reach its transaction barrier")
            contender = pool.submit(run)
            if conflict:
                deadline = perf_counter() + 12
                with connection.cursor() as cursor:
                    while perf_counter() < deadline and not contender.done():
                        if "commercial_pid" in evidence:
                            cursor.execute("SELECT %s=ANY(pg_blocking_pids(%s))",
                                           [evidence["holder_pid"], evidence["commercial_pid"]])
                            if cursor.fetchone()[0]:
                                break
                        sleep(.05)
                    else:
                        raise AssertionError(f"{label} did not wait for the conflicting PostgreSQL transaction")
                evidence["observed_conflict"] = True
            else:
                contender.result(timeout=12)
                with connection.cursor() as cursor:
                    cursor.execute("SELECT state FROM pg_stat_activity WHERE pid=%s", [evidence["holder_pid"]])
                    state = cursor.fetchone()
                if state != ("idle in transaction",) or evidence["holder_pid"] == evidence["commercial_pid"]:
                    raise AssertionError(f"{label} did not overlap independent PostgreSQL transactions: {state}")
                evidence["holder_state_at_commercial_commit"] = state[0]
            evidence["holder_rolled_back"] = rollback
        finally:
            release.set()
        publication = waiting.result(timeout=30)
        result = contender.result(timeout=30)
    print("PHASE13A1_INDEPENDENCE " + json.dumps(evidence))
    return publication, result


class RequestTrace:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        trace = settings.CONTENTION_TRACE
        def now():
            return round(perf_counter() - trace["origin"], 5)
        sample = {"arrival": now(), "method": request.method, "path": request.path, "locks": [],
                  "sql_s": Counter(), "sql_count": Counter(), "spans_s": Counter()}
        trace["requests"].append(sample)
        cpu = thread_time()
        token = _request_sample.set(sample)

        def record(execute, sql, params, many, context):
            lock = "UPDATE" if "FOR UPDATE" in sql else "SHARE" if "FOR SHARE" in sql else None
            relation = _sql_relation.search(sql)
            group = f"{sql.split(None, 1)[0]}:{relation[1] if relation else '-'}"
            row = None
            if lock or "pg_advisory" in sql:
                row = {"pid": connection.connection.info.backend_pid, "mode": lock or "advisory",
                       "start": now(), "statement": group}
                sample["locks"].append(row)
            start = perf_counter()
            try:
                result = execute(sql, params, many, context)
                if row is not None:
                    row["acquired"] = now()
                return result
            finally:
                sample["sql_count"][group] += 1
                sample["sql_s"][group] += perf_counter() - start

        with connection.execute_wrapper(record):
            try:
                response = self.get_response(request)
                sample["status"] = response.status_code
                return response
            finally:
                sample["completed"] = now()
                sample["thread_cpu_s"] = thread_time() - cpu
                if hasattr(request, "financial_admission_wait"):
                    sample["admission_s"] = request.financial_admission_wait
                    sample["admission_depth"] = request.financial_admission_queue_depth
                    if getattr(request, "financial_report_shared", False):
                        sample["shared_report"] = True
                _request_sample.reset(token)


@contextmanager
def monitor(stop):
    from django.db.backends.base.base import BaseDatabaseWrapper
    from django.db.backends.postgresql.base import DatabaseWrapper
    from rest_framework.renderers import JSONRenderer
    from rest_framework.views import APIView

    from apps.orders import views as order_views
    from apps.sync import events
    from apps.tally import financial_reporting as reports

    set_autocommit = BaseDatabaseWrapper.set_autocommit

    def trace_transaction(db, autocommit, *args, **kwargs):
        sample = _request_sample.get()
        if sample is not None:
            now = perf_counter()
            if not autocommit:
                sample["transaction_start"] = now
            elif started := sample.pop("transaction_start", None):
                sample["spans_s"]["transaction"] += now - started
        return set_autocommit(db, autocommit, *args, **kwargs)

    origin = perf_counter()
    cpu = process_time()
    done = Event()
    trace = {"origin": origin, "requests": [], "observations": [], "stop_reason": None,
             "report_slots": settings.TALLY_REPORT_CONCURRENCY}
    deadline = int(os.environ.get("STOCKFLOW_PHASE13A1_DURATION", "300"))

    def observe():
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_database(),current_setting('max_connections')")
                database, maximum = cursor.fetchone()
                if not database.startswith("test_stockflow_phase3d_") or connection.settings_dict["HOST"] != "127.0.0.1":
                    raise RuntimeError("Expected an isolated loopback test database")
                trace["max_connections"] = int(maximum)
                while not done.is_set():
                    cursor.execute("""
                        SELECT pid,state,wait_event_type,wait_event,pg_blocking_pids(pid),
                            extract(epoch FROM clock_timestamp()-xact_start)::float,
                            extract(epoch FROM clock_timestamp()-query_start)::float,
                            CASE WHEN query LIKE 'SELECT id FROM business_brand WHERE id=%% FOR UPDATE' THEN 'admission'
                                 WHEN query LIKE '%%FOR UPDATE%%' THEN 'writer'
                                 WHEN query LIKE '%%FOR SHARE%%' THEN 'reader'
                                 ELSE split_part(query,' ',1) END
                        FROM pg_stat_activity WHERE datname=current_database() AND pid<>pg_backend_pid()
                    """)
                    sessions = cursor.fetchall()
                    cursor.execute("""
                        SELECT pid,locktype,mode,granted,relation::regclass::text,transactionid::text,page,tuple
                        FROM pg_locks WHERE pid IN (SELECT pid FROM pg_stat_activity
                            WHERE datname=current_database() AND pid<>pg_backend_pid())
                          AND (NOT granted OR locktype IN ('tuple','advisory')
                            OR (locktype='transactionid' AND transactionid IN
                               (SELECT transactionid FROM pg_locks WHERE NOT granted)))
                    """)
                    now = round(perf_counter() - origin, 4)
                    trace["observations"].append([now, sessions, cursor.fetchall()])
                    waits = [q[6] for q in sessions if q[7] == "writer" and q[4]]
                    if int(now) // 25 > len(trace.setdefault("race_stacks", [])):
                        stacks = [traceback.extract_stack(frame) for frame in sys._current_frames().values()]
                        trace["race_stacks"].append([now, [[(os.path.basename(f.filename), f.name, f.lineno)
                            for f in stack[-12:]] for stack in stacks if any(f.name in ("hold_first", "start_second",
                            "workflow_population") for f in stack)]])
                        with open(os.environ["STOCKFLOW_PHASE13A1_TRACE"] + ".stacks", "a", encoding="utf-8") as stream:
                            print(json.dumps(trace["race_stacks"][-1]), file=stream)
                    if not stop.is_set() and (max(waits, default=0) >= 25 or now > deadline):
                        trace["stop_reason"] = {"elapsed": now, "waiting_writer_s": max(waits, default=0)}
                        stop.set()
                    done.wait(.5)
                cursor.execute("""
                    SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()
                    AND pid<>pg_backend_pid() AND xact_start IS NOT NULL
                """)
                trace["other_open_transactions_after_drain"] = cursor.fetchone()[0]
        except Exception as exc:
            trace["monitor_error"] = str(exc)
            stop.set()
        finally:
            connections.close_all()

    with (
        override_settings(CONTENTION_TRACE=trace, MIDDLEWARE=[__name__ + ".RequestTrace", *settings.MIDDLEWARE]),
        patch.object(DatabaseWrapper, "get_new_connection", timed_span(DatabaseWrapper.get_new_connection, "connect")),
        patch.object(BaseDatabaseWrapper, "_commit", timed_span(BaseDatabaseWrapper._commit, "database_commit")),
        patch.object(BaseDatabaseWrapper, "set_autocommit", trace_transaction),
        patch.object(APIView, "perform_authentication", timed_span(APIView.perform_authentication, "authentication")),
        patch.object(APIView, "check_permissions", timed_span(APIView.check_permissions, "authorization")),
        patch.object(JSONRenderer, "render", timed_span(JSONRenderer.render, "serialize")),
        patch.object(reports, "_report_member", timed_span(reports._report_member, "report_membership")),
        patch.object(reports, "read_reports", timed_span(reports.read_reports, "report_projection")),
        patch.object(reports, "report_amounts", timed_span(reports.report_amounts, "report_totals")),
        patch.object(order_views, "dispatch_accounting_readiness",
                     timed_span(order_views.dispatch_accounting_readiness, "dispatch_readiness")),
        patch.object(order_views, "_maybe_auto_approve",
                     timed_span(order_views._maybe_auto_approve, "automatic_invoice_approval")),
        patch.object(events, "flush_publication_changes",
                     timed_span(events.flush_publication_changes, "post_commit_publication")),
    ):
        worker = Thread(target=observe)
        worker.start()
        try:
            yield
        finally:
            done.set()
            worker.join(10)
            trace["cpu_s"] = process_time() - cpu
            trace["elapsed_s"] = perf_counter() - origin
            trace["session_columns"] = ["pid","state","wait_type","wait_event","blockers","xact_age_s","query_age_s","statement"]
            trace["lock_columns"] = ["pid","type","mode","granted","relation","xid","page","tuple"]
            with open(os.environ["STOCKFLOW_PHASE13A1_TRACE"], "w", encoding="utf-8") as stream:
                json.dump(trace, stream)
            if worker.is_alive() or trace.get("monitor_error"):
                raise AssertionError("PostgreSQL lock monitor failed")
            if os.environ.get("STOCKFLOW_PHASE13A1_EXPECT_PROGRESS") and sys.exc_info()[0] is None:
                if trace["stop_reason"]:
                    raise AssertionError(f"Continuous demand stopped early: {trace['stop_reason']}")
                mutations = [r for r in trace["requests"] if r["method"] == "POST" and r["path"] == "/api/orders/"
                             and r.get("status") == 201]
                reports = [r for r in trace["requests"] if "/outstanding/" in r["path"] and r.get("status") == 200]
                if len(mutations) < 4 or not any(mutations[0]["arrival"] < r["arrival"] < mutations[-1]["completed"]
                                                  for r in reports):
                    raise AssertionError("Expected completed concurrent reports and commercial orders")
                orders = [r for r in trace["requests"] if r["path"].startswith("/api/orders/")
                          and r["method"] != "GET" and 200 <= r.get("status", 0) < 300]
                if any(r["completed"] - r["arrival"] > 60 for r in orders):
                    raise AssertionError("Commercial request exceeded the 60-second scratch observation bound")
                if any(lock.get("acquired", lock["start"]) - lock["start"] > 25
                       for r in orders for lock in r["locks"]):
                    raise AssertionError("Commercial writer exceeded the 25-second scratch lock bound")
                if trace["other_open_transactions_after_drain"]:
                    raise AssertionError("Mixed workload left an open database transaction")


if __name__ == "__main__":
    # A fresh application process for the queued-reader / membership-revocation test.
    import sys
    import django
    from pathlib import Path

    database, user_id = sys.argv[1:]
    db = settings.DATABASES["default"]
    scratch = Path(os.environ["STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"])
    pidfile = (scratch / "postmaster.pid").read_text().splitlines()
    if not (database.startswith("test_stockflow_phase3d_") and db["HOST"] == pidfile[5] == "127.0.0.1"
            and str(db["PORT"]) == pidfile[3] and Path(pidfile[1]).resolve() == scratch.resolve()):
        raise RuntimeError("Expected the disposable Phase 3D test cluster")
    db["NAME"] = database
    django.setup()
    from django.contrib.auth import get_user_model
    from rest_framework.test import APIClient
    from apps.business.test_phase_one_cutover import headers

    actor = get_user_model().objects.select_related("brand").get(pk=user_id)
    client = APIClient()
    client.force_authenticate(actor)
    response = client.get("/api/tally/outstanding/agent/", {"report": "financial"}, **headers(actor.brand))
    print(json.dumps({"status": response.status_code, "financial_data": "currencies" in response.data}))

