"""PostgreSQL-specific regression tests for the tally sync finalize/fail path.

SQLite ignores ``SELECT FOR UPDATE`` and therefore cannot reproduce the
PostgreSQL error that blocked finalization:

    NotSupportedError: FOR UPDATE cannot be applied to the nullable side of
    an outer join

These tests are skipped unless the default backend is PostgreSQL.  Run them
with the project's normal settings (local PostgreSQL):

    venv/Scripts/python.exe manage.py test apps.tally.test_finalize_postgres
"""

import threading
from decimal import Decimal
from unittest import skipUnless

from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework import status

from apps.tally.models import (
    TallyCompanyConnection,
    TallyCustomerOutstanding,
    TallyOutstandingSnapshot,
    TallySyncRun,
)
from apps.tally.services import (
    SyncConflict,
    fail_sync,
    finalize_sync,
    start_sync,
    upload_ledgers,
    upsert_groups,
)

from .tests import TallyTestBase

pg_only = skipUnless(
    connection.vendor == "postgresql",
    "requires PostgreSQL row-locking semantics (SQLite ignores FOR UPDATE)",
)


def assert_no_nullable_side_lock(testcase, queries):
    """Fail if any executed statement locks the nullable side of an outer join."""
    for query in queries:
        sql = query["sql"]
        upper = sql.upper()
        if "FOR UPDATE" in upper:
            testcase.assertNotIn(
                "LEFT OUTER JOIN",
                upper,
                f"FOR UPDATE over a LEFT OUTER JOIN is rejected by PostgreSQL: {sql}",
            )


