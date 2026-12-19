import json
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.business.datasets import advance_workspace_revision
from apps.business.historical_ownership import canonical_digest
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariantSize
from apps.orders.models import Order

from . import test_activation as fixtures
from .activation import authorize_activation
from .models import TallyCompanyConnection, TallyLedger, TallyLedgerSyncJob
from .services import (
    apply_verified_ledger_readback, enqueue_ledger_sync_job, finalize_sync, ledger_snapshot_digest, start_sync, upload_ledgers,
)
from .switching_readiness import switching_readiness


class LedgerReadbackTests(fixtures.ActivationFixture):
    def setUp(self):
        super().setUp()
        self.first.accounting_config = {"ledger_group": self.group.name}
        self.first.save(update_fields=["accounting_config"])

    def create_buyer(self, name="Synthetic ledger buyer"):
        response = self.admin_api().post("/api/customers/", {"name": name, "agent": self.agent.pk},
                                         format="json", **headers(self.brand))
        self.assertEqual(response.status_code, 201, response.data)
        return Customer.objects.get(pk=response.data["id"])

    def admin_action(self, path, body=None):
        return self.admin_api().post(f"/api/tally/ledger-sync/{path}", body or {}, format="json", **headers(self.brand))

    def claim(self, token=None):
        response = self.connector_api(token).get("/api/tally/connector/ledger-sync/",
            {"tally_company_identifier": self.first.external_id}, **headers(self.brand))
        self.assertEqual(response.status_code, 200, response.data)
        return response.data["job"]

    def report(self, job, state, **extra):
        return self.connector_api().post(f"/api/tally/connector/ledger-sync/{job.pk}/report/",
            {"status": state, **extra}, format="json", HTTP_X_TALLY_CLAIM_ATTEMPT=str(job.attempt_count), **headers(self.brand))

    def approved_job(self, customer=None):
        customer = customer or self.create_buyer()
        job = customer.tally_ledger_jobs.get()
        response = self.admin_action(f"{job.pk}/approve/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(self.claim()["id"], job.pk)
        job.refresh_from_db()
        return job

    def evidence(self, job):
        return {**job.ledger_snapshot, "job_id": job.pk, "claim_attempt": job.attempt_count,
                "ledger_guid": str(uuid4()), "import_master_id": 55, "ledger_master_id": 55}

    def test_ledger_readback_accepts_only_bound_native_ledger_and_group_identities(self):
        self.first.refresh_from_db()
        self.group.external_id = f"{self.first.dataset_observed_guid}-00000010"
        self.group.save(update_fields=["external_id"])
        job = self.approved_job()
        self.assertEqual(job.ledger_snapshot["group_guid"], self.group.external_id)
        self.assertEqual(job.ledger_snapshot["company_guid"], str(self.first.dataset_observed_guid))
        buyer_id = job.customer_id
        self.assertEqual(self.report(job, "SYNCED").status_code, 400)
        evidence = self.evidence(job)
        with self.assertRaises(ValidationError):
            apply_verified_ledger_readback(job_id=job.pk, connector=self.first.agent, evidence={
                **evidence, "ledger_guid": f"{uuid4()}-00000037",
            })
        evidence["ledger_guid"] = f"{self.first.dataset_observed_guid}-00000037"
        verified = apply_verified_ledger_readback(job_id=job.pk, connector=self.first.agent, evidence=evidence)
        replay = apply_verified_ledger_readback(job_id=job.pk, connector=self.first.agent, evidence=evidence)
        self.assertEqual((verified.status, replay.ledger_id), ("SYNCED_VERIFIED", verified.ledger_id))
        buyer = Customer.objects.get(pk=buyer_id)
        self.assertEqual((buyer.tally_ledger_id, buyer.tally_ledger.customer_id), (verified.ledger_id, buyer_id))
        self.assertEqual(buyer.tally_ledger.external_id, evidence["ledger_guid"])

        self.group.external_id = f"{uuid4()}-00000010"
        self.group.save(update_fields=["external_id"])
        held = self.create_buyer("Foreign group identity buyer").tally_ledger_jobs.get()
        self.assertEqual(held.status, "VALIDATION_REQUIRED")
        self.assertIn("verified_ledger_group", held.error_message)
        self.assertIsNone(self.claim())

    def test_customer_and_intent_atomicity_and_concurrent_enqueue(self):
        with patch("apps.tally.services.TallyLedgerSyncAction.objects.create", side_effect=RuntimeError("Synthetic failure")):
            response = self.admin_api().post("/api/customers/", {"name": "Rollback buyer"},
                                             format="json", **headers(self.brand))
        self.assertEqual(response.status_code, 500, response.data)
        self.assertFalse(Customer.objects.filter(company=self.brand, name="Rollback buyer").exists())
        self.assertFalse(TallyLedgerSyncJob.objects.filter(company=self.brand, customer_name="Rollback buyer").exists())
        # Seed one local identity without an intent to race the two real enqueue transactions.
        customer = Customer.objects.create(company=self.brand, dataset=self.a, name="Concurrent buyer")
        def submit():
            return enqueue_ledger_sync_job(customer, self.admin).pk
        first, second = self.race(submit, submit)
        self.assertEqual(first, second)
        self.assertEqual(customer.tally_ledger_jobs.count(), 1)

    def test_pending_customer_stays_orderable_and_packs_without_a_ledger(self):
        with patch("apps.tally.services.operational_connections", return_value=TallyCompanyConnection.objects.none()):
            customer = self.create_buyer()
        self.assertEqual((customer.source, customer.import_status), ("LEGACY", "REVIEW"))
        self.assertFalse(customer.tally_ledger_jobs.exists())
        create = self.admin_api().post("/api/orders/", {"customer": customer.pk, "agent": self.agent.pk},
                                       format="json", **headers(self.brand))
        self.assertEqual(create.status_code, 201, create.data)
        order = Order.objects.get(pk=create.data["id"])
        Item.objects.filter(pk=self.variant.item_id).update(type="gents")
        ItemVariantSize.objects.create(item_variant=self.variant, size="M,L,XL", stock=2)
        added = self.admin_api().post(f"/api/orders/{order.pk}/add-item/",
            {"qr_code": str(self.variant.qr_code), "size_group": "M,L,XL", "quantity": 1},
            format="json", **headers(self.brand))
        self.assertEqual(added.status_code, 201, added.data)
        placed = self.admin_api().post(f"/api/orders/{order.pk}/place-order/", {}, format="json", **headers(self.brand))
        self.assertEqual(placed.status_code, 200, placed.data)
        line = order.items.get()
        packed_line = self.admin_api().patch(f"/api/orders/order-items/{line.pk}/", {"packed_quantity": 3},
                                            format="json", **headers(self.brand))
        self.assertEqual(packed_line.status_code, 200, packed_line.data)
        packed = self.admin_api().patch(f"/api/orders/{order.pk}/", {"status": "PACKED"},
                                       format="json", **headers(self.brand))
        self.assertEqual(packed.status_code, 200, packed.data)
        self.assertEqual(packed.data["status"], "PACKED")
        self.assertIsNone(customer.tally_ledger_id)
        self.assertEqual(self.admin_action("", {"customer": customer.pk}).status_code, 200)
        job = self.approved_job(customer)
        evidence = self.evidence(job)
        frozen_invoice = canonical_digest(self.invoice.approved_tally_snapshot)
        linked = apply_verified_ledger_readback(job_id=job.pk, connector=self.first.agent, evidence=evidence)
        self.assertEqual(linked.status, "SYNCED_VERIFIED")
        self.assertEqual(Order.objects.get(pk=order.pk).customer_id, customer.pk)
        self.assertEqual(type(self.invoice).objects.get(pk=self.invoice.pk).approved_tally_snapshot,
                         self.invoice.approved_tally_snapshot)
        stock = ItemVariantSize.objects.get(item_variant=self.variant, size="M,L,XL").stock
        print("PHASE5C_EVIDENCE " + json.dumps({"synthetic": True, "customer_id": customer.pk,
            "order_id": order.pk, "order_customer_id": order.customer_id, "job_id": job.pk,
            "snapshot_sha256": ledger_snapshot_digest(job.ledger_snapshot), "ledger_guid": linked.tally_ledger_identifier,
            "verified_master_id": evidence["ledger_master_id"], "stock_before_association": 1, "stock_after_association": stock,
            "historical_invoice_sha256": frozen_invoice}, sort_keys=True))

    def test_bulk_and_agent_creation_reuse_transaction_and_duplicate_name_rules(self):
        agent = self.admin_api(self.agent.user)
        created = agent.post("/api/customers/", {"name": "Agent ledger fixture"}, format="json", **headers(self.brand))
        self.assertEqual(created.status_code, 201, created.data)
        customer = Customer.objects.get(pk=created.data["id"])
        self.assertEqual(customer.agent_id, self.agent.pk)
        self.assertEqual(customer.tally_ledger_jobs.get().operation, "CREATE")
        rows = {"customers": [{"name": "Synthetic bulk buyer", "agent": self.agent.user.username}]}
        route = "/api/customers/bulk-import/"
        with patch("apps.tally.services.TallyLedgerSyncAction.objects.create", side_effect=RuntimeError("Synthetic audit error")):
            failure = self.admin_api().post(route, rows, format="json", **headers(self.brand))
        self.assertEqual(failure.status_code, 500)
        self.assertFalse(Customer.objects.filter(name="Synthetic bulk buyer").exists())
        self.assertEqual(self.admin_api().post(route, rows, format="json", **headers(self.brand)).status_code, 201)
        self.assertEqual(self.admin_api().post(route, rows, format="json", **headers(self.brand)).status_code, 207)
        self.assertEqual(Customer.objects.get(name="Synthetic bulk buyer").tally_ledger_jobs.count(), 1)

    def test_exact_held_report_replay_and_conflicting_digest(self):
        job = self.approved_job()
        digest = ledger_snapshot_digest(job.ledger_snapshot)
        self.assertEqual(self.report(job, "VALIDATION_ONLY", snapshot_sha256="a" * 64).status_code, 400)
        self.assertEqual(self.report(job, "VALIDATION_ONLY", snapshot_sha256=digest).status_code, 200)
        self.assertEqual(self.report(job, "VALIDATION_ONLY", snapshot_sha256=digest).status_code, 200)
        self.assertEqual(self.report(job, "VALIDATION_ONLY", snapshot_sha256=digest, tally_ledger_identifier=str(uuid4())).status_code, 400)
        self.assertEqual(job.actions.filter(action="CONNECTOR_RESULT").count(), 1)
        self.assertIsNone(job.customer.tally_ledger_id)

    def test_inbound_publication_and_verified_report_share_identity_and_preserve_contact(self):
        job = self.approved_job()
        customer = job.customer
        evidence = self.evidence(job)
        connector = self.first.agent
        url = f"/api/customers/{customer.pk}/"
        self.assertEqual(self.admin_api().patch(url, {"contact": "5550101"}, format="json", **headers(self.brand)).status_code, 200)

        def capture(address):
            run, _ = start_sync(self.first, connector, {"tally_company_identifier": self.first.external_id,
                "source_snapshot_at": timezone.now(), "expected_batches": 1, "total_ledger_count": 1})
            upload_ledgers(run, 0, [{"external_id": evidence["ledger_guid"], "name": customer.name,
                "group_external_id": self.group_id, "signed_closing_balance": 0, "country": customer.country,
                "address": address, "contact": "5550999", "mobile": "5550999"}])
            return run

        run = capture("")
        finalized, verified = self.race(lambda: finalize_sync(run),
            lambda: apply_verified_ledger_readback(job_id=job.pk, connector=connector, evidence=evidence))
        self.assertEqual(finalized.status, "COMPLETED")
        self.assertEqual(verified.ledger.customer_id, customer.pk)
        self.assertEqual(Customer.objects.filter(dataset=self.a, name=customer.name).count(), 1)
        self.assertEqual(self.admin_api().patch(url, {"address": "Manual overwrite"}, format="json",
                                               **headers(self.brand)).status_code, 400)
        self.assertEqual(finalize_sync(capture("Conflicting provider address")).status, "COMPLETED")
        detail = self.admin_api().get(url).data
        self.assertEqual((detail["contact"], detail["address"], detail["import_status"]), ("5550101", "", "REVIEW"))
        self.assertIn("address", detail["ledger_accounting_conflicts"])
        self.assertFalse(detail["ledger_sync_eligible"])

    def test_stale_snapshot_requires_fresh_approval_without_rewriting_history(self):
        customer = self.create_buyer()
        original = customer.tally_ledger_jobs.get()
        Customer.objects.filter(pk=customer.pk).update(address="Revised address before approval")
        response = self.admin_action(f"{original.pk}/approve/")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("stale_ledger_snapshot", str(response.data))
        replacement = self.admin_action("", {"customer": customer.pk})
        self.assertEqual(replacement.status_code, 200, replacement.data)
        self.assertNotEqual(replacement.data["id"], original.pk)
        self.assertEqual(self.admin_action(f"{replacement.data['id']}/approve/").status_code, 200)
        Customer.objects.filter(pk=customer.pk).update(address="Revised before claim")
        self.assertIsNone(self.claim())
        retained = TallyLedgerSyncJob.objects.get(pk=replacement.data["id"])
        self.assertEqual(retained.error_code, "STALE_SNAPSHOT")
        self.assertEqual(retained.ledger_snapshot["address"], "Revised address before approval")
        original.refresh_from_db()
        self.assertEqual(original.ledger_snapshot["address"], "")

    def test_claim_pins_snapshot_and_unknown_outcome_never_requeues(self):
        job = self.approved_job()
        url = f"/api/customers/{job.customer_id}/"
        denied = self.admin_api().patch(url, {"address": "A material edit"}, format="json", **headers(self.brand))
        self.assertEqual(denied.status_code, 400, denied.data)
        contact = self.admin_api().patch(url, {"contact": "5550100"}, format="json", **headers(self.brand))
        self.assertEqual(contact.status_code, 200, contact.data)
        self.assertEqual(self.report(job, "SYNCED").status_code, 400)
        self.assertEqual(self.report(job, "VALIDATION_ONLY", operation="UPDATE").status_code, 400)
        TallyLedgerSyncJob.objects.filter(pk=job.pk).update(claim_expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.report(job, "NEEDS_REVIEW").status_code, 400)
        self.assertIsNone(self.claim())
        job.refresh_from_db()
        self.assertEqual(job.status, "UNKNOWN_OUTCOME")
        self.assertEqual(self.admin_action(f"{job.pk}/retry/").status_code, 400)
        for match in (True, False):
            self.assertEqual(self.admin_action(f"{job.pk}/reconcile/", {"matched": match, "tally_ledger_identifier": str(uuid4())}).status_code, 400)
        self.assertEqual(self.admin_action("", {"customer": job.customer_id}).data["id"], job.pk)
        self.assertIn("UNRESOLVED_LEDGER_JOB", {item["code"] for item in switching_readiness(
            actor_id=self.admin.pk, brand_id=self.brand.pk,
        )["operational"]})
        run, _ = start_sync(self.first, self.first.agent, {"tally_company_identifier": self.first.external_id,
            "source_snapshot_at": timezone.now(), "expected_batches": 1, "total_ledger_count": 1})
        possible_guid = str(uuid4())
        count = Customer.objects.filter(dataset=self.a).count()
        upload_ledgers(run, 0, [{"external_id": possible_guid, "name": job.customer_name,
                                "group_external_id": self.group_id, "signed_closing_balance": 0}])
        self.assertEqual(finalize_sync(run).status, "COMPLETED")
        self.assertEqual(Customer.objects.filter(dataset=self.a).count(), count)
        self.assertIsNone(TallyLedger.objects.get(connection=self.first, external_id=possible_guid).customer_id)
        self.assertFalse(job.customer.tally_ledger_id)
        self.assertEqual(job.customer.tally_ledger_jobs.count(), 1)
        TallyLedgerSyncJob.objects.filter(pk=job.pk).update(status="FAILED", error_code="OUTCOME_UNKNOWN")
        self.assertEqual(self.admin_action("", {"customer": job.customer_id}).data["id"], job.pk)
        self.assertEqual(self.admin_action(f"{job.pk}/retry/").status_code, 400)

    def test_create_only_routing_and_superseded_readback(self):
        customer = self.create_buyer()
        job = customer.tally_ledger_jobs.get()
        self.assertEqual(self.admin_action("", {"customer": customer.pk, "operation": "ALTER"}).status_code, 400)
        TallyLedgerSyncJob.objects.filter(pk=job.pk).update(operation="UPDATE")
        self.assertEqual(self.admin_action(f"{job.pk}/approve/").status_code, 400)
        TallyLedgerSyncJob.objects.filter(pk=job.pk).update(status="QUEUED", approved_at=timezone.now(), approved_by=self.admin)
        self.assertIsNone(self.claim())
        job.refresh_from_db()
        self.assertEqual(job.operation, "UPDATE")
        self.assertEqual(job.attempt_count, 0)
        another = self.approved_job(self.create_buyer("Another buyer"))
        connector = self.first.agent
        proof = self.evidence(another)
        for changes in ({"claim_attempt": 0}, {"company_guid": str(uuid4())}, {"connection_id": -1}, {"dataset_id": -1}, {"ledger_guid": ""}):
            with self.assertRaises(ValidationError):
                apply_verified_ledger_readback(job_id=another.pk, connector=connector, evidence={**proof, **changes})
        advance_workspace_revision(tenant=self.brand, expected_revision=1)
        with self.assertRaises(ValidationError):
            apply_verified_ledger_readback(job_id=another.pk, connector=connector, evidence=proof)

    def test_verified_readback_replays_and_inbound_publication_preserves_the_original_customer(self):
        job = self.approved_job()
        connector = self.first.agent
        customer = job.customer
        order = Order.objects.create(customer=customer, dataset=self.a, status="DISPATCHED")
        before_invoice = canonical_digest(self.invoice.approved_tally_snapshot)
        evidence = self.evidence(job)
        for change in ({"ledger_master_id": 99}, {"address": "Different"}, {"group_guid": str(uuid4())}):
            with self.assertRaises(ValidationError):
                apply_verified_ledger_readback(job_id=job.pk, connector=connector, evidence={**evidence, **change})
        other = Customer.objects.create(company=self.brand, dataset=self.a, name="Other retained buyer")
        duplicate = TallyLedger.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
            name=customer.name, customer=other)
        with self.assertRaises(ValidationError):
            apply_verified_ledger_readback(job_id=job.pk, connector=connector, evidence=evidence)
        duplicate.name = "Unrelated verified ledger"
        duplicate.customer = None
        duplicate.save(update_fields=["name", "customer"])

        with patch("apps.tally.services.TallyLedgerSyncAction.objects.create", side_effect=RuntimeError("Synthetic audit failure")):
            with self.assertRaises(RuntimeError):
                apply_verified_ledger_readback(job_id=job.pk, connector=connector, evidence=evidence)
        customer.refresh_from_db()
        job.refresh_from_db()
        self.assertIsNone(customer.tally_ledger_id)
        self.assertEqual(job.status, "CLAIMED")
        self.assertFalse(TallyLedger.objects.filter(connection=self.first, external_id=evidence["ledger_guid"]).exists())

        def apply():
            return apply_verified_ledger_readback(job_id=job.pk, connector=connector, evidence=evidence)

        linked, replay = self.race(apply, apply)
        self.assertEqual((linked.status, replay.ledger_id), ("SYNCED_VERIFIED", linked.ledger_id))
        self.assertEqual(job.actions.filter(action="VERIFIED_READBACK").count(), 1)
        customer.refresh_from_db()
        self.assertEqual((customer.tally_ledger_id, customer.tally_ledger.customer_id), (linked.ledger_id, customer.pk))
        self.assertIsNotNone(customer.tally_synced_at)
        before_count = Customer.objects.filter(company=self.brand, dataset=self.a).count()
        for _ in range(2):
            run, _ = start_sync(self.first, connector, {"tally_company_identifier": self.first.external_id,
                "source_snapshot_at": timezone.now(), "expected_batches": 1, "total_ledger_count": 1})
            upload_ledgers(run, 0, [{"external_id": f"{{{linked.tally_ledger_identifier.upper()}}}", "name": customer.name,
                                     "group_external_id": self.group_id.upper(), "is_customer": True,
                                     "signed_closing_balance": 0}])
            self.assertEqual(finalize_sync(run).status, "COMPLETED")
        self.assertEqual(Customer.objects.filter(company=self.brand, dataset=self.a).count(), before_count)
        self.assertEqual(Customer.objects.get(pk=customer.pk).tally_ledger_id, linked.ledger_id)
        self.assertEqual(Order.objects.get(pk=order.pk).customer_id, customer.pk)
        self.invoice.refresh_from_db()
        self.stock.refresh_from_db()
        self.assertEqual(canonical_digest(self.invoice.approved_tally_snapshot), before_invoice)
        self.assertEqual(self.stock.stock, 37)
        print("PHASE5B_EVIDENCE " + json.dumps({"synthetic": True, "workspace_revision": job.workspace_revision,
            "job_id": job.pk, "claim_attempt": job.attempt_count, "customer_id_before": job.customer_id,
            "customer_id_after": customer.pk, "order_id": order.pk, "order_customer_id": order.customer_id,
            "ledger_guid": linked.tally_ledger_identifier, "ledger_id": linked.ledger_id, "status": linked.status,
            "readback": {"import_master_id": 55, "ledger_master_id": 55, "matching_accounting_snapshot": True},
            "duplicate_candidate_rejected": True, "replayed_verified_reports": 1, "verification_audit_rows": 1,
            "approved_invoice_snapshot_sha256": before_invoice, "stock_after": self.stock.stock}, sort_keys=True))

        # Restore both known customer ledgers to the new technical generation; retain local assignment.
        Customer.objects.filter(pk=customer.pk).update(agent=None)
        retired = self.retire_current(self.first, 1)
        prepared, _, _ = self.prepare(retired, self.a.verified_tally_company_guid)
        projection = self.projection(prepared, restore=True)
        projection["ledgers"].append({"guid": linked.tally_ledger_identifier, "name": customer.name,
                                      "group_guid": self.group_id, "is_customer": True})
        result = self.activate(authorize_activation(**self.scope(prepared, projection)), projection, "RESTORE")
        customer.refresh_from_db()
        self.assertEqual(result["workspace_revision"], 3)
        self.assertIsNone(customer.agent_id)
        self.assertEqual(customer.tally_ledger.external_id, linked.tally_ledger_identifier)
        self.assertNotEqual(customer.tally_ledger_id, linked.ledger_id)
        self.assertEqual(TallyLedger.objects.get(pk=linked.ledger_id).customer_id, customer.pk)
