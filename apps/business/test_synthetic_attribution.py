import json
import os
import tempfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from time import perf_counter, sleep
from unittest import skipUnless
from uuid import uuid4

import psycopg2
from psycopg2.extras import register_default_jsonb
from django.db import connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import DispatchInvoice, Order
from apps.tally.models import TallyCompanyConnection, TallyLedger, TallySyncRun

from . import test_historical_ownership as phase2a
from .historical_execution import execute_synthetic_attribution, review_synthetic_attribution
from .models import Brand, CommercialDataset
from .synthetic_attribution_sql import EVIDENCE_FIELDS, ROOT_TABLES, GUARD_ACCESS, control_schema, execution_sql, root_guards, source_tables


ISOLATED = os.environ.get("STOCKFLOW_PHASE2B_ISOLATED_DIRECTORY")
REVIEWERS = ("phase2b_reviewer_a", "phase2b_reviewer_b")
EXECUTOR = "phase2b_executor"
APP = "phase2b_app"
REPORTER = "phase2b_report"


def install_disposable_sql(cursor, *, initial_cutover=False):
    expected = Path(ISOLATED).resolve()
    temp = Path(tempfile.gettempdir()).resolve()
    prefixes = ("stockflow-phase2c-", "stockflow-phase2d-", "stockflow-phase3a-", "stockflow-phase3b-",
                "stockflow-phase3c-", "stockflow-phase3d-")
    if not initial_cutover:
        prefixes += ("stockflow-phase2b-",)
    if expected.parent.parent != temp or not expected.parent.name.startswith(prefixes) or expected.name != "db":
        raise RuntimeError("Synthetic attribution requires a validated disposable cluster directory.")
    cursor.execute("SELECT current_database(), host(inet_server_addr()), current_setting('data_directory')")
    database, addr, actual = cursor.fetchone()
    if database != "test_stockflow_phase0" or addr != "127.0.0.1" or Path(actual).resolve() != expected:
        raise RuntimeError("Synthetic attribution installation refused on this server.")
    tables = source_tables()
    for role in ("phase2b_core", "phase2b_source", "phase2b_auditor", *REVIEWERS, EXECUTOR, APP, REPORTER):
        cursor.execute("SELECT 1 FROM pg_roles WHERE rolname = %s", [role])
        if not cursor.fetchone():
            login = "LOGIN" if role in (*REVIEWERS, EXECUTOR, APP, REPORTER) else "NOLOGIN"
            cursor.execute(f"CREATE ROLE {role} {login} NOSUPERUSER NOCREATEDB NOCREATEROLE NOINHERIT NOREPLICATION")
    cursor.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
    for table in tables:
        cursor.execute(f"ALTER TABLE public.{table} OWNER TO phase2b_source")
        cursor.execute(f"GRANT SELECT ON public.{table} TO phase2b_core, {', '.join(REVIEWERS)}, {REPORTER}, {APP}")
    for model, table in ROOT_TABLES.items():
        fields = ("dataset_id", *EVIDENCE_FIELDS) if model == phase2a.CONNECTION else ("dataset_id",)
        cursor.execute(f"GRANT UPDATE ({', '.join(fields)}) ON public.{table} TO phase2b_core")
        cursor.execute(f"GRANT UPDATE (dataset_id) ON public.{table} TO {APP}")
    cursor.execute("GRANT UPDATE (stock) ON public.items_itemvariantsize TO phase2b_app")
    for table in ("business_brand", "business_commercialdataset", "tally_tallyagent", "tally_tallyledger",
                  "agents_agent", "accounts_user"):
        cursor.execute(f"GRANT UPDATE (id) ON public.{table} TO phase2b_core")
    cursor.execute(control_schema(tables, initial_cutover=initial_cutover))
    cursor.execute(GUARD_ACCESS)
    cursor.execute(execution_sql())
    if initial_cutover:
        cursor.execute(execution_sql(initial_cutover=True))
        cursor.execute("GRANT UPDATE (first_managed_at, workspace_revision, commercial_pause_id) ON public.business_brand TO phase2b_core")
        cursor.execute("GRANT UPDATE (status, activated_at, archived_at) ON public.business_commercialdataset TO phase2b_core")
    for sql in root_guards():
        cursor.execute(sql)
    cursor.execute(f"GRANT USAGE ON SCHEMA phase2b_api TO {', '.join((*REVIEWERS, EXECUTOR, APP))}")
    target = ", ".join(REVIEWERS)
    cursor.execute(f"GRANT EXECUTE ON FUNCTION phase2b_api.checkpoint(), phase2b_api.vote(jsonb) TO {target}")
    cursor.execute(f"GRANT EXECUTE ON FUNCTION phase2b_api.execute(uuid,uuid) TO {EXECUTOR}")
    if initial_cutover:
        cursor.execute(f"GRANT EXECUTE ON FUNCTION phase2b_api.execute_initial_cutover(uuid,uuid) TO {EXECUTOR}")
    cursor.execute(f"""GRANT EXECUTE ON FUNCTION phase2b_api.exact_transition(text,jsonb,jsonb),
                    phase2b_api.effective_dataset(text,bigint,bigint) TO {APP}""")