@pg_only
class PostgresLockingRegressionTests(TallyTestBase):
    """Everyday flows must execute on real PostgreSQL without lock errors."""

    def test_postgres_rejects_locking_nullable_join_side(self):
        # Negative control proving this suite runs against real PostgreSQL
        # locking semantics: the historical fail_sync() query shape
        # (select_for_update + reverse OneToOne select_related) is rejected.
        with self.assertRaisesRegex(
            Exception, "nullable side of an outer join"
        ):
            with transaction.atomic():
                list(
                    TallySyncRun.objects.select_for_update()
                    .select_related("snapshot")
                    .filter(pk=1)
                )

    def test_fail_endpoint_executes_without_lock_error(self):
        # Regression for the exact traceback reported against
        # POST /api/tally/sync/{sync_id}/fail/ (reached after every failed
        # finalize from the connector's catch block).
        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=1)
        self.assertEqual(started.status_code, status.HTTP_201_CREATED, started.data)
        sync_id = started.data["sync_id"]
        self.upload_groups(sync_id, self.standard_groups())
        self.upload_ledgers(sync_id, 0, [self.ledger()])

        with CaptureQueriesContext(connection) as captured:
            failed = self.client.post(
                f"/api/tally/sync/{sync_id}/fail/", {"errors": ["Tally closed"]}, format="json"
            )
        self.assertEqual(failed.status_code, status.HTTP_200_OK, failed.data)
        assert_no_nullable_side_lock(self, captured.captured_queries)

        run = TallySyncRun.objects.get(sync_id=sync_id)
        self.assertEqual(run.status, "FAILED")
        self.assertEqual(run.errors, ["Connector synchronization failed."])
        snapshot = TallyOutstandingSnapshot.objects.get(sync_run=run)
        self.assertEqual(snapshot.status, "FAILED")
        connection_row = TallyCompanyConnection.objects.get(pk=run.connection_id)
        self.assertEqual(connection_row.status, "FAILED")
        self.assertEqual(connection_row.last_error, "Connector synchronization failed.")

    def test_finalize_endpoint_executes_without_lock_error(self):
        with CaptureQueriesContext(connection) as captured:
            sync_id = self.complete_sync(timezone.now())
        assert_no_nullable_side_lock(self, captured.captured_queries)

        run = TallySyncRun.objects.get(sync_id=sync_id)
        self.assertEqual(run.status, "COMPLETED")
        snapshot = TallyOutstandingSnapshot.objects.get(sync_run=run)
        self.assertEqual(snapshot.status, "COMPLETE")
        self.assertIsNone(snapshot.total_receivable)
        self.assertEqual(snapshot.customer_outstandings.get().signed_balance, Decimal("100.00"))
        connection_row = TallyCompanyConnection.objects.get(pk=run.connection_id)
        self.assertEqual(connection_row.status, "CONNECTED")

    def test_repeated_finalize_is_idempotent_on_postgres(self):
        sync_id = self.complete_sync(timezone.now())
        with CaptureQueriesContext(connection) as captured:
            again = self.finalize(sync_id)
        self.assertEqual(again.status_code, status.HTTP_200_OK, again.data)
        assert_no_nullable_side_lock(self, captured.captured_queries)
        self.assertEqual(TallyOutstandingSnapshot.objects.count(), 1)
        run = TallySyncRun.objects.get(sync_id=sync_id)
        self.assertEqual(run.status, "COMPLETED")
        self.assertEqual(run.received_ledger_count, 1)

    def test_finalize_of_superseded_run_returns_success(self):
        first = self.complete_sync(timezone.now() - timezone.timedelta(minutes=5))
        self.complete_sync(timezone.now(), [self.ledger("l-2", "Second", "75")])

        late = self.finalize(first)
        self.assertEqual(late.status_code, status.HTTP_200_OK, late.data)
        first_run = TallySyncRun.objects.get(sync_id=first)
        self.assertEqual(first_run.status, "SUPERSEDED")
        first_snapshot = TallyOutstandingSnapshot.objects.get(sync_run=first_run)
        self.assertEqual(first_snapshot.status, "SUPERSEDED")

    def test_fail_after_completion_does_not_downgrade_run_or_connection(self):
        sync_id = self.complete_sync(timezone.now())
        failed = self.client.post(
            f"/api/tally/sync/{sync_id}/fail/", {"errors": ["late failure"]}, format="json"
        )
        self.assertEqual(failed.status_code, status.HTTP_200_OK, failed.data)
        run = TallySyncRun.objects.get(sync_id=sync_id)
        self.assertEqual(run.status, "COMPLETED")
        snapshot = TallyOutstandingSnapshot.objects.get(sync_run=run)
        self.assertEqual(snapshot.status, "COMPLETE")
        connection_row = TallyCompanyConnection.objects.get(pk=run.connection_id)
        self.assertEqual(connection_row.status, "CONNECTED")
        self.assertEqual(connection_row.last_error, "")

    def test_finalize_with_missing_snapshot_returns_conflict_not_500(self):
        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=1)
        self.assertEqual(started.status_code, status.HTTP_201_CREATED, started.data)
        sync_id = started.data["sync_id"]
        TallyOutstandingSnapshot.objects.filter(sync_run__sync_id=sync_id).delete()

        response = self.finalize(sync_id)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        self.assertIn("detail", response.data)
        self.assertEqual(TallySyncRun.objects.get(sync_id=sync_id).status, "RUNNING")

    def test_finalize_without_any_outstanding_lines(self):
        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=0, expected_batches=1)
        self.assertEqual(started.status_code, status.HTTP_201_CREATED, started.data)
        sync_id = started.data["sync_id"]
        self.upload_groups(sync_id, self.standard_groups())
        uploaded = self.upload_ledgers(sync_id, 0, [])
        self.assertEqual(uploaded.status_code, status.HTTP_200_OK, uploaded.data)
        finished = self.finalize(sync_id)
        self.assertEqual(finished.status_code, status.HTTP_200_OK, finished.data)
        run = TallySyncRun.objects.get(sync_id=sync_id)
        self.assertEqual(run.status, "COMPLETED")
        snapshot = TallyOutstandingSnapshot.objects.get(sync_run=run)
        self.assertEqual(snapshot.status, "COMPLETE")
        self.assertIsNone(snapshot.total_receivable)
        self.assertIsNone(snapshot.total_credit)
        self.assertEqual(TallyCustomerOutstanding.objects.count(), 0)

    def test_failed_run_cannot_be_completed_later(self):
        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=1)
        sync_id = started.data["sync_id"]
        self.upload_groups(sync_id, self.standard_groups())
        self.upload_ledgers(sync_id, 0, [self.ledger()])
        self.client.post(
            f"/api/tally/sync/{sync_id}/fail/", {"errors": ["boom"]}, format="json"
        )
        response = self.finalize(sync_id)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT, response.data)
        run = TallySyncRun.objects.get(sync_id=sync_id)
        self.assertEqual(run.status, "FAILED")
        snapshot = TallyOutstandingSnapshot.objects.get(sync_run=run)
        self.assertEqual(snapshot.status, "FAILED")


