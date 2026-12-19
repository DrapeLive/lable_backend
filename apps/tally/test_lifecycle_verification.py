import os
from datetime import timedelta
from pathlib import Path
from tempfile import gettempdir
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone
from psycopg2 import IntegrityError as PostgresIntegrityError, connect
from psycopg2.extras import Json
from rest_framework.exceptions import ValidationError as ApiValidationError
from rest_framework.test import APIClient

from apps.business.datasets import commercial_operation, operating_context
from apps.business.models import Brand, CommercialDataset
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.items.models import ItemVariantSize
from apps.orders.models import DispatchInvoice

from . import test_activation as phase3c
from .activation import authorize_activation
from .company_lifecycle import begin_preparation, finish_preparation, historical_job_evidence
from .company_observations import verified_observation
from .dataset_identity import bind_verified_connection
from .models import (
    TallyAgent, TallyCompanyConnection, TallyConnectorApiKey, TallyLedger, TallyLedgerGroup, TallyManagementAudit, TallyVoucher,
)
from .operating_scope import accounting, operational_connections
from .services import current_outstanding, fail_sync, finalize_sync, start_sync, upload_ledgers, upsert_groups


class LifecycleVerificationTests(phase3c.ActivationFixture):
    def restore(self):
        retired = self.retire_current(self.first, 1)
        prep, _, _ = self.prepare(retired, self.a.verified_tally_company_guid, name="Renamed A")
        capture = self.projection(prep, restore=True)
        result = self.activate(authorize_activation(**self.scope(prep, capture)), capture, "RESTORE")
        return TallyCompanyConnection.objects.get(pk=result["destination_connection_id"])

    def test_enrollment_gap_blocks_brand_key_and_exchange_is_single_use(self):
        retired = self.retire_current(self.first, 1)
        prep, token, prep_grant = self.prepare(retired, uuid4())
        capture = self.projection(prep)
        activation = authorize_activation(**self.scope(prep, capture))
        self.activate(activation, capture)
        self.assertEqual(finish_preparation(authorization=prep_grant, actor_id=self.admin.pk), prep)
        self.assertEqual(begin_preparation(authorization=prep_grant, actor_id=self.admin.pk), prep)
        technical = operational_connections(self.brand.pk).get()
        key = TallyConnectorApiKey(company=self.brand)
        raw_key = key.issue_key()
        key.save()
        query = {"tally_company_identifier": technical.external_id}
        claim = "/api/tally/connector/invoice-sync/"
        self.assertEqual(self.connector_api(raw_key).get(claim, query, **headers(self.brand)).status_code, 400)
        self.assertEqual(self.connector_api(token).get("/api/tally/connector/workspace/").status_code, 401)
        self.assertEqual(operating_context(self.brand.pk).mode, "TALLY")
        reg = self.admin_api().post("/api/tally/registration-keys/", {"external_id": technical.external_id},
                                    format="json", **headers(self.brand))
        self.assertEqual(reg.status_code, 201, reg.data)
        path = "/api/tally/agents/register/"
        payload = {"agent_identifier": reg.data["agent_identifier"], "registration_key": reg.data["registration_key"],
                   "tally_company_identifier": technical.external_id}
        invalid = APIClient(REMOTE_ADDR="192.0.2.77").post(path, {**payload, "tally_company_identifier": str(uuid4())},
                                                         format="json")
        self.assertEqual(invalid.status_code, 400)
        first, second = self.race(
            lambda: APIClient(REMOTE_ADDR="192.0.2.78").post(path, payload, format="json"),
            lambda: APIClient(REMOTE_ADDR="192.0.2.79").post(path, payload, format="json"),
        )
        self.assertEqual(sorted([first.status_code, second.status_code]), [200, 400])
        self.assertEqual(self.connector_api(raw_key).get(claim, query, **headers(self.brand)).status_code, 200)
        self.assertNotIn("token", self.activate(activation, capture))
        self.assertNotIn(first.data["token"], str(list(TallyManagementAudit.objects.values_list("details", flat=True))))
        replacement = self.register(technical)
        self.assertEqual(self.connector_api(first.data["token"]).get("/api/tally/connector/workspace/").status_code, 401)
        self.assertEqual(self.connector_api(replacement).get("/api/tally/connector/workspace/").status_code, 200)
        self.assertEqual(operating_context(self.brand.pk).dataset_id, prep["destination_dataset_id"])

    def test_restored_master_refresh_canonicalizes_guids_and_preserves_current_scope(self):
        technical = self.restore()
        self.customer.refresh_from_db()
        current_ledger_id = self.customer.tally_ledger_id
        self.assertFalse(current_outstanding(self.brand).exists())
        summary = self.admin_api().get("/api/tally/outstanding/summary/")
        self.assertEqual(summary.status_code, 200, summary.data)
        self.assertFalse(summary.data["has_current_snapshot"])
        self.assertIsNone(summary.data["is_stale"])
        old_job = historical_job_evidence(brand_id=self.brand.pk, actor_id=self.admin.pk, connection_id=self.first.pk,
                                          kind="INVOICE", job_id=self.job.pk, reason="Rehearsal review")
        self.assertEqual(old_job["status"], "VALIDATION_ONLY")
        run, _ = start_sync(technical, None, {
            "tally_company_identifier": technical.external_id, "source_snapshot_at": timezone.now(),
            "expected_batches": 1, "total_ledger_count": 1,
        })
        upsert_groups(run, [{"external_id": f"{{{self.group_id.upper()}}}", "name": "Sundry Debtors"}])
        with self.assertRaisesMessage(ApiValidationError, "stable ledger and group GUIDs"):
            upload_ledgers(run, 0, [{"external_id": "Buyer alias", "name": "A Buyer",
                                     "group_external_id": self.group_id, "signed_closing_balance": 41}])
        upload_ledgers(run, 0, [{"external_id": f"{{{self.ledger_id.upper()}}}", "name": "Refreshed A Buyer",
                                 "group_external_id": self.group_id.upper(), "signed_closing_balance": 41}])
        self.assertEqual(finalize_sync(run).status, "COMPLETED")
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.tally_ledger_id, current_ledger_id)
        self.assertEqual(self.customer.name, "Refreshed A Buyer")
        self.assertEqual(TallyLedger.objects.filter(connection=technical).count(), 1)
        self.assertEqual(TallyLedgerGroup.objects.filter(connection=technical).count(), 1)
        self.assertEqual(Customer.objects.filter(dataset=self.a).count(), 1)
        live_voucher = TallyVoucher.objects.create(company=self.brand, connection=technical, sync_run=run,
                                                  external_id=self.voucher.external_id)
        self.assertEqual(list(accounting(TallyVoucher.objects.all(), self.brand).values_list("pk", flat=True)),
                         [live_voucher.pk])
        self.assertFalse(current_outstanding(self.brand).exists())
        self.assertEqual(run.snapshot.customer_outstandings.get().signed_balance, 41)
        self.assertTrue(TallyVoucher.objects.filter(pk=self.voucher.pk, connection=self.first).exists())
        self.assertEqual(TallyLedger.objects.get(pk=self.ledger.pk).customer_id, self.customer.pk)

    def test_temporary_connectivity_and_expiry_do_not_transition_workspace(self):
        run, _ = start_sync(self.first, self.first.agent, {
            "tally_company_identifier": self.first.external_id, "source_snapshot_at": timezone.now(),
            "expected_batches": 1, "total_ledger_count": 0,
        })
        self.assertEqual(fail_sync(run, ["Simulated network interruption"]).status, "FAILED")
        key = TallyConnectorApiKey(company=self.brand, expires_at=timezone.now() - timedelta(seconds=1))
        raw_key = key.issue_key()
        key.save()
        denied = self.connector_api(raw_key).get("/api/tally/connector/workspace/")
        self.assertEqual(denied.status_code, 401)
        self.first.refresh_from_db()
        self.a.refresh_from_db()
        self.assertIsNone(self.first.retired_at)
        self.assertEqual((self.a.status, operating_context(self.brand.pk).revision), ("ACTIVE", 1))
        self.assertEqual(CommercialDataset.objects.filter(brand=self.brand).count(), 1)
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).dataset_id, self.a.pk)

    def test_activation_rechecks_concurrent_identity_and_reauthorizes_actor(self):
        retired = self.retire_current(self.first, 1)
        prep, _, _ = self.prepare(retired, uuid4())
        capture = self.projection(prep)
        grant = authorize_activation(**self.scope(prep, capture))
        technical = TallyCompanyConnection.objects.get(pk=prep["destination_connection_id"])

        def activate_after_observation():
            try:
                self.activate(grant, capture)
            except ValidationError as exc:
                return exc.messages[0]

        group = TallyLedgerGroup.objects.create(
            company=self.brand, connection=technical, external_id=capture["groups"][0]["guid"],
            name="Sundry Debtors", path="Sundry Debtors",
        )
        ledger = TallyLedger.objects.create(
            company=self.brand, connection=technical, external_id=capture["ledgers"][0]["guid"],
            name="A Buyer", parent_group=group, is_customer=True,
        )
        grant = authorize_activation(**self.scope(prep, capture))
        with patch("apps.tally.company_lifecycle.timezone.now", return_value=timezone.now() + timedelta(minutes=11)):
            with self.assertRaisesMessage(ValidationError, "fresh identity evidence"):
                self.activate(grant, capture)

        def refresh_mock_ledger():
            with commercial_operation(self.brand.pk):
                TallyLedger.objects.filter(pk=ledger.pk).update(name="Changed staged ledger")

        _, rejection = self.race(refresh_mock_ledger, activate_after_observation)
        self.assertIn("staged ledgers conflict", rejection)
        TallyLedger.objects.filter(pk=ledger.pk).update(name="A Buyer")
        grant = authorize_activation(**self.scope(prep, capture))
        _, rejection = self.race(lambda: self.observe(technical, self.admin, technical.agent, uuid4()),
                                 activate_after_observation)
        self.assertIn(rejection, ("CONFLICTING_IDENTITY_EVIDENCE",
                                  "The destination has unresolved historical ownership or accounting work."))
        self.admin.is_active = False
        self.admin.save(update_fields=["is_active"])
        with self.assertRaises(PermissionDenied):
            self.activate(grant, capture)
        self.assertEqual(operating_context(self.brand.pk).revision, 2)

    @skipUnless(os.getenv("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires the verified disposable role rehearsal")
    def test_valid_relationship_requires_authorized_session_and_transaction_even_in_raw_sql(self):
        retired = self.retire_current(self.first, 1)
        prep, _, _ = self.prepare(retired, self.a.verified_tally_company_guid, name="Renamed A")
        technical = TallyCompanyConnection.objects.get(pk=prep["destination_connection_id"])
        CommercialDataset.objects.filter(pk=self.a.pk).update(status="PREPARING")
        bind_verified_connection(
            tenant=self.brand, connection_id=technical.pk, dataset_id=self.a.pk,
            observation=verified_observation(company=self.brand, connection_id=technical.pk,
                                             challenge_id=prep["challenge_id"]),
        )
        ledger = TallyLedger.objects.create(company=self.brand, connection=technical, external_id=self.ledger_id,
                                          customer=self.customer, name="Current buyer", is_customer=True)
        attempted = Customer.objects.filter(pk=self.customer.pk)
        default_role_message = "transaction-scoped lifecycle authorization"
        with self.assertRaisesMessage(IntegrityError, default_role_message), transaction.atomic():
            attempted.update(tally_ledger=ledger)
        self.customer.tally_ledger = ledger
        with self.assertRaisesMessage(IntegrityError, default_role_message), transaction.atomic():
            Customer.objects.bulk_update([self.customer], ["tally_ledger"])

        validated = Path(os.environ["STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"]).resolve()
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_database(), host(inet_server_addr()), current_setting('data_directory')")
            dbname, addr, actual = cursor.fetchone()
            self.assertTrue(dbname.startswith("test_stockflow_phase3d"))
            self.assertEqual(addr, "127.0.0.1")
            self.assertEqual(Path(actual).resolve(), validated)
            self.assertEqual(validated.parent.parent, Path(gettempdir()).resolve())
            self.assertTrue(validated.parent.name.startswith("stockflow-phase3d-"))
            for role in ("phase3d_ordinary_app", "phase3d_lifecycle_executor"):
                cursor.execute(f"GRANT SELECT ON ALL TABLES IN SCHEMA public TO {role}")
                for table in ("tally_tallyledger", "business_brand", "business_commercialdataset",
                              "tally_tallycompanyconnection", "tally_tallyagent",
                              "tally_companyidentitychallenge", "tally_companyidentityevidence",
                              "agents_agent", "accounts_user"):
                    cursor.execute(f"GRANT UPDATE (id) ON public.{table} TO {role}")
                cursor.execute(f"GRANT UPDATE (tally_ledger_id) ON public.customers_customer TO {role}")
                cursor.execute(f"GRANT INSERT ON public.tally_tallymanagementaudit TO {role}")
                cursor.execute(f"GRANT USAGE ON SEQUENCE public.tally_tallymanagementaudit_id_seq TO {role}")
        dsn = {"host": addr, "port": connection.settings_dict["PORT"], "dbname": dbname}
        permit = {"purpose": "RESTORE", "dataset_id": self.a.pk, "customer_id": self.customer.pk,
                  "previous_ledger_id": self.ledger.pk, "operational_ledger_id": ledger.pk,
                  "operation_id": str(uuid4()), "revision": 2}
        mint = ("INSERT INTO public.tally_tallymanagementaudit "
                "(company_id, connection_id, actor_id, action, details, created_at) "
                "VALUES (%s, %s, %s, 'LIFECYCLE_CONTINUITY_AUTH', %s, now())")
        values = (self.brand.pk, technical.pk, self.admin.pk, Json(permit))
        update = "UPDATE public.customers_customer SET tally_ledger_id = %s WHERE id = %s"
        params = [ledger.pk, self.customer.pk]
        for role in ("phase3d_ordinary_app", "phase3d_lifecycle_executor"):
            raw = connect(**dsn, user=role)
            try:
                with raw.cursor() as cursor:
                    with self.assertRaisesMessage(PostgresIntegrityError, default_role_message):
                        cursor.execute(update, params)
                    raw.rollback()
                    if role == "phase3d_ordinary_app":
                        with self.assertRaisesMessage(PostgresIntegrityError, "authorized rehearsal login"):
                            cursor.execute(mint, values)
                        raw.rollback()
                    else:
                        cursor.execute(mint, values)
                        raw.commit()
                        with self.assertRaisesMessage(PostgresIntegrityError, default_role_message):
                            cursor.execute(update, params)
                        raw.rollback()
                        cursor.execute(mint, values)
                        cursor.execute(update, params)
                        self.assertEqual(cursor.rowcount, 1)
                        raw.rollback()
            finally:
                raw.close()
        with self.assertRaisesMessage(IntegrityError, "verified closed-workspace continuity"), transaction.atomic():
            TallyLedger.objects.filter(pk=ledger.pk).update(external_id=str(uuid4()))
            with connection.cursor() as cursor:
                cursor.execute(mint, values)
                cursor.execute(update, params)
        another_customer = Customer.objects.create(company=self.brand, dataset=self.a, name="Another fixture")
        wrong_reverse = TallyLedger.objects.create(
            company=self.brand, connection=technical, external_id=self.ledger_id.upper(), customer=another_customer,
            name="Wrong reverse identity", is_customer=True,
        )
        foreign = Brand.objects.create(name="Foreign authorization fixture")
        foreign_connection = TallyCompanyConnection.objects.create(company=foreign, external_id="Foreign history")
        foreign_ledger = TallyLedger.objects.create(
            company=foreign, connection=foreign_connection, external_id=self.ledger_id,
            name="Foreign ledger", is_customer=True,
        )
        for rejected, guard_message in (
            (wrong_reverse, "verified closed-workspace continuity"),
            (foreign_ledger, "customer and linked ledger must have the same dataset"),
        ):
            with self.subTest(ledger=rejected.pk), self.assertRaisesMessage(
                IntegrityError, guard_message,
            ), transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(mint, (self.brand.pk, rejected.connection_id, self.admin.pk,
                                      Json({**permit, "operational_ledger_id": rejected.pk})))
                cursor.execute(update, [rejected.pk, self.customer.pk])
        with self.assertRaisesMessage(IntegrityError, "verified closed-workspace continuity"), transaction.atomic():
            TallyAgent.objects.filter(connection=technical).update(revoked_at=timezone.now())
            with connection.cursor() as cursor:
                cursor.execute(mint, values)
                cursor.execute(update, params)
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).tally_ledger_id, self.ledger.pk)

    def test_customer_pointer_writer_waits_for_restoration(self):
        retired = self.retire_current(self.first, 1)
        prep, _, _ = self.prepare(retired, self.a.verified_tally_company_guid, name="Renamed A")
        capture = self.projection(prep, restore=True)
        grant = authorize_activation(**self.scope(prep, capture))

        def redirect():
            try:
                with commercial_operation(self.brand.pk):
                    Customer.objects.filter(pk=self.customer.pk).update(tally_ledger=self.ledger)
            except IntegrityError as exc:
                return str(exc).splitlines()[0]

        restored, rejected = self.race(lambda: self.activate(grant, capture, "RESTORE"), redirect)
        self.assertIn("customer ledger", rejected)
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).tally_ledger_id,
                         restored["continuity"][0]["operational_ledger_id"])

    def seed_pre_financial_schema_amounts(self):
        # These two rehearsals reverse older migrations with pre-Phase-9A fixtures.
        TallyLedger.objects.filter(company=self.brand).update(opening_balance=0, closing_balance=0, signed_closing_balance=0)
        type(self.balance).objects.filter(pk=self.balance.pk).update(receivable_amount=37, credit_amount=0, currency="INR")
        type(self.balance.snapshot).objects.filter(pk=self.balance.snapshot_id).update(
            total_receivable=37, total_credit=0, currency="INR")

    def test_phase_three_migrations_preserve_preexisting_records_and_reverse_where_safe(self):
        self.seed_pre_financial_schema_amounts()
        legacy = Brand.objects.create(name="Legacy duplicate fixture")
        legacy_rows = TallyCompanyConnection.objects.bulk_create([
            TallyCompanyConnection(company=legacy, external_id="Legacy One"),
            TallyCompanyConnection(company=legacy, external_id="Legacy Two"),
        ])
        agent_id = self.first.agent.pk
        credential_hash = self.first.agent.token_hash
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        earlier = {"business": "0009_brand_commercial_pause", "tally": "0041_workspace_provenance"}
        previous = [(app, earlier.get(app, name)) for app, name in latest]
        try:
            executor = MigrationExecutor(connection)
            executor.migrate(previous)
            models = executor.loader.project_state(previous).apps
            connection_model = models.get_model("tally", "TallyCompanyConnection")
            self.assertEqual(connection_model.objects.filter(pk__in=[c.pk for c in legacy_rows], is_enabled=True).count(), 2)
            self.assertEqual(models.get_model("tally", "TallyAgent").objects.get(pk=agent_id).token_hash, credential_hash)
        finally:
            MigrationExecutor(connection).migrate(latest)
        self.assertEqual(TallyAgent.objects.get(pk=agent_id).token_hash, credential_hash)
        self.assertFalse(operational_connections(legacy.pk).exists())
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).dataset_id, self.a.pk)
        self.assertEqual(ItemVariantSize.objects.get(pk=self.stock.pk).stock, 37)
        self.assertEqual(DispatchInvoice.objects.get(pk=self.invoice.pk).approved_tally_snapshot,
                         self.invoice.approved_tally_snapshot)

    def test_reversing_external_identifier_uniqueness_refuses_retained_generations(self):
        technical = self.restore()
        self.seed_pre_financial_schema_amounts()
        self.assertEqual(technical.external_id, self.first.external_id)
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        earlier = {"business": "0009_brand_commercial_pause", "tally": "0042_technical_lifecycle"}
        previous = [(app, earlier.get(app, name)) for app, name in latest]
        with self.assertRaisesMessage(IntegrityError, "uniq_tally_connection_company_external"), transaction.atomic():
            MigrationExecutor(connection).migrate(previous)
        self.assertEqual(TallyCompanyConnection.objects.filter(company=self.brand, external_id=technical.external_id).count(), 2)
        self.assertEqual(operational_connections(self.brand.pk).get().pk, technical.pk)