@skipUnless(connection.vendor == "postgresql" and ISOLATED, "requires opt-in disposable PostgreSQL roles")
class SyntheticAttributionTests(TransactionTestCase):
    observe = phase2a.HistoricalOwnershipTests.observe
    history = phase2a.HistoricalOwnershipTests.history

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        connection.ensure_connection()
        cls.dsn = {
            "host": connection.settings_dict["HOST"], "port": connection.settings_dict["PORT"],
            "dbname": connection.settings_dict["NAME"],
        }
        with connection.cursor() as cursor:
            install_disposable_sql(cursor)

    def setUp(self):
        self.brand = Brand.objects.create(name="Phase 2B disposable fixture")
        self.admin = phase2a.user(self.brand, "phase2b-admin")
        self.accounting, self.evidence, self.ledger, self.customer, self.order, self.split, self.invoice = self.history()
        self.dataset = CommercialDataset.objects.create(
            brand=self.brand, name="Prepared synthetic Tally dataset", mode="TALLY",
            verified_tally_company_guid=phase2a.GUID, tally_identity_verified_at=timezone.now(),
        )
        item = Item.objects.create(brand=self.brand, name="Permanent fixture", price=3, type="gents")
        variant = ItemVariant.objects.create(item=item)
        self.stock = ItemVariantSize.objects.create(item_variant=variant, size="S", stock=52)
        self.expiry = timezone.now() + timedelta(minutes=4)
        self.approval_id, self.execution_id = uuid4(), uuid4()

    @contextmanager
    def login(self, role):
        # Genuinely independent PostgreSQL login and session_user. SET ROLE
        # cannot supply a second reviewer identity.
        raw = psycopg2.connect(**self.dsn, user=role, options="-c statement_timeout=20000 -c lock_timeout=8000")
        raw.autocommit = True
        if role in REVIEWERS:
            register_default_jsonb(raw, loads=lambda value: value)
        original = connection.connection
        connection.connection = raw
        try:
            yield raw
        finally:
            connection.connection = original
            raw.close()

    def vote(self, role):
        with self.login(role):
            return review_synthetic_attribution(
                approval_id=self.approval_id, execution_id=self.execution_id, brand_id=self.brand.pk,
                executor=EXECUTOR, expires_at=self.expiry,
            )

    def approve(self):
        self.assertEqual(self.vote(REVIEWERS[0]), "FIRST_REVIEW")
        self.assertEqual(self.vote(REVIEWERS[1]), "APPROVED")

    def run_approved(self):
        with self.login(EXECUTOR):
            return execute_synthetic_attribution(approval_id=self.approval_id, execution_id=self.execution_id)

    def check_unchanged(self):
        for row in (self.accounting, self.customer, self.order, self.split, self.invoice):
            row.refresh_from_db()
            self.assertIsNone(row.dataset_id)
        self.assertEqual(ItemVariantSize.objects.get(pk=self.stock.pk).stock, 52)

    def test_committed_five_roots_preserve_history_and_replay(self):
        started = perf_counter()
        self.approve()
        review_seconds = perf_counter() - started
        started = perf_counter()
        result = self.run_approved()
        execution_seconds = perf_counter() - started
        self.assertEqual(result, self.run_approved())
        self.assertEqual(len(result["assignments"]), 5)
        self.assertEqual(result["before_preservation_digest"], result["after_preservation_digest"])
        for row in (self.accounting, self.customer, self.order, self.split, self.invoice):
            row.refresh_from_db()
            self.assertEqual(row.dataset_id, self.dataset.pk)
        self.assertEqual(self.accounting.dataset_verified_at, self.evidence.observed_at)
        self.assertEqual(TallyLedger.objects.get(pk=self.ledger.pk).connection.dataset_id, self.dataset.pk)
        self.assertEqual(CommercialDataset.objects.get(pk=self.dataset.pk).status, "PREPARING")
        self.assertEqual(ItemVariantSize.objects.get(pk=self.stock.pk).stock, 52)
        self.assertEqual(DispatchInvoice.objects.get(pk=self.invoice.pk).approved_tally_snapshot,
                         self.invoice.approved_tally_snapshot)
        print(f"PHASE2B_TIMING review_seconds={review_seconds:.3f} execution_seconds={execution_seconds:.3f}")
        if os.environ.get("STOCKFLOW_PHASE2B_EXPORT_EXAMPLE") == "1":
            print("PHASE2B_SUCCESS " + json.dumps(result, sort_keys=True))

    def test_independent_roles_and_exact_execution_identity(self):
        self.assertEqual(self.vote(REVIEWERS[0]), "FIRST_REVIEW")
        with self.assertRaisesRegex(Exception, "Distinct reviewers"):
            self.vote(REVIEWERS[0])
        with self.assertRaisesRegex(Exception, "Approved execution identity"):
            self.run_approved()
        self.assertEqual(self.vote(REVIEWERS[1]), "APPROVED")
        for role in (APP, REPORTER, *REVIEWERS):
            with self.login(role) as raw, raw.cursor() as cursor:
                with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                    cursor.execute("SELECT phase2b_api.execute(%s::uuid,%s::uuid)", (str(self.approval_id), str(self.execution_id)))
        with self.login(EXECUTOR) as raw, raw.cursor() as cursor:
            for sql in ("SET ROLE phase2b_reviewer_a", "SELECT phase2b_api.vote('{}'::jsonb)",
                        "SELECT * FROM phase2b_private.stage", "DELETE FROM phase2b_private.audit"):
                with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                    cursor.execute(sql)
            with self.assertRaisesRegex(psycopg2.Error, "Approved execution identity"):
                cursor.execute("SELECT phase2b_api.execute(%s::uuid,%s::uuid)", (str(self.approval_id), str(uuid4())))
        self.check_unchanged()

    def test_ordinary_update_guards_and_session_isolation(self):
        self.approve()
        with self.login(APP) as raw, raw.cursor() as cursor:
            cursor.execute("SELECT set_config('stockflow.workspace_attribution', 'on', false)")
            with self.assertRaisesRegex(psycopg2.Error, "customer dataset is immutable"):
                cursor.execute("UPDATE public.customers_customer SET dataset_id = %s WHERE id = %s",
                               (self.dataset.pk, self.customer.pk))
            with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute("CREATE TABLE public.phase2b_unauthorized(id bigint)")
        with self.login(EXECUTOR) as raw, raw.cursor() as cursor:
            cursor.execute("CREATE TEMP TABLE approval (id uuid)")
            cursor.execute("CREATE TEMP TABLE stage (target bigint)")
            raw.autocommit = False
            cursor.execute("SELECT phase2b_api.execute(%s::uuid,%s::uuid)", (str(self.approval_id), str(self.execution_id)))
            self.assertEqual(cursor.fetchone()[0]["outcome"], "SYNTHETIC_COMMITTED")
            raw.rollback()
            with self.assertRaises(psycopg2.errors.InsufficientPrivilege):
                cursor.execute("UPDATE public.customers_customer SET dataset_id = %s WHERE id = %s",
                               (self.dataset.pk, self.customer.pk))
            raw.rollback()
        self.check_unchanged()
        self.assertEqual(self.run_approved()["outcome"], "SYNTHETIC_COMMITTED")

    def test_new_order_evidence_stock_or_workspace_invalidates_checkpoint(self):
        self.approve()
        TallySyncRun.objects.create(company=self.brand, connection=self.accounting, source_snapshot_at=timezone.now())
        Order.objects.create(customer=self.customer, status="DISPATCHED")
        with self.assertRaisesRegex(Exception, "checkpoint changed"):
            self.run_approved()
        self.check_unchanged()
        if os.environ.get("STOCKFLOW_PHASE2B_EXPORT_EXAMPLE") == "1":
            print("PHASE2B_REJECTED " + json.dumps({
                "outcome": "REJECTED_SOURCE_DRIFT", "approved_root_count": 5, "assigned_root_count": 0,
                "approval_id": str(self.approval_id), "ownership_unchanged": True,
            }))

    def test_preservation_only_drift_and_workspace_revision_are_rejected(self):
        self.approve()
        ItemVariantSize.objects.filter(pk=self.stock.pk).update(stock=53)
        with self.assertRaisesRegex(Exception, "checkpoint changed"):
            self.run_approved()
        self.assertEqual(ItemVariantSize.objects.get(pk=self.stock.pk).stock, 53)
        ItemVariantSize.objects.filter(pk=self.stock.pk).update(stock=52)
        from .datasets import advance_workspace_revision
        advance_workspace_revision(tenant=self.brand, expected_revision=0)
        with self.assertRaisesRegex(Exception, "Workspace revision changed"):
            self.run_approved()
        self.check_unchanged()

    def test_expired_vote_and_incomplete_history_are_rejected(self):
        self.expiry = timezone.now() - timedelta(seconds=1)
        with self.assertRaisesRegex(Exception, "Invalid synthetic approval contract"):
            self.vote(REVIEWERS[0])
        self.expiry = timezone.now() + timedelta(minutes=3)
        TallySyncRun.objects.create(company=self.brand, connection=self.accounting, source_snapshot_at=timezone.now())
        with self.assertRaisesRegex(Exception, "requires review"):
            self.vote(REVIEWERS[0])
        self.check_unchanged()

    def test_two_logins_cannot_seal_altered_scope_or_digests(self):
        self.assertEqual(self.vote(REVIEWERS[0]), "FIRST_REVIEW")
        with connection.cursor() as cursor:
            cursor.execute("SELECT contract FROM phase2b_private.approval WHERE id = %s", [self.approval_id])
            contract = cursor.fetchone()[0]
        if isinstance(contract, str):
            contract = json.loads(contract)
        mutations = (
            ("brand_id", 999999), ("manifest_digest", "9" * 64), ("preservation_digest", "8" * 64),
            ("roots", contract["roots"][1:]), ("roots", [
                {**contract["roots"][0], "dataset_id": 999999}, *contract["roots"][1:]
            ]),
        )
        with self.login(REVIEWERS[1]) as raw, raw.cursor() as cursor:
            for field, value in mutations:
                with self.assertRaisesRegex(psycopg2.Error, "same sealed contract"):
                    cursor.execute("SELECT phase2b_api.vote(%s::jsonb)", [json.dumps({**contract, field: value})])
        self.assertEqual(self.vote(REVIEWERS[1]), "APPROVED")
        self.check_unchanged()

    def test_final_graph_rejects_an_omitted_invoice_even_after_two_votes(self):
        self.assertEqual(self.vote(REVIEWERS[0]), "FIRST_REVIEW")
        with connection.cursor() as cursor:
            cursor.execute("SELECT contract FROM phase2b_private.approval WHERE id = %s", [self.approval_id])
            contract = cursor.fetchone()[0]
        if isinstance(contract, str):
            contract = json.loads(contract)
        self.approval_id, self.execution_id = uuid4(), uuid4()
        # Exercise the SQL boundary independently of the reviewer UI/service.
        contract.update(approval_id=str(self.approval_id), execution_id=str(self.execution_id))
        contract["roots"] = [row for row in contract["roots"] if row["model"] != phase2a.INVOICE]
        for reviewer, outcome in zip(REVIEWERS, ("FIRST_REVIEW", "APPROVED")):
            with self.login(reviewer) as raw, raw.cursor() as cursor:
                cursor.execute("SELECT phase2b_api.vote(%s::jsonb)", [json.dumps(contract)])
                self.assertEqual(cursor.fetchone()[0], outcome)
        with self.assertRaisesRegex(Exception, "Final graph"):
            self.run_approved()
        self.check_unchanged()

    def test_approval_expires_after_both_votes(self):
        self.expiry = timezone.now() + timedelta(seconds=3)
        self.approve()
        sleep(max((self.expiry - timezone.now()).total_seconds(), 0) + 0.1)
        with self.assertRaisesRegex(Exception, "Approval expired"):
            self.run_approved()
        self.check_unchanged()

    def test_concurrent_execution_is_one_audited_result(self):
        self.approve()
        with self.login(EXECUTOR) as first, first.cursor() as cursor:
            first.autocommit = False
            args = (str(self.approval_id), str(self.execution_id))
            cursor.execute("SELECT phase2b_api.execute(%s::uuid,%s::uuid)", args)
            result = cursor.fetchone()[0]

            def second_attempt():
                with self.login(EXECUTOR) as second, second.cursor() as other:
                    other.execute("SELECT phase2b_api.execute(%s::uuid,%s::uuid)", args)
                    return other.fetchone()[0]

            with ThreadPoolExecutor(max_workers=1) as pool:
                other = pool.submit(second_attempt)
                sleep(0.2)
                self.assertFalse(other.done())
                first.commit()
                self.assertEqual(other.result(timeout=10), result)

    def test_audit_failure_rolls_back_assigned_roots(self):
        self.approve()
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION phase2b_private.fixture_reject_audit() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'Synthetic audit failure'; END $$;
                CREATE TRIGGER fixture_reject_audit BEFORE INSERT ON phase2b_private.audit
                FOR EACH ROW EXECUTE FUNCTION phase2b_private.fixture_reject_audit();
            """)
        try:
            with self.assertRaisesRegex(Exception, "Synthetic audit failure"):
                self.run_approved()
            self.check_unchanged()
        finally:
            with connection.cursor() as cursor:
                cursor.execute("DROP TRIGGER fixture_reject_audit ON phase2b_private.audit")
                cursor.execute("DROP FUNCTION phase2b_private.fixture_reject_audit()")
        self.assertEqual(self.run_approved()["outcome"], "SYNTHETIC_COMMITTED")

    def test_later_root_failure_rolls_back_prior_root_writes(self):
        self.approve()
        with connection.cursor() as cursor:
            cursor.execute("""
                CREATE FUNCTION phase2b_private.fixture_reject_invoice() RETURNS trigger LANGUAGE plpgsql AS $$
                BEGIN RAISE EXCEPTION 'Synthetic invoice failure'; END $$;
                CREATE TRIGGER fixture_reject_invoice BEFORE UPDATE OF dataset_id ON public.orders_dispatchinvoice
                FOR EACH ROW EXECUTE FUNCTION phase2b_private.fixture_reject_invoice();
            """)
        try:
            with self.assertRaisesRegex(Exception, "Synthetic invoice failure"):
                self.run_approved()
            self.check_unchanged()
        finally:
            with connection.cursor() as cursor:
                cursor.execute("DROP TRIGGER fixture_reject_invoice ON public.orders_dispatchinvoice")
                cursor.execute("DROP FUNCTION phase2b_private.fixture_reject_invoice()")

    def test_concurrent_stock_writer_waits_for_preservation_commit(self):
        self.approve()
        with self.login(EXECUTOR) as first, first.cursor() as cursor:
            first.autocommit = False
            cursor.execute("SELECT phase2b_api.execute(%s::uuid,%s::uuid)",
                           (str(self.approval_id), str(self.execution_id)))
            result = cursor.fetchone()[0]

            def stock_update():
                with self.login(APP) as second, second.cursor() as other:
                    other.execute("UPDATE public.items_itemvariantsize SET stock = 53 WHERE id = %s", [self.stock.pk])
                    return other.rowcount

            with ThreadPoolExecutor(max_workers=1) as pool:
                waiting = pool.submit(stock_update)
                sleep(0.2)
                self.assertFalse(waiting.done())
                first.commit()
                self.assertEqual(waiting.result(timeout=10), 1)
        self.assertEqual(result["before_preservation_digest"], result["after_preservation_digest"])
        self.assertEqual(ItemVariantSize.objects.get(pk=self.stock.pk).stock, 53)

    def populate_split_population(self):
        orders = Order.objects.bulk_create([
            Order(customer=self.customer, status="DISPATCHED", split_from=self.order) for _ in range(1000)
        ], batch_size=150)
        invoices = DispatchInvoice.objects.bulk_create([
            DispatchInvoice(customer=self.customer, original_order=self.order, dispatch_order=order,
                            invoice_number=f"SYNTHETIC-SCALE-{index}", sequence=index + 2,
                            dispatched_at=timezone.now())
            for index, order in enumerate(orders)
        ], batch_size=150)
        for invoice in invoices:
            invoice.approved_tally_snapshot = {
                **self.invoice.approved_tally_snapshot,
                "invoice_id": invoice.pk, "dispatch_order_id": invoice.dispatch_order_id,
            }
            invoice.review_status = "APPROVED"
            invoice.approved_at = timezone.now()
        DispatchInvoice.objects.bulk_update(invoices, ["approved_tally_snapshot", "review_status", "approved_at"], batch_size=150)

    def test_large_synthetic_split_population(self):
        self.populate_split_population()
        started = perf_counter()
        with CaptureQueriesContext(connection) as review_queries:
            self.approve()
        reviewed = perf_counter()
        with CaptureQueriesContext(connection) as execution_queries:
            result = self.run_approved()
        ended = perf_counter()
        self.assertEqual(len(result["assignments"]), 2005)
        self.assertEqual(result["before_preservation_digest"], result["after_preservation_digest"])
        print(f"PHASE2B_SCALE roots=2005 review_seconds={reviewed-started:.3f} execution_seconds={ended-reviewed:.3f} "
              f"review_client_sql={len(review_queries)} execution_client_sql={len(execution_queries)}")