@pg_only
class ConcurrentFinalizePostgresTests(TransactionTestCase):
    """Two concurrent finalizations must serialize on the row lock and never
    corrupt run/snapshot/connection state.  Requires PostgreSQL: SQLite has
    no SELECT FOR UPDATE, so these threads would not serialize there."""

    reset_sequences = True

    def setUp(self):
        from apps.business.models import Brand

        self.company = Brand.objects.create(
            name="PG concurrency",
            phone="9",
            email="pg-concurrency@example.com",
            address_line1="A",
        )
        self.connection = TallyCompanyConnection.objects.create(
            company=self.company,
            external_id="Tally-PG",
            name="Tally PG",
            status="CONNECTED",
        )
        self.data = {
            "source_snapshot_at": timezone.now(),
            "tally_company_identifier": "Tally-PG",
            "expected_batches": 1,
            "total_ledger_count": 1,
            "currency": "INR",
        }

    def _running_run(self):
        run, created = start_sync(self.connection, None, self.data)
        self.assertTrue(created)
        upsert_groups(
            run,
            [
                {
                    "external_id": "g-root",
                    "name": "Sundry Debtors",
                    "path": "Sundry Debtors",
                    "depth": 0,
                }
            ],
        )
        upload_ledgers(
            run,
            0,
            [
                {
                    "external_id": "l-1",
                    "name": "Customer One",
                    "group_external_id": "g-root",
                    "is_customer": True,
                    "signed_closing_balance": Decimal("100.00"),
                    "currency": "INR",
                }
            ],
        )
        run.refresh_from_db()
        self.assertEqual(run.status, "RUNNING")
        return run

    def _run_in_threads(self, calls):
        barrier = threading.Barrier(len(calls))
        results, errors = {}, []
        guard = threading.Lock()

        def worker(name, fn):
            connections.close_all()
            try:
                barrier.wait(timeout=10)
                result = fn()
                with guard:
                    results[name] = result
            except BaseException as exc:  # noqa: BLE001 - collected for assertions
                with guard:
                    errors.append((name, repr(exc)))
            finally:
                connections.close_all()

        threads = [
            threading.Thread(target=worker, args=(name, fn), name=name)
            for name, fn in calls
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        self.assertFalse(any(thread.is_alive() for thread in threads), "thread hang")
        return results, errors

    def test_concurrent_finalize_serializes_without_corruption(self):
        run = self._running_run()

        def make_finalize():
            def call():
                with transaction.atomic():
                    return finalize_sync(run)
            return call

        results, errors = self._run_in_threads(
            [("finalize-a", make_finalize()), ("finalize-b", make_finalize())]
        )

        self.assertEqual(errors, [], errors)
        self.assertEqual(len(results), 2, results)
        run.refresh_from_db()
        self.assertEqual(run.status, "COMPLETED")
        self.assertIsNotNone(run.completed_at)
        snapshot = TallyOutstandingSnapshot.objects.get(sync_run=run)
        self.assertEqual(snapshot.status, "COMPLETE")
        self.assertIsNone(snapshot.total_receivable)
        self.assertEqual(snapshot.customer_outstandings.get().signed_balance, Decimal("100.00"))
        self.assertEqual(
            TallyCustomerOutstanding.objects.filter(snapshot=snapshot).count(), 1
        )
        self.assertEqual(
            TallyCompanyConnection.objects.get(pk=self.connection.pk).status,
            "CONNECTED",
        )
        self.assertEqual(run.received_batches, 1)
        self.assertEqual(run.received_ledger_count, 1)

    def test_concurrent_finalize_and_fail_leave_consistent_state(self):
        run = self._running_run()

        def do_finalize():
            with transaction.atomic():
                return finalize_sync(run)

        def do_fail():
            with transaction.atomic():
                return fail_sync(run, ["concurrent failure"])

        results, errors = self._run_in_threads(
            [("finalize", do_finalize), ("fail", do_fail)]
        )

        run.refresh_from_db()
        snapshot = TallyOutstandingSnapshot.objects.get(sync_run=run)
        connection_row = TallyCompanyConnection.objects.get(pk=self.connection.pk)

        # Acceptable outcomes only: finalize won (fail becomes a no-op) or
        # fail won (finalize reports a conflict). No mixed/corrupt state.
        finalize_errors = [e for name, e in errors if name == "finalize"]
        fail_errors = [e for name, e in errors if name == "fail"]
        self.assertEqual(fail_errors, [], errors)

        if run.status == "COMPLETED":
            self.assertEqual(finalize_errors, [], errors)
            self.assertEqual(snapshot.status, "COMPLETE")
            self.assertEqual(connection_row.status, "CONNECTED")
            self.assertIn("fail", results)
        else:
            self.assertEqual(run.status, "FAILED")
            self.assertEqual(snapshot.status, "FAILED")
            self.assertEqual(connection_row.status, "FAILED")
            self.assertEqual(len(finalize_errors), 1, errors)
            self.assertIn("SyncConflict", finalize_errors[0])
            self.assertIn("fail", results)
