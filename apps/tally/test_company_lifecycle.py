from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from unittest import skipUnless
from unittest.mock import patch
from uuid import uuid4

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.db.models import QuerySet
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.agents.models import Agent, AgentItem
from apps.business.datasets import advance_workspace_revision, operating_context
from apps.business.historical_ownership import canonical_digest
from apps.business.models import Brand, CommercialDataset
from apps.business.test_commercial_relationships import accounting_fixture, bind
from apps.business.test_dataset_operating_context import user
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import DispatchInvoice, Order, OrderItem
from apps.sync.tickets import issue_ticket, resolve_ticket

from .company_lifecycle import (
    PREPARED, RETIRED, authorize_disconnection, authorize_preparation, begin_preparation,
    cancel_disconnection, finish_preparation, historical_job_evidence, pause_disconnection, retire_connection,
)
from .company_observations import consume_challenge, issue_challenge
from .models import (
    CompanyIdentityChallenge, CompanyIdentityEvidence, TallyAgent, TallyAgentGroupAssignment, TallyCompanyConnection,
    TallyConnectorApiKey, TallyCustomerOutstanding, TallyInvoiceSyncJob, TallyLedger, TallyLedgerGroup,
    TallyGstRegistration, TallyLedgerSyncJob, TallyManagementAudit, TallyOutstandingSnapshot, TallyStockMaster,
    TallySyncRequest, TallySyncRun, TallyVoucher, TallyVoucherType,
)


@skipUnless(connection.vendor == "postgresql", "requires managed PostgreSQL workspace and lifecycle guards")
@override_settings(TALLY_SYNTHETIC_LIFECYCLE_ENABLED=True, SECURE_SSL_REDIRECT=False)
class CompanyLifecycleTests(TransactionTestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Synthetic current books")
        self.admin = user(self.brand, "lifecycle-admin")
        self.dataset, self.source, proof = accounting_fixture(self.brand)
        self.source.name = "Shared company label"
        self.source.save(update_fields=["name"])
        self.connector = self.source.agent
        self.token = self.connector.issue_token()
        self.connector.save()
        bind(self.brand, self.dataset, self.source, proof)
        CommercialDataset.objects.filter(pk=self.dataset.pk).update(status="ACTIVE")
        advance_workspace_revision(tenant=self.brand, expected_revision=0)
        self.challenge = self.observe(self.source, self.admin, self.connector, proof.guid)
        self.customer = Customer.objects.create(company=self.brand, dataset=self.dataset, name="Known buyer")
        self.ledger = TallyLedger.objects.create(
            company=self.brand, connection=self.source, external_id="buyer", name=self.customer.name,
        )
        self.closed_order = Order.objects.create(customer=self.customer, dataset=self.dataset, status="DISPATCHED")
        self.invoice = DispatchInvoice.objects.create(
            customer=self.customer, dataset=self.dataset, original_order=self.closed_order, dispatch_order=self.closed_order,
            invoice_number="SYNTHETIC-3B", sequence=1, dispatched_at=timezone.now(),
        )
        self.invoice.approved_tally_snapshot = {
            "invoice_id": self.invoice.pk, "customer_id": self.customer.pk, "original_order_id": self.closed_order.pk,
            "dispatch_order_id": self.closed_order.pk, "connection_id": self.source.pk, "ledger_id": self.ledger.pk,
            "tally_company_guid": str(proof.guid), "approved_total": "20.00",
        }
        DispatchInvoice.objects.filter(pk=self.invoice.pk).update(
            approved_tally_snapshot=self.invoice.approved_tally_snapshot, review_status="APPROVED", approved_at=timezone.now(),
        )
        self.initial_headers = headers(self.brand)

    def observe(self, source, actor, connector, observed_guid):
        challenge = issue_challenge(company=source.company, connection_id=source.pk, actor=actor)
        consume_challenge(connector, challenge.pk, observed_guid=observed_guid,
                          observed_company=source.name, payload_sha256="a" * 64)
        return challenge.pk

    def authorize(self, **overrides):
        values = {
            "brand_id": self.brand.pk, "actor_id": self.admin.pk, "connection_id": self.source.pk,
            "expected_revision": 1, "challenge_id": self.challenge,
            "reason": "Synthetic scheduled transition", "drain_reference": "mock queue and connector quiescent",
        }
        return authorize_disconnection(**{**values, **overrides})

    def pause(self, grant):
        return pause_disconnection(authorization=grant, actor_id=self.admin.pk)

    def retire(self, grant):
        return retire_connection(authorization=grant, actor_id=self.admin.pk)

    def disconnect(self):
        grant = self.authorize()
        self.pause(grant)
        return self.retire(grant)

    def invoice_job(self, **kwargs):
        fields = {
            "status": "VALIDATION_ONLY", "invoice_snapshot": self.invoice.approved_tally_snapshot,
        }
        return TallyInvoiceSyncJob.objects.create(
            company=self.brand, connection=self.source, workspace_revision=1, invoice=self.invoice, ledger=self.ledger,
            order=self.closed_order, customer=self.customer, invoice_number=self.invoice.invoice_number,
            idempotency_key="phase-3b-invoice", **{**fields, **kwargs},
        )

    def connector_api(self, token=None):
        return APIClient(HTTP_AUTHORIZATION=f"Bearer {token or self.token}")

    def admin_api(self, actor=None):
        client = APIClient()
        client.force_authenticate(actor or self.admin)
        return client

    def preparation(self, retirement, mode="TALLY", proposed_guid=None, name="Shared company label"):
        return authorize_preparation(
            brand_id=self.brand.pk, actor_id=self.admin.pk, retirement_operation_id=retirement["operation_id"],
            expected_revision=2, mode=mode, name=name, expected_guid=proposed_guid,
        )

    def enroll(self, grant):
        return begin_preparation(authorization=grant, actor_id=self.admin.pk)

    def finish(self, grant):
        return finish_preparation(authorization=grant, actor_id=self.admin.pk)

    def post_observation(self, enrollment, observed, name):
        return self.connector_api(enrollment["connector_token"]).post(
            f"/api/tally/connector/identity-challenges/{enrollment['challenge_id']}/",
            {"observed_guid": str(observed), "observed_company": name, "payload_sha256": "b" * 64},
            format="json",
        )

    def test_retirement_with_balance_preserves_business_state_and_closes_workspace(self):
        agent = Agent.objects.create(user=user(self.brand, "warehouse", role="AGENT"))
        item = Item.objects.create(brand=self.brand, name="Permanent goods", price=20)
        variant = ItemVariant.objects.create(item=item)
        stock = ItemVariantSize.objects.create(item_variant=variant, size="38", stock=37)
        permanent_assignment = AgentItem.objects.create(agent=agent, variant=variant)
        draft = Order.objects.create(customer=self.customer, dataset=self.dataset, status="DRAFT", draft_workspace_revision=1)
        ticket = issue_ticket(self.admin)
        self.assertEqual(resolve_ticket(ticket), self.admin)
        pending_challenge = issue_challenge(company=self.brand, connection_id=self.source.pk, actor=self.admin)
        group = TallyLedgerGroup.objects.create(company=self.brand, connection=self.source, external_id="group", name="Receivables")
        assignment = TallyAgentGroupAssignment.objects.create(company=self.brand, group=group, agent=agent)
        run = TallySyncRun.objects.create(company=self.brand, connection=self.source, workspace_revision=1,
                                         source_snapshot_at=timezone.now(), status="COMPLETED")
        snapshot = TallyOutstandingSnapshot.objects.create(
            company=self.brand, connection=self.source, sync_run=run, snapshot_at=timezone.now(), status="COMPLETE",
        )
        balance = TallyCustomerOutstanding.objects.create(
            company=self.brand, snapshot=snapshot, ledger=self.ledger, signed_balance=37, last_synced_at=timezone.now(),
        )
        voucher = TallyVoucher.objects.create(company=self.brand, connection=self.source, sync_run=run,
                                            external_id="retained-voucher", is_optional=False)
        job = self.invoice_job()
        before_hash = canonical_digest(self.invoice.approved_tally_snapshot)
        self.connector.set_registration_key("synthetic-unused-key")
        self.connector.save(update_fields=["registration_key_hash"])
        key = TallyConnectorApiKey(company=self.brand)
        raw_key = key.issue_key()
        key.save()
        grant = self.authorize()
        operation_id = self.pause(grant)
        self.brand.refresh_from_db()
        self.assertEqual(self.brand.workspace_revision, 1)
        self.assertEqual(self.brand.commercial_pause_id, operation_id)
        self.assertEqual(self.pause(grant), operation_id)
        result = self.retire(grant)
        self.assertEqual(self.retire(grant), result)
        self.assertEqual(TallyManagementAudit.objects.filter(action=RETIRED, company=self.brand).count(), 1)
        self.brand.refresh_from_db()
        self.connector.refresh_from_db()
        self.source.refresh_from_db()
        self.dataset.refresh_from_db()
        key.refresh_from_db()
        self.assertEqual(self.brand.workspace_revision, 2)
        self.assertIsNone(self.brand.commercial_pause_id)
        self.assertIsNotNone(self.source.retired_at)
        self.assertFalse(self.source.is_enabled)
        self.assertEqual(self.dataset.status, "ARCHIVED")
        self.assertTrue(operating_context(self.brand.pk).managed)
        self.assertFalse(operating_context(self.brand.pk).available)
        self.assertFalse(self.connector.check_token(self.token))
        self.assertFalse(self.connector.check_registration_key("synthetic-unused-key"))
        self.assertTrue(key.check_key(raw_key))
        self.assertTrue(CompanyIdentityEvidence.objects.filter(challenge_id=self.challenge).exists())
        self.assertTrue(CompanyIdentityChallenge.objects.filter(pk=pending_challenge.pk, consumed_at__isnull=True).exists())
        self.assertIsNone(resolve_ticket(ticket))
        self.assertEqual(Order.objects.get(pk=draft.pk).status, "DRAFT")
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).dataset_id, self.dataset.pk)
        self.assertEqual(Order.objects.get(pk=self.closed_order.pk).dataset_id, self.dataset.pk)
        self.assertEqual(canonical_digest(DispatchInvoice.objects.get(pk=self.invoice.pk).approved_tally_snapshot), before_hash)
        self.assertEqual(ItemVariantSize.objects.get(pk=stock.pk).stock, 37)
        self.assertEqual(ItemVariant.objects.get(pk=variant.pk).qr_code, variant.qr_code)
        self.assertEqual(TallyAgentGroupAssignment.objects.get(pk=assignment.pk).agent_id, agent.pk)
        self.assertEqual(AgentItem.objects.get(pk=permanent_assignment.pk).variant_id, variant.pk)
        self.assertEqual(TallyCustomerOutstanding.objects.get(pk=balance.pk).signed_balance, 37)
        self.assertEqual(TallyVoucher.objects.get(pk=voucher.pk).connection_id, self.source.pk)
        read = historical_job_evidence(brand_id=self.brand.pk, actor_id=self.admin.pk, connection_id=self.source.pk,
                                       kind="INVOICE", job_id=job.pk, reason="Synthetic readback review")
        self.assertEqual(read["job_id"], job.pk)
        self.assertNotIn("invoice_snapshot", read)
        other_admin = user(Brand.objects.create(name="Foreign tenant"), "foreign-history")
        with self.assertRaises(PermissionDenied):
            historical_job_evidence(brand_id=self.brand.pk, actor_id=other_admin.pk, connection_id=self.source.pk,
                                    kind="INVOICE", job_id=job.pk, reason="Foreign historical review")
        denied = self.connector_api().get("/api/tally/connector/invoice-sync/", {}, **self.initial_headers)
        self.assertEqual(denied.status_code, 401)
        denied_key = self.connector_api(raw_key).get("/api/tally/connector/invoice-sync/",
                                                    {"tally_company_identifier": self.source.external_id}, **headers(self.brand))
        self.assertEqual(denied_key.status_code, 400)
        register = APIClient().post("/api/tally/agents/register/", {
            "agent_identifier": str(self.connector.identifier), "registration_key": "synthetic-unused-key",
            "tally_company_identifier": self.source.external_id,
        }, format="json", REMOTE_ADDR="192.0.2.91")
        self.assertEqual(register.status_code, 400)
        self.assertEqual(self.admin_api().get(f"/api/customers/{self.customer.pk}/").status_code, 404)
        self.assertEqual(self.admin_api().get(f"/api/items/{item.pk}/").status_code, 200)
        stale = self.admin_api().post("/api/customers/", {"name": "Stale client"}, format="json", **self.initial_headers)
        self.assertEqual(stale.status_code, 409)
        with self.assertRaises(IntegrityError), transaction.atomic(), connection.cursor() as cursor:
            cursor.execute("UPDATE tally_tallycompanyconnection SET retired_at = NULL, is_enabled = TRUE WHERE id = %s",
                           [self.source.pk])
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyManagementAudit.objects.filter(company=self.brand, action=RETIRED).update(details={})

    def test_source_authorization_and_closed_workspace_are_exact(self):
        foreign = Brand.objects.create(name="Unrelated tenant")
        foreign_admin = user(foreign, "other-admin")
        agent = user(self.brand, "ordinary-agent", role="AGENT")
        for actor in (agent, foreign_admin):
            with self.assertRaises(PermissionDenied):
                self.authorize(actor_id=actor.pk)
        with self.assertRaisesMessage(ValidationError, "managed source"):
            self.authorize(brand_id=foreign.pk, actor_id=foreign_admin.pk, expected_revision=0)
        with self.assertRaises(PermissionDenied):
            self.pause("invalid grant")
        with self.settings(TALLY_SYNTHETIC_LIFECYCLE_ENABLED=False), self.assertRaises(PermissionDenied):
            self.authorize()
        TallyCompanyConnection.objects.filter(pk=self.source.pk).update(status="FAILED")
        grant = self.authorize()
        advance_workspace_revision(tenant=self.brand, expected_revision=1)
        with self.assertRaisesMessage(ValidationError, "revision"):
            self.pause(grant)
        self.source.refresh_from_db()
        self.assertIsNone(self.source.retired_at)
        self.assertEqual(operating_context(self.brand.pk).mode, "TALLY")

    def test_order_and_accounting_blockers_prevent_pause(self):
        for status, reason in (("DRAFT", "DRAFT_ORDER"), ("PENDING", "PENDING_ORDER"),
                               ("PACKED", "PACKED_UNDISPATCHED_ORDER")):
            with self.subTest(status=status), transaction.atomic():
                order = Order.objects.create(customer=self.customer, dataset=self.dataset, status=status,
                                             draft_workspace_revision=1 if status == "DRAFT" else None)
                OrderItem.objects.create(order=order, quantity=3)
                with self.assertRaisesMessage(ValidationError, reason):
                    self.authorize()
                transaction.set_rollback(True)
        with transaction.atomic():
            order = Order.objects.create(customer=self.customer, dataset=self.dataset, status="PENDING",
                                         split_from=self.closed_order)
            OrderItem.objects.create(order=order, quantity=3, packed_quantity=1)
            with self.assertRaises(ValidationError) as blocked:
                self.authorize()
            self.assertTrue({"PARTIALLY_PACKED_ORDER", "PARTIALLY_DISPATCHED_ORDER"} <= set(blocked.exception.messages))
            transaction.set_rollback(True)
        job = self.invoice_job(status="NEEDS_REVIEW", voucher_state="OPTIONAL_PENDING", error_code="OUTCOME_UNKNOWN")
        TallyLedgerSyncJob.objects.create(company=self.brand, connection=self.source, workspace_revision=1,
                                         customer=self.customer, idempotency_key="pending-ledger")
        TallySyncRun.objects.create(company=self.brand, connection=self.source, workspace_revision=1,
                                   source_snapshot_at=timezone.now(), status="RUNNING")
        TallySyncRequest.objects.create(company=self.brand, connection=self.source, workspace_revision=1)
        other_order = Order.objects.create(customer=self.customer, dataset=self.dataset, status="DISPATCHED")
        DispatchInvoice.objects.create(
            customer=self.customer, dataset=self.dataset, original_order=other_order, dispatch_order=other_order,
            invoice_number="SYNTHETIC-UNAPPROVED", sequence=1, dispatched_at=timezone.now(),
        )
        with self.assertRaises(ValidationError) as blocked:
            self.authorize()
        self.assertTrue({"UNRESOLVED_INVOICE_JOB", "UNKNOWN_VOUCHER_OUTCOME", "OPTIONAL_VOUCHER_REVIEW",
                         "UNRESOLVED_LEDGER_JOB", "ACTIVE_MASTER_SYNC", "OPEN_MASTER_SYNC_REQUEST",
                         "UNAPPROVED_INVOICE"} <= set(blocked.exception.messages))
        self.assertEqual(TallyInvoiceSyncJob.objects.get(pk=job.pk).status, "NEEDS_REVIEW")
        self.brand.refresh_from_db()
        self.assertIsNone(self.brand.commercial_pause_id)

    def test_unsettled_report_can_complete_before_pause_through_existing_claim_protection(self):
        grant = self.authorize()
        job = self.invoice_job(status="CLAIMED", claimed_by=str(self.connector.identifier), attempt_count=2,
                               claim_expires_at=timezone.now() + timedelta(minutes=5))
        with self.assertRaisesMessage(ValidationError, "UNRESOLVED_INVOICE_JOB"):
            self.pause(grant)
        client = self.connector_api()
        path = f"/api/tally/connector/invoice-sync/{job.pk}/report/"
        stale = client.post(path, {"status": "VALIDATION_ONLY"}, format="json",
                            HTTP_X_TALLY_CLAIM_ATTEMPT="1", **self.initial_headers)
        self.assertEqual(stale.status_code, 400, stale.data)
        report = client.post(path, {"status": "VALIDATION_ONLY"}, format="json",
                             HTTP_X_TALLY_CLAIM_ATTEMPT="2", **self.initial_headers)
        self.assertEqual(report.status_code, 200, report.data)
        with self.assertRaisesMessage(ValidationError, "stale"):
            self.pause(grant)
        grant = self.authorize()
        self.pause(grant)
        replay = client.post(path, {"status": "VALIDATION_ONLY"}, format="json",
                             HTTP_X_TALLY_CLAIM_ATTEMPT="2", **self.initial_headers)
        self.assertEqual(replay.status_code, 409)
        self.assertEqual(TallyInvoiceSyncJob.objects.get(pk=job.pk).status, "VALIDATION_ONLY")
        self.retire(grant)

    def test_all_failures_roll_back_and_explicit_cancellation_does_not_advance_revision(self):
        grant = self.authorize()
        operation_id = self.pause(grant)
        real_update = QuerySet.update

        def reject_archive(query, **fields):
            if query.model is CommercialDataset and fields.get("status") == "ARCHIVED":
                raise RuntimeError("synthetic fault")
            return real_update(query, **fields)

        failures = [
            patch.object(TallyAgent, "revoke", side_effect=RuntimeError("synthetic fault")),
            patch.object(QuerySet, "update", reject_archive),
            patch.object(Brand, "refresh_from_db", side_effect=RuntimeError("synthetic fault")),
            patch.object(TallyManagementAudit.objects, "create", side_effect=RuntimeError("synthetic fault")),
        ]
        for fault in failures:
            with fault, self.assertRaisesMessage(RuntimeError, "synthetic fault"):
                self.retire(grant)
            self.source.refresh_from_db()
            self.connector.refresh_from_db()
            self.dataset.refresh_from_db()
            self.brand.refresh_from_db()
            self.assertIsNone(self.source.retired_at)
            self.assertTrue(self.connector.check_token(self.token))
            self.assertEqual(self.dataset.status, "ACTIVE")
            self.assertEqual((self.brand.commercial_pause_id, self.brand.workspace_revision), (operation_id, 1))
            self.assertFalse(TallyManagementAudit.objects.filter(company=self.brand, action=RETIRED).exists())
        cancel_disconnection(authorization=grant, actor_id=self.admin.pk)
        with self.assertRaisesMessage(ValidationError, "closed"):
            self.pause(grant)
        self.brand.refresh_from_db()
        self.assertEqual((self.brand.commercial_pause_id, self.brand.workspace_revision), (None, 1))
        self.disconnect()

    def test_preparation_verifies_guid_and_keeps_staging_out_of_operational_routes(self):
        retirement = self.disconnect()
        archived_guid = self.dataset.verified_tally_company_guid
        archive_grant = self.preparation(retirement, proposed_guid=archived_guid, name="Renamed books")
        archive_enrollment = self.enroll(archive_grant)
        self.assertNotEqual(archive_enrollment["destination_connection_id"], self.source.pk)
        self.assertNotIn("connector_token", self.enroll(archive_grant))
        with self.assertRaisesMessage(ValidationError, "MISSING_TRUSTED_EVIDENCE"):
            self.finish(archive_grant)
        archived = self.post_observation(archive_enrollment, archived_guid, "Renamed books")
        self.assertEqual(archived.status_code, 201, archived.data)
        result = self.finish(archive_grant)
        self.assertEqual((result["destination_dataset_id"], result["outcome"]), (self.dataset.pk, "ARCHIVED"))
        self.assertEqual(self.finish(archive_grant), result)

        new_guid = uuid4()
        new_grant = self.preparation(retirement, proposed_guid=new_guid)
        new_enrollment = self.enroll(new_grant)
        mismatch = self.post_observation(new_enrollment, archived_guid, "Shared company label")
        self.assertEqual(mismatch.status_code, 201, mismatch.data)
        with self.assertRaisesMessage(ValidationError, "CONFLICTING_IDENTITY_EVIDENCE"):
            self.finish(new_grant)
        retry_grant = self.preparation(retirement, proposed_guid=new_guid)
        retry = self.enroll(retry_grant)
        self.assertEqual(retry["destination_connection_id"], new_enrollment["destination_connection_id"])
        verified = self.post_observation({**retry, "connector_token": new_enrollment["connector_token"]},
                                         new_guid, "Shared company label")
        self.assertEqual(verified.status_code, 201, verified.data)
        prepared = self.finish(retry_grant)
        self.assertNotEqual(prepared["destination_dataset_id"], self.dataset.pk)
        technical = TallyCompanyConnection.objects.get(pk=prepared["destination_connection_id"])
        self.assertEqual(technical.dataset_id, prepared["destination_dataset_id"])
        group = TallyLedgerGroup.objects.create(company=self.brand, connection=technical, external_id="staged", name="Staged")
        TallyLedger.objects.create(company=self.brand, connection=technical, external_id="staged",
                                  name=self.customer.name, parent_group=group)
        TallyStockMaster.objects.create(company=self.brand, connection=technical, external_id="item", name="Staged stock")
        TallyVoucherType.objects.create(company=self.brand, connection=technical, external_id="type", name="Staged voucher type")
        TallyGstRegistration.objects.create(company=self.brand, connection=technical, external_id="gst", name="Staged GST")
        claim = self.connector_api(new_enrollment["connector_token"]).get(
            "/api/tally/connector/invoice-sync/", {}, **headers(self.brand),
        )
        self.assertEqual(claim.status_code, 401)
        self.assertEqual(self.admin_api().get("/api/tally/ledgers/").data["results"], [])
        self.assertEqual(Customer.objects.filter(company=self.brand, name=self.customer.name).count(), 1)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyCompanyConnection.objects.create(company=self.brand, external_id=str(new_guid))
        standalone = self.enroll(self.preparation(retirement, mode="STANDALONE", name="Standalone plan"))
        self.assertTrue(CommercialDataset.objects.filter(pk=standalone["destination_dataset_id"],
                                                         mode="STANDALONE", status="PREPARING").exists())
        self.assertFalse(CommercialDataset.objects.filter(brand=self.brand, status="ACTIVE").exists())
        self.assertEqual(operating_context(self.brand.pk).revision, 2)

    def race(self, first, second, *, timeout=30):
        """Hold the first transaction until the independent Brand writer reaches its lock."""
        held = Event()
        waiting = Event()
        release = Event()

        def hold_first():
            close_old_connections()
            try:
                with transaction.atomic():
                    result = first()
                    held.set()
                    if not release.wait(timeout):
                        raise TimeoutError("The second lifecycle session never reached its lock.")
                return result
            finally:
                close_old_connections()

        def start_second():
            close_old_connections()

            def trace(execute, sql, params, many, context):
                if "business_brand" in sql and ("FOR UPDATE" in sql or "FOR SHARE" in sql):
                    waiting.set()
                return execute(sql, params, many, context)

            try:
                with connection.execute_wrapper(trace):
                    return second()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as workers:
            initial = workers.submit(hold_first)
            try:
                if not held.wait(timeout):
                    initial.result(timeout=15)
                contender = workers.submit(start_second)
                self.assertTrue(waiting.wait(timeout))
                self.assertFalse(contender.done())
            finally:
                release.set()
            return initial.result(timeout=timeout), contender.result(timeout=timeout)

    def test_new_order_waits_for_pause_unrelated_tenant_keeps_writing(self):
        grant = self.authorize()
        other = Brand.objects.create(name="Unaffected tenant")
        other_admin = user(other, "working-admin")

        def place_order():
            return self.admin_api().post("/api/orders/", {"customer": self.customer.pk}, format="json", **self.initial_headers)

        _, response = self.race(lambda: self.pause(grant), place_order)
        self.assertEqual(response.status_code, 409, response.data)
        other_result = self.admin_api(other_admin).post("/api/customers/", {"name": "Allowed"}, format="json")
        self.assertEqual(other_result.status_code, 201, other_result.data)
        self.assertEqual(Order.objects.filter(customer=self.customer).count(), 1)
        self.retire(grant)

    def test_concurrent_retirement_replays_and_preparation_reuses_connection(self):
        grant = self.authorize()
        self.pause(grant)
        first, second = self.race(lambda: self.retire(grant), lambda: self.retire(grant))
        self.assertEqual(first, second)
        proposed_guid = uuid4()
        one = self.preparation(first, proposed_guid=proposed_guid)
        two = self.preparation(first, proposed_guid=proposed_guid)
        first_enrolled, second_enrolled = self.race(lambda: self.enroll(one), lambda: self.enroll(two))
        self.assertEqual(first_enrolled["destination_connection_id"], second_enrolled["destination_connection_id"])
        self.assertNotIn("connector_token", second_enrolled)
        for enrolled in (first_enrolled, second_enrolled):
            result = self.post_observation({**enrolled, "connector_token": first_enrolled["connector_token"]},
                                           proposed_guid, "Shared company label")
            self.assertEqual(result.status_code, 201, result.data)
        first_result, second_result = self.race(lambda: self.finish(one), lambda: self.finish(two))
        self.assertEqual(first_result["destination_dataset_id"], second_result["destination_dataset_id"])
        self.assertEqual(CommercialDataset.objects.filter(brand=self.brand, verified_tally_company_guid=proposed_guid).count(), 1)
        self.assertEqual(TallyManagementAudit.objects.filter(company=self.brand, action=PREPARED).count(), 2)

    def test_order_rechecks_workspace_after_conflicting_retirement(self):
        from .contention_rehearsal import commit_while_held

        grant = self.authorize()
        self.pause(grant)
        before = list(Order.objects.filter(customer=self.customer).values_list("pk", flat=True))
        _, rejected = commit_while_held("stale commercial order and company retirement",
            lambda: self.retire(grant),
            lambda: self.admin_api().post("/api/orders/", {"customer": self.customer.pk},
                                         format="json", **self.initial_headers), conflict=True)
        self.assertEqual(rejected.status_code, 409, rejected.data)
        self.assertEqual(list(Order.objects.filter(customer=self.customer).values_list("pk", flat=True)), before)

    def test_claim_master_request_and_registration_cannot_cross_retirement_lock(self):
        self.connector.set_registration_key("another-synthetic-secret")
        self.connector.save(update_fields=["registration_key_hash"])
        grant = self.authorize()
        self.pause(grant)

        contenders = [
            lambda: self.connector_api().get("/api/tally/connector/invoice-sync/", {}, **self.initial_headers),
            lambda: self.admin_api().post("/api/tally/sync-requests/", {"connection": self.source.pk},
                                          format="json", **self.initial_headers),
            lambda: APIClient().post("/api/tally/agents/register/", {
                "agent_identifier": str(self.connector.identifier), "registration_key": "another-synthetic-secret",
                "tally_company_identifier": self.source.external_id,
            }, format="json", REMOTE_ADDR="192.0.2.92"),
        ]

        # Run all three waiting contenders against one commit. Authentication
        # runs before the Brand lock, so they must recheck after it is released.
        stage = Event()
        release = Event()
        waiting = [Event() for _ in contenders]

        def lifecycle_commit():
            close_old_connections()
            try:
                with transaction.atomic():
                    result = self.retire(grant)
                    stage.set()
                    if not release.wait(20):
                        raise TimeoutError("The retirement test did not release its waiting requests.")
                return result
            finally:
                close_old_connections()

        def request(index, action):
            close_old_connections()

            def trace(execute, sql, params, many, context):
                # Agent authentication touches its last-seen field before the
                # Brand lock, and can itself wait on the retired credential.
                if ("business_brand" in sql and "FOR UPDATE" in sql) or ("UPDATE" in sql and "last_seen_at" in sql):
                    waiting[index].set()
                return execute(sql, params, many, context)

            try:
                with connection.execute_wrapper(trace):
                    return action()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=4) as workers:
            retired = workers.submit(lifecycle_commit)
            try:
                if not stage.wait(10):
                    retired.result(timeout=5)
                requests = [workers.submit(request, index, action) for index, action in enumerate(contenders)]
                self.assertTrue(all(event.wait(4) for event in waiting))
            finally:
                release.set()
            self.assertEqual(retired.result(timeout=10)["workspace_revision"], 2)
            responses = [pending.result(timeout=10) for pending in requests]
        for response in responses:
            self.assertIn(response.status_code, (400, 401, 403, 404, 409), response.data)
        self.assertFalse(TallySyncRequest.objects.filter(company=self.brand).exists())
