"""One disposable workflow through the same customer, order and accounting evidence."""

import json
import os
from copy import deepcopy
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
from unittest import mock, skipUnless
from uuid import uuid4

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.tally.catalogue_test_fixtures import size_chart, size_chart_key
from apps.agents.models import Agent, AgentItem
from apps.business.datasets import advance_workspace_revision, commercial_operation, operating_context
from apps.business.models import Brand, CommercialDataset
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.notification.models import DeviceToken
from apps.orders.models import DispatchInvoice, DispatchInvoiceAudit, Order, OrderLog
from apps.orders.utils import get_piece_count

from . import (
    test_activation as fixtures, test_financial_capture as finance, test_financial_reporting as reporting,
    test_fleet as fleet, test_incidents as incidents, test_ledger_readback as ledger,
    test_operating_modes as modes, test_voucher_history as vouchers,
)
from .incident_delivery import LEASE, claim_delivery, finish_delivery, prepare_send
from .incident_models import DiagnosticDelivery, DiagnosticIncident, DiagnosticNotice, DiagnosticWork
from .incident_notices import materialize_notice
from .incidents import consume_work, enqueue_work
from .invoice_rehearsal import (
    claim_optional_invoice, issue_optional_observation, observation_accounting, recheck_optional_invoice,
    report_optional_invoice,
)
from .models import (
    TallyAgentGroupAssignment, TallyConnectorApiKey, TallyLedger, TallyLedgerGroup, TallyManagementAudit,
    TallyStockDeductionAuthorization, TallyStockMaster, TallyStockMasterConfiguration, TallySyncRun,
    TallyVoucher, TallyVoucherType, TallyVoucherVersion,
)
from .services import apply_verified_ledger_readback, approve_dispatch_invoice, canonical_hash, finalize_sync
from .tasks import recover_diagnostic_incidents
from .test_scheduler_performance import profile


class CommercialWorkflowRehearsal:
    """Extend the existing readiness fixture without rediscovering its test cases."""

    claim = ledger.LedgerReadbackTests.claim
    admin_action = ledger.LedgerReadbackTests.admin_action
    request_ok = modes.OperatingModeTests.request_ok
    connector_post = finance.FinancialCaptureTests.connector_post
    endpoint = finance.FinancialCaptureTests.endpoint
    make_capture = finance.FinancialCaptureTests.make_capture
    row = finance.FinancialCaptureTests.row
    capture = vouchers.VoucherHistoryTests.capture
    start_history = vouchers.VoucherHistoryTests.start_history
    start_payload = vouchers.VoucherHistoryTests.start_payload
    batch = vouchers.VoucherHistoryTests.batch
    make_voucher = vouchers.VoucherHistoryTests.make_voucher
    allocation = vouchers.VoucherHistoryTests.allocation
    bill = vouchers.VoucherHistoryTests.bill
    complete = vouchers.VoucherHistoryTests.complete
    capture_balances = reporting.FinancialReportingTests.capture_balances

    def workflow_call(self, method, url, payload=None, *, actor=None, status=200):
        client = self.admin_api(actor)
        if payload is None:
            response = getattr(client, method)(url, **headers(self.brand))
        else:
            response = getattr(client, method)(url, payload, format="json", **headers(self.brand))
        self.assertEqual(response.status_code, status, response.data)
        return response.data

    def workflow_inbound(self, customer, ledger_job):
        connector = self.connector_api(self.token)
        group = TallyLedgerGroup.objects.create(
            company=self.brand, connection=self.first, external_id=str(uuid4()),
            name="Wholesale North", path="Sundry Debtors/Wholesale North",
            parent=self.group, parent_external_id=self.group_id, depth=1, last_seen_at=self.observed,
        )
        TallyAgentGroupAssignment.objects.create(company=self.brand, group=group, agent=self.agent)
        imported_guid = str(uuid4())

        def post(path, payload, status=200):
            response = connector.post(path, payload, format="json", **headers(self.brand))
            self.assertEqual(response.status_code, status, response.data)
            return response.data

        observed_ledgers = TallyLedger.objects.filter(connection=self.first).exclude(pk=ledger_job.ledger_id)
        rows = [
            {"external_id": row.external_id, "name": row.name, "group_external_id": row.parent_group.external_id,
             "signed_closing_balance": "0", "is_customer": row.is_customer}
            for row in observed_ledgers.select_related("parent_group")
        ] + [
            {"external_id": str(ledger_job.tally_ledger_identifier), "name": customer.name,
             "group_external_id": self.group_id, "signed_closing_balance": "0", "contact": "5550999",
             "gst_registration_type": customer.gst_registration_type, "state": customer.state,
             "country": customer.country, "is_customer": True},
            {"external_id": imported_guid, "name": "Imported wholesale buyer",
             "group_external_id": group.external_id, "signed_closing_balance": "0", "is_customer": True},
        ]
        started = post("/api/tally/sync/start/", {
            "tally_company_identifier": self.first.external_id,
            "source_snapshot_at": timezone.now().isoformat(),
            "expected_batches": 1,
            "total_ledger_count": len(rows),
        }, 201)
        path = f"/api/tally/sync/{started['sync_id']}/"
        post(path + "groups/", {"groups": list(TallyLedgerGroup.objects.filter(connection=self.first)
            .values("external_id", "name", "path", "parent_external_id", "depth"))})
        post(path + "master-extraction/", {
            "units": [{"external_id": str(uuid4()), "name": "pcs", "decimal_places": 0}],
            "voucher_types": list(TallyVoucherType.objects.filter(connection=self.first)
                .values("external_id", "name", "numbering_method", "is_inventory_voucher")),
        })
        post(path + "stock-masters/", {"stock_masters": list(TallyStockMaster.objects.filter(connection=self.first)
            .values("external_id", "guid", "name", "unit", "hsn"))})
        post(path + "ledgers/", {"batch_index": 0, "ledgers": rows})
        packed = self.order.items.get(packed_quantity__gt=0)

        def dispatch_readiness():
            with commercial_operation(self.brand.pk) as scope:
                return self.readiness({packed.pk: 1}, context=scope)

        (_, publication), (ready, readiness) = self.race(
            lambda: profile(lambda: post(path + "finalize/", {})), lambda: profile(dispatch_readiness),
        )
        self.assertTrue(ready["ready"], ready["blocking"])
        self.assertEqual(ready["master_sync_run_id"], TallySyncRun.objects.get(sync_id=started["sync_id"]).pk)
        customer.refresh_from_db()
        imported = Customer.objects.get(tally_ledger__external_id=imported_guid, dataset=self.a)
        self.assertEqual((customer.contact, customer.tally_ledger_id), ("5550101", ledger_job.ledger_id))
        self.assertEqual((imported.source, imported.agent_id), ("TALLY", self.agent.pk))
        self.assertEqual(Customer.objects.filter(dataset=self.a, name=customer.name).count(), 1)
        return imported, group, {"id": started["sync_id"], "publication": publication, "readiness": readiness}

    def workflow_pack(self, order, *, full):
        for line in order.items.order_by("pk"):
            self.workflow_call("patch", f"/api/orders/order-items/{line.pk}/", {
                "packed_quantity": (line.quantity if full else 1) * get_piece_count(line.size_group, line.item_type),
            })
            if not full:
                return
        self.workflow_call("patch", f"/api/orders/{order.pk}/", {"status": "PACKED"})

    def workflow_stock(self, variants):
        rows = ItemVariantSize.objects.filter(item_variant__in=variants).order_by("pk")
        return [
            {"size_id": row.pk, "variant_id": row.item_variant_id, "size": row.size,
             "available_sets": row.stock, "price": str(row.item_variant.item.price)}
            for row in rows.select_related("item_variant__item")
        ]

    def workflow_optional(self, invoice, installation):
        connector = self.first.agent
        job = invoice.tally_sync_jobs.get()
        creation = claim_optional_invoice(job_id=job.pk, connector=connector, installation_id=installation)
        recheck_optional_invoice(job_id=job.pk, connector=connector, scope=creation["scope"])
        project = Path(__file__).resolve().parents[3] / "tally-agent/tests/StockFlowTallyAgent.Tests/StockFlowTallyAgent.Tests.csproj"
        with TemporaryDirectory(prefix="stockflow-phase12b-") as directory:
            root = Path(directory)
            paths = {key: root / filename for key, filename in {
                "7B_CLAIM": "claim.json", "7B_REPORT": "creation.json", "7C_PROVIDER": "provider.xml",
                "7C_TICKET": "ticket.json", "7C_OBSERVATION": "observation.json",
            }.items()}
            env = {**os.environ, "STOCKFLOW_RUN_LOCAL_TALLY_READONLY": "0",
                   **{f"STOCKFLOW_PHASE{key}_PATH": str(path) for key, path in paths.items()}}

            def windows(test):
                result = subprocess.run(
                    ["dotnet", "test", str(project), "--no-build", "--verbosity", "quiet",
                     "--filter", f"FullyQualifiedName~OptionalInvoiceRecoveryTests.{test}"],
                    env=env, capture_output=True, text=True, timeout=90, check=False,
                )
                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)

            paths["7B_CLAIM"].write_text(json.dumps(creation), encoding="utf-8")
            windows("ActualBackendContractRoundTrip")
            report = json.loads(paths["7B_REPORT"].read_text(encoding="utf-8"))
            recorded = report_optional_invoice(job_id=job.pk, connector=connector, report=report)
            self.assertEqual(recorded.status, "OPTIONAL_PENDING")
            self.assertEqual(recorded.tally_voucher_number, "MOCK-52")
            conflicting = deepcopy(report)
            conflicting["readback"]["voucher_guid"] = str(uuid4())
            with self.assertRaisesMessage(ValidationError, "lease expired"):
                report_optional_invoice(job_id=job.pk, connector=connector, report=conflicting)
            replay = report_optional_invoice(job_id=job.pk, connector=connector, report=report)
            self.assertEqual(recorded.reconciliation_details, replay.reconciliation_details)
            ticket = issue_optional_observation(job_id=job.pk, connector=connector, installation_id=installation)
            paths["7C_TICKET"].write_text(json.dumps(ticket), encoding="utf-8")
            windows("ActualBackendObservationRoundTrip")
            results = json.loads(paths["7C_OBSERVATION"].read_text(encoding="utf-8"))
        regular = results.pop("reports")["regular"]
        observed = self._phase7c_apply(recorded, regular)
        self.assertEqual(self._phase7c_apply(recorded, regular), observed)
        self.assertEqual(observed["outcome"], "REGULAR_VERIFIED")
        recorded.refresh_from_db()
        self.assertEqual(recorded.tally_voucher_identifier, report["readback"]["voucher_guid"])
        self.assertEqual(recorded.reconciliation_details["creation_receipt"], report["receipt"])
        self.assertEqual(recorded.reconciliation_details["creation_readback"], report["readback"])
        self.assertEqual(recorded.actions.filter(action="SYNTHETIC_OPTIONAL_READBACK").count(), 1)
        self.assertEqual([results[key] for key in ("additional_create_requests", "alter_requests", "delete_requests")], [0, 0, 0])
        return recorded, {
            "claim_sha256": canonical_hash(creation["scope"]), "report_sha256": canonical_hash(report),
            "receipt": report["receipt"], "readback": report["readback"],
            "same_voucher_regular": regular["capture"]["candidates"][0],
            "projection_id": recorded.reconciliation_details["voucher_id"],
            "lost_ack_exact_replay": True, "conflicting_identity_rejected": True, "windows_mock": results,
        }

    def workflow_finance(self, job, customer, imported):
        projection = TallyVoucher.objects.get(pk=job.reconciliation_details["voucher_id"])
        protected = deepcopy(job.reconciliation_details)
        self.as_of = timezone.now() - timedelta(minutes=10)
        if hasattr(self, "incremental_empty_financial"):
            self.as_of = max(self.as_of, self.incremental_empty_financial.publication.source_snapshot_at)
        self.accounting_date = projection.voucher_date
        self.company = self.first.external_id
        self.master = 200
        self.ledger = job.ledger
        self.counter = self.imported_ledger("Counterparty for financial fixture", "Sales Accounts")
        day = projection.voucher_date.isoformat()
        self.capture_balances([self.row("680.00"), self.row("0.00", "ZERO", "USD", ledger=imported.tally_ledger)])
        self.capture_balances([self.row("700.00", opening_balance="120.00")], "LEDGER_BALANCE")
        bill = {**self.bill("Integrated invoice bill", "639.50"), "bill_date": day}
        invoice = self.make_voucher(projection.voucher_number, "SALES", "1039.50",
            [self.allocation("1039.50", bill, "NEW_BILL")], voucher_guid=projection.external_id,
            voucher_date=day, master_id=protected["master_id"], voucher_type=projection.voucher_type,
            reference_number=projection.reference_number)
        receipt = self.make_voucher("Mock receipt", "RECEIPT", "-400.00",
            [self.allocation("-400.00", bill)], voucher_date=day)
        advance = self.make_voucher("Mock advance", "RECEIPT", "-50.00",
            [self.allocation("-50.00", classification="ADVANCE")], voucher_date=day)
        on_account = self.make_voucher("Mock on account", "RECEIPT", "-25.00",
            [self.allocation("-25.00", classification="ON_ACCOUNT")], voucher_date=day)
        reversal = self.make_voucher("Reversed receipt", "PAYMENT", "400.00",
            [self.allocation("400.00", bill, "REVERSAL", reverses_voucher_guid=receipt["voucher_guid"],
                             reverses_allocation_guid=receipt["postings"][0]["allocations"][0]["source_id"])],
            voucher_date=day)
        credit = self.make_voucher("Mock credit", "CREDIT_NOTE", "-20.00",
            [self.allocation("-20.00", bill)], voucher_date=day)
        debit = self.make_voucher("Mock debit", "DEBIT_NOTE", "10.00",
            [self.allocation("10.00", bill)], voucher_date=day)
        cancelled = self.make_voucher("Cancelled receipt", "RECEIPT", "-5.00",
            [self.allocation("-5.00", classification="ADVANCE")], voucher_date=day, state="CANCELLED")
        deleted = self.make_voucher("Deleted receipt", "RECEIPT", "-6.00",
            [self.allocation("-6.00", classification="ADVANCE")], voucher_date=day, state="DELETED")
        period = {"period_start": day, "period_end": day}
        entries = [invoice, receipt, advance, on_account, reversal, credit, debit, cancelled, deleted]
        if hasattr(self, "incremental_empty_financial"):
            run = self.lifecycle_publish_commercial_history(entries, [bill])
        else:
            run, _ = self.complete(entries, [bill], **period)
        version = TallyVoucherVersion.objects.get(run__sync_id=run[0], voucher=projection)
        self.assertEqual((version.disposition, version.evidence.get("protected_job_id")), ("VERIFIED", job.pk))
        job.refresh_from_db()
        self.assertEqual(job.reconciliation_details, protected)
        customer_url = f"/api/tally/customers/{customer.pk}/outstanding/"
        query = {"report": "financial", "from": day, "to": day}
        browser = reporting.FinancialReportingTests.read
        admin = browser(self, f"customers/{customer.pk}/outstanding/", params=query)
        agent = browser(self, f"customers/{customer.pk}/outstanding/", actor=self.agent.user, params=query)
        metrics = {key: admin["currencies"][0][key] for key in
                   ("receivable", "pending_bills", "receipt", "payment", "reversal", "advance", "on_account")}
        self.assertEqual(metrics, {
            "receivable": "680.00", "pending_bills": "639.50", "receipt": "475.00", "payment": "400.00",
            "reversal": "400.00", "advance": "50.00", "on_account": "25.00",
        })
        self.assertEqual(agent["currencies"], admin["currencies"])
        self.assertEqual((admin["ledger_balance"][0]["opening"]["amount"], admin["ledger_balance"][0]["closing_amount"]),
                         ("120.00", "700.00"))
        group = browser(self, "outstanding/agent/", actor=self.agent.user, params=query)
        self.assertIn("USD", {row["currency"] for row in group["currencies"]})
        usd = browser(self, f"customers/{imported.pk}/outstanding/", params=query)
        self.assertEqual(usd["currencies"][0]["receivable"], "0.00")
        history = browser(self, f"customers/{customer.pk}/outstanding/", params={**query, "part": "vouchers"})
        self.assertIn("CANCELLED", {row["state"] for row in history["results"]})
        self.assertIn("DELETED", {row["state"] for row in history["results"]})
        recorded_bill = browser(self, f"customers/{customer.pk}/outstanding/",
                                params={**query, "part": "bills", "id": bill["bill_guid"]})["results"][0]
        self.assertEqual((recorded_bill["pending_amount"], recorded_bill["due_date"]), ("639.50", None))
        previous, report_metrics = profile(lambda: self.admin_api(self.agent.user).get(customer_url, query, **headers(self.brand)))
        self.assertEqual(previous.status_code, 200, previous.data)
        if hasattr(self, "incremental_commercial_history"):
            incomplete = self.lifecycle_incomplete_commercial_history()
        else:
            incomplete = self.start_history([], [], **period)
            incomplete_reply = self.endpoint(incomplete, "finalize")
            self.assertEqual(incomplete_reply.status_code, 400, incomplete_reply.data)
            self.assertEqual(self.endpoint(incomplete, "fail").status_code, 200)
        staged = self.capture_balances([self.row("900.00")], publish=False)
        persisted = TallySyncRun.objects.get(sync_id=staged[0])
        with mock.patch("apps.tally.models.TallySyncRun.save", side_effect=RuntimeError("mock publication rollback")):
            with self.assertRaisesMessage(RuntimeError, "mock publication rollback"):
                finalize_sync(persisted, actor=self.first.agent)
        self.assertNotEqual(TallySyncRun.objects.get(pk=persisted.pk).status, "COMPLETED")
        retained = browser(self, f"customers/{customer.pk}/outstanding/", params=query)
        self.assertEqual(retained["currencies"], admin["currencies"])
        self.assertEqual(retained["latest_sync"]["VOUCHER_HISTORY"]["diagnostic"], "capture_failed")
        self.assertEqual(self.endpoint(staged, "fail").status_code, 200)
        return {
            "customer": customer.pk, "voucher_guid": projection.external_id, "voucher_version": version.pk,
            "protected_job": job.pk, "history_run": run[0], "incomplete_run": incomplete[0], "failed_roll_back_run": staged[0],
            "admin": admin, "agent": agent, "agent_totals": group["currencies"], "explicit_zero": usd["currencies"],
            "history": history["results"], "bill": recorded_bill,
            "incomplete_finalization_http": 400,
            "retained_sources": retained["sources"], "retained_after_failure": retained["currencies"],
            "report_measurements": report_metrics,
        }

    get = reporting.FinancialReportingTests.get

    def workflow_work(self, lane, entity=""):
        criteria = {"brand": self.brand, "lane": lane, "entity_key": str(entity)}
        queued = DiagnosticWork.objects.filter(**criteria).first()
        if queued is None:
            # Use the same enqueue path as a periodic sweep for an exact entity.
            with transaction.atomic():
                self.assertTrue(enqueue_work(self.brand.pk, lane, str(entity)))
            work = DiagnosticWork.objects.get(**criteria)
        else:
            work = queued
        self.assertTrue(consume_work(work.pk))
        return {"id": work.pk, "queued_by_source": queued is not None}

    def workflow_reconciliation(self, job, held, installation, *, reopen=True):
        # Keep the original protected results while reporting corrected and conflicting observations.
        original = deepcopy(job.reconciliation_details)
        approved = observation_accounting(job.invoice_snapshot)
        discrepant = {**approved, "rounding": "0.01"}
        result = self._phase7c_apply(job, self._phase7c_report(
            job, installation, candidate_changes={"accounting": discrepant},
        ))
        self.assertEqual(result["outcome"], "ACCOUNTING_DISCREPANCY")
        held_incident = None
        if held is not None:
            self.workflow_work("invoice", held.invoice_id)
            held_incident = DiagnosticIncident.objects.get(
                brand=self.brand, entity_key=str(held.invoice_id), reason="OUTCOME_UNKNOWN", state="OPEN",
            )
        work_pk = self.workflow_work("invoice", job.invoice_id)
        incident = DiagnosticIncident.objects.get(
            brand=self.brand, entity_key=str(job.invoice_id), reason="ACCOUNTING_DISCREPANCY", state="OPEN",
        )
        helper = incidents.IncidentTests.acknowledge_incident
        approver = fixtures.user(self.brand, "phase12b-second-admin")
        first_ack = helper(self, incident, incident.revision)
        second_ack = helper(self, incident, incident.revision, approver)
        self.assertEqual((first_ack.status_code, second_ack.status_code), (200, 200))
        self.assertNotEqual(first_ack.data["operation"], second_ack.data["operation"])
        self.assertEqual(incidents.IncidentTests.read(self, incident).data["incident"]["state"], "OPEN")
        self.assertEqual(incidents.IncidentTests.read(self, incident, actor=self.agent.user).status_code, 403)
        finding = self._phase8a_scope(job).data["evidence"]
        finding_response = self._phase8a_decide(job, self._phase8a_decision_body(finding))
        self.assertEqual(finding_response.status_code, 200, finding_response.data)
        conflicting_decision = self._phase8a_decide(
            job, self._phase8a_decision_body(finding, choice="REQUEST_TALLY_CORRECTION"),
        )
        self.assertEqual(conflicting_decision.status_code, 409)
        revised = {**discrepant, "rounding": "0.02"}
        observed = self._phase7c_report(job, installation, candidate_changes={"accounting": revised})
        self.assertEqual(self._phase7c_apply(job, observed)["outcome"], "ACCOUNTING_DISCREPANCY")
        self.workflow_work("invoice", job.invoice_id)
        incident.refresh_from_db()
        self.assertGreater(incident.revision, 1)
        self.assertIsNone(incidents.IncidentTests.read(self, incident).data["acknowledgment"])
        finding = self._phase8a_scope(job).data["evidence"]
        requested = self._phase8a_decide(job, self._phase8a_decision_body(finding, choice="REQUEST_TALLY_CORRECTION"))
        self.assertEqual(requested.status_code, 200, requested.data)
        corrected = self._phase7c_report(job, installation)
        self.assertTrue(self._phase7c_apply(job, corrected)["review_required"])
        self.workflow_work("invoice", job.invoice_id)
        self.assertEqual(DiagnosticIncident.objects.get(pk=incident.pk).state, "OPEN")
        denied = self._phase8a_decide(job, self._phase8b_settlement(finding))
        self.assertEqual((denied.status_code, denied.data.get("code")), (400, "correction_verification_required"), denied.data)
        grant = self._phase8b_grant(job, approver)
        body = self._phase8b_settlement(finding, grant)
        settlement = self._phase8a_decide(job, body)
        self.assertEqual(settlement.status_code, 200, settlement.data)
        self.assertEqual(self._phase8a_decide(job, body).data, settlement.data)
        self.workflow_work("invoice", job.invoice_id)
        incident.refresh_from_db()
        self.assertEqual(incident.state, "RESOLVED")
        resolution = incident.revisions.get(number=incident.revision).finding["transition_evidence"]
        self.assertEqual(resolution["settlement_audit_id"], settlement.data["id"])
        recurrence = None
        if reopen:
            reopened = self._phase7c_report(job, installation, candidate_changes={"accounting": discrepant})
            self.assertEqual(self._phase7c_apply(job, reopened)["outcome"], "ACCOUNTING_DISCREPANCY")
            self.workflow_work("invoice", job.invoice_id)
            recurrence = DiagnosticIncident.objects.get(
                brand=self.brand, entity_key=str(job.invoice_id), reason="ACCOUNTING_DISCREPANCY", state="OPEN",
            )
            self.assertNotEqual(recurrence.pk, incident.pk)
            self.assertIsNone(incidents.IncidentTests.read(self, recurrence).data["acknowledgment"])
        if held_incident is not None:
            held_incident.refresh_from_db()
            self.assertEqual(held_incident.state, "OPEN")
        job.refresh_from_db()
        for key in ("synthetic_claim", "creation_receipt", "creation_readback", "report_sha256", "voucher_id"):
            self.assertEqual(job.reconciliation_details[key], original[key])
        return {
            "invoice": job.invoice_id, "job": job.pk, "original_approved": approved,
            "discrepancy": discrepant, "material_revision": revised,
            "finding_audit": finding["finding_audit_id"], "requested_decision": requested.data["id"],
            "investigation": finding_response.data["id"], "conflicting_decision_http": conflicting_decision.status_code,
            "corrected_observation_sha256": canonical_hash(corrected["capture"]),
            "unauthorized_settlement_http": denied.status_code, "settlement": settlement.data["id"],
            "incident": incident.pk, "resolved_proof": resolution, "recurrence": recurrence.pk if recurrence else None,
            "unknown": held_incident.pk if held_incident else None,
            "work_id": work_pk, "acknowledged_by": [self.admin.pk, approver.pk],
        }

    def workflow_notification_recovery(self, incident_id, recipient, foreign):
        attempts = DiagnosticDelivery.objects.filter(revision__incident_id=incident_id, notice__isnull=True)
        self.assertEqual(set(attempts.values_list("recipient_id", flat=True)), {self.admin.pk, recipient.pk})
        primary = attempts.get(recipient_id=self.admin.pk)
        denied = attempts.get(recipient_id=recipient.pk)
        initial = claim_delivery()
        self.assertEqual(initial[0], primary.pk)
        DiagnosticDelivery.objects.filter(pk=primary.pk).update(ready_at=timezone.now() - LEASE)
        restarted = claim_delivery()
        self.assertEqual(restarted[0], primary.pk)
        self.assertNotEqual(initial[1], restarted[1])
        primary.refresh_from_db()
        self.assertFalse(primary.ambiguous)
        self.assertIsNotNone(prepare_send(*restarted))
        DiagnosticDelivery.objects.filter(pk=primary.pk).update(ready_at=timezone.now() - LEASE)
        replacement = claim_delivery()
        self.assertEqual(replacement[0], primary.pk)
        self.assertFalse(finish_delivery(*restarted, "ACCEPTED"))
        primary.refresh_from_db()
        self.assertTrue(primary.ambiguous)
        self.assertTrue(finish_delivery(*replacement, "RETRY", "transport_uncertain", ambiguous=True))
        recipient_claim = claim_delivery()
        self.assertEqual(recipient_claim[0], denied.pk)
        type(recipient).objects.filter(pk=recipient.pk).update(is_active=False)
        self.assertIsNone(prepare_send(*recipient_claim))
        incident = DiagnosticIncident.objects.get(pk=incident_id)
        recipient.refresh_from_db()
        self.assertIn(incidents.IncidentTests.read(self, incident, actor=recipient).status_code, (401, 403))
        self.assertFalse(DiagnosticDelivery.objects.filter(recipient_id=foreign.pk).exists())
        DiagnosticDelivery.objects.filter(pk=primary.pk).update(ready_at=timezone.now() - timedelta(seconds=1))

        def mock_send(*_):
            self.assertFalse(connection.in_atomic_block)

        reminder = DiagnosticNotice.objects.get(revision__incident=incident, stage="REMINDER", sequence=1)
        with (
            mock.patch("apps.notification.tasks._get_fcm_app", return_value=object()),
            mock.patch("apps.notification.tasks.submit_fcm", side_effect=mock_send) as transport,
        ):
            recovered = recover_diagnostic_incidents.run()
            self.assertEqual(transport.call_count, 1)
            when = reminder.ready_at + timedelta(seconds=1)
            with mock.patch("django.utils.timezone.now", return_value=when):
                self.assertTrue(materialize_notice(reminder.pk, when))
                self.assertFalse(materialize_notice(reminder.pk, when))
                self.assertGreaterEqual(recover_diagnostic_incidents.run()["deliveries"], 1)
        denied.refresh_from_db()
        primary.refresh_from_db()
        self.assertGreaterEqual(recovered["deliveries"], 1)
        self.assertEqual((primary.state, primary.ambiguous, denied.state), ("ACCEPTED", True, "REVOKED"))
        self.assertEqual(transport.call_count, 2)
        self.assertEqual(list(reminder.deliveries.values_list("recipient_id", "state")), [(self.admin.pk, "ACCEPTED")])
        return {"recovered": recovered, "mock_transports": transport.call_count, "revoked": denied.pk,
                "accepted": primary.pk, "attempts": primary.attempts, "ambiguous_restart": primary.ambiguous,
                "reminder": reminder.pk}

    def workflow_isolation(self, customer, order, imported, group):
        sibling = Brand.objects.create(name="Synthetic standalone sibling")
        dataset = CommercialDataset.objects.create(brand=sibling, name="Local business", mode="STANDALONE", status="ACTIVE")
        standalone_admin = fixtures.user(sibling, "phase12b-local-admin")
        standalone_agent = Agent.objects.create(user=fixtures.user(sibling, "phase12b-local-agent", role="AGENT"))
        item = Item.objects.create(brand=sibling, name="Local inventory", type="gents", price="25.00")
        variant = ItemVariant.objects.create(item=item)
        stock = ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=12)
        buyer, standalone_order, remainder, invoices = modes.OperatingModeTests.local_sale(
            self, sibling, standalone_admin, standalone_agent, variant,
        )
        stock.refresh_from_db()
        self.assertEqual((stock.stock, Customer.objects.get(pk=buyer).dataset_id), (10, dataset.pk))
        independent = Brand.objects.create(name="Unrelated fixture tenant")
        outsider = fixtures.user(independent, "phase12b-unrelated-admin")
        DeviceToken.objects.create(user=outsider, token="phase12b-synthetic-outside")
        denied = {
            "order": self.admin_api(outsider).get(f"/api/orders/{order.pk}/", **headers(independent)).status_code,
            "customer_finance": self.admin_api(standalone_admin).get(f"/api/tally/customers/{customer.pk}/outstanding/",
                {"report": "financial"}, **headers(sibling)).status_code,
            "archive": self.admin_api(outsider).get("/api/tally/outstanding/summary/", {
                "report": "archive", "company": self.brand.pk, "dataset": self.a.pk, "part": "captures",
            }, **headers(independent)).status_code,
        }
        self.assertTrue(all(status in (403, 404) for status in denied.values()), denied)
        replacement = Agent.objects.create(user=fixtures.user(self.brand, "phase12b-agent-two", role="AGENT"))
        assignment = {"group": group.pk, "agent": replacement.pk, "confirm_change": True}
        self.workflow_call("post", "/api/tally/assignments/", assignment, status=409)
        self.workflow_call("delete", f"/api/tally/assignments/{self.assignment.pk}/", status=204)

        def imported_finance():
            return self.admin_api(self.agent.user).get(f"/api/tally/customers/{imported.pk}/outstanding/",
                {"report": "financial"}, **headers(self.brand))

        assignment_response, rejected = self.race(
            lambda: self.workflow_call("post", "/api/tally/assignments/", assignment), imported_finance,
        )
        self.assertIn(rejected.status_code, (403, 404), rejected.data)
        imported.refresh_from_db()
        self.assertEqual(imported.agent_id, replacement.pk)
        self.assertEqual(self.workflow_call("get", f"/api/tally/customers/{imported.pk}/outstanding/?report=financial",
                           actor=replacement.user)["currencies"][0]["receivable"], "0.00")
        agent_order, replacement_order = fleet.FleetTests.independent(
            self, lambda: self.workflow_call("post", "/api/orders/", {"customer": customer.pk},
                                             actor=self.agent.user, status=201),
            lambda: self.workflow_call("post", "/api/orders/", {"customer": imported.pk},
                                       actor=replacement.user, status=201),
        )
        self.assertNotEqual(agent_order["id"], replacement_order["id"])
        self.assertEqual(Order.objects.get(pk=agent_order["id"]).agent_id, self.agent.pk)
        self.assertEqual(Order.objects.get(pk=replacement_order["id"]).agent_id, replacement.pk)
        return outsider, {
            "sibling_dataset": dataset.pk, "sibling_customer": buyer, "sibling_order": standalone_order,
            "sibling_remainder": remainder, "sibling_invoices": [invoice.pk for invoice in invoices],
            "sibling_stock_before_and_after": [12, stock.stock], "unrelated_brand": independent.pk, "denied": denied,
            "different_agent_overlap_http": 409, "assignment": assignment_response["id"],
            "former_agent_finance_http": rejected.status_code, "replacement_agent": replacement.pk,
            "concurrent_agent_orders": [agent_order["id"], replacement_order["id"]],
        }

    admin_fleet = fleet.FleetTests.admin_fleet
    post = fleet.FleetTests.post
    operate = fleet.FleetTests.operate
    fleet_url = fleet.FleetTests.fleet_url
    clear = fleet.FleetTests.clear

    def workflow_fleet(self, accounting_installation):
        with self.settings(TALLY_SYNTHETIC_FLEET_ENABLED=True):
            enabled = self.admin_fleet("initialize", isolated_fixture=True)
            self.assertEqual(enabled.status_code, 200, enabled.data)
            owners = []
            for installation in (accounting_installation, uuid4()):
                invited = self.admin_fleet("invite")
                enrolled = self.post(self.fleet_url, {
                    "action": "enroll", **invited.data, "installation": str(installation), "protocol": 1,
                })
                self.assertEqual(enrolled.status_code, 201, enrolled.data)
                owners.append(enrolled.data)
            one, two = owners
            self.assertTrue(TallyManagementAudit.objects.filter(
                connection=self.first, action="FLEET_ENROLLED", details__installation=one["installation"],
                details__journal=str(accounting_installation),
            ).exists())
            self.assertNotEqual(one["installation"], two["installation"])
            pause = self.admin_fleet("pause", purpose="MAINTENANCE")
            self.assertEqual(pause.status_code, 200, pause.data)
            window = fleet.FleetTests.operate(self, two, "open")
            self.assertIn(window.status_code, (403, 409), window.data)
            ack = fleet.FleetTests.acknowledge(self, one, pause.data["pause"])
            self.assertEqual(ack.status_code, 200, ack.data)
            self.workflow_work("fleet")
            incident = DiagnosticIncident.objects.get(
                brand=self.brand, reason="INSTALLATION_ACK_MISSING", entity_key=two["installation"], state="OPEN",
            )
            context = operating_context(self.brand.pk)
            self.assertEqual(context.mode, "TALLY")
            expired = self.admin_fleet("resume", pause=str(uuid4()))
            self.assertEqual(expired.status_code, 409, expired.data)
            result = self.admin_fleet("resume", pause=pause.data["pause"])
            self.assertEqual(result.status_code, 200, result.data)
        return {"installations": [one["installation"], two["installation"]], "blocked_window_http": window.status_code,
                "accounting_installation_journal_id": str(accounting_installation),
                "stale_pause_http": expired.status_code, "missing_installation_incident": incident.pk,
                "mode_during_pause": context.mode, "resumed_http": result.status_code}

    def workflow_stale_authority(self, held, timeout_report, pending):
        old_headers = headers(self.brand)
        advance_workspace_revision(tenant=self.brand, expected_revision=1)
        stale = self.connector_api(self.token).post(
            f"/api/tally/sync/{pending[0]}/finalize/", {}, format="json", **headers(self.brand),
        )
        self.assertIn(stale.status_code, (403, 404, 409), stale.data)
        stale_order = self.admin_api().post("/api/orders/", {"customer": held.customer_id, "agent": self.agent.pk},
                                           format="json", **old_headers)
        self.assertEqual(stale_order.status_code, 409, stale_order.data)
        key = TallyConnectorApiKey(company=self.brand, expires_at=timezone.now() - timedelta(seconds=1))
        expired_token = key.issue_key()
        key.save()
        connector = self.first.agent
        delayed_connector = type(connector).objects.get(pk=connector.pk)
        connector.revoke()
        connector.save(update_fields=["is_active", "revoked_at"])
        for credential in (expired_token, self.token):
            denied = self.connector_api(credential).get("/api/tally/connector/workspace/")
            self.assertEqual(denied.status_code, 401, denied.data)
        with self.assertRaisesMessage(ValidationError, "current registered Tally workspace"):
            report_optional_invoice(job_id=held.pk, connector=delayed_connector, report=timeout_report)
        held.refresh_from_db()
        self.assertEqual((held.status, held.error_code, held.attempt_count), ("NEEDS_REVIEW", "OUTCOME_UNKNOWN", 1))
        return {"stale_financial_report_http": stale.status_code, "stale_order_http": stale_order.status_code,
                "expired_and_revoked_api_http": [401, 401], "revoked_accounting_report_rejected": True}

    def workflow_invoices(self, customer, order, variants, installation):
        self.order = order
        self.workflow_pack(order, full=False)
        rejection = self.assert_dispatch_blocked("customer_ledger_not_verified", data={"dispatch_type": "partial"})
        ledger_job = self.approved_job(customer)
        proof = ledger.LedgerReadbackTests.evidence(self, ledger_job)
        duplicate = {**proof, "ledger_master_id": 99}
        with self.assertRaisesMessage(ValidationError, "approved accounting data and created master"):
            apply_verified_ledger_readback(job_id=ledger_job.pk, connector=self.first.agent, evidence=duplicate)
        verified = apply_verified_ledger_readback(job_id=ledger_job.pk, connector=self.first.agent, evidence=proof)
        exact = apply_verified_ledger_readback(job_id=ledger_job.pk, connector=self.first.agent, evidence=proof)
        self.assertEqual((verified.status, exact.ledger_id), ("SYNCED_VERIFIED", verified.ledger_id))
        self.assertEqual(verified.actions.filter(action="VERIFIED_READBACK").count(), 1)
        trousers = self.master("Synthetic Trousers")
        imported, group, master_run = self.workflow_inbound(customer, verified)
        if os.environ.get("STOCKFLOW_PHASE12D3_COMMERCIAL_REHEARSAL") == "1":
            master_run["incremental"] = self.lifecycle_incremental_before_dispatch(customer, trousers)
        trousers.refresh_from_db()

        def dispatch_partial():
            return profile(lambda: self.dispatch_api({"dispatch_type": "partial"}))

        winning, competing = self.race(dispatch_partial, dispatch_partial)
        response, partial_metrics = winning
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(competing[0].status_code, 400, competing[0].data)
        partial = DispatchInvoice.objects.get(pk=response.data["invoice_id"])
        self.assertEqual(partial.review_status, "AWAITING_REVIEW")
        approved = self.approve(partial)
        self.assertEqual(approved.status_code, 200, approved.data)
        partial.refresh_from_db()
        approved_hash = canonical_hash(partial.approved_tally_snapshot)
        self.assertEqual(partial.tally_sync_jobs.count(), 1)
        regular_job, optional = self.workflow_optional(partial, installation)
        remainder = Order.objects.get(pk=response.data["remaining_order_id"])
        self.assertEqual(remainder.split_from_id, order.pk)
        self.assertEqual(
            list(remainder.items.order_by("pk").values_list("quantity", "packed_quantity", "stock_reserved")),
            [(1, 0, True), (1, 0, True)],
        )
        stock_after_partial = self.workflow_stock(variants)
        self.order = remainder
        self.workflow_pack(remainder, full=True)
        rejected_mapping = self.assert_dispatch_blocked("category_mapping_missing")
        candidate = TallyStockMasterConfiguration.objects.create(
            company=self.brand, connection=self.first, category=size_chart_key(self.brand, "Trousers"),
            description=trousers.name, hsn=trousers.hsn, unit=trousers.unit, gst_rate=5, cess_rate=0,
        )
        self.workflow_call("post", f"/api/tally/stock-master-configurations/{candidate.pk}/verify/",
                           {"stock_master": trousers.pk})
        self.config.update(invoice_representation="INVENTORY", unit="pcs", tally_stock_deduction_allowed=True,
                           invoice_approval_policy="AUTO")
        self.first.auto_invoice_sync_enabled = False
        self.first.save(update_fields=["auto_invoice_sync_enabled"])
        self.save_config()
        stock_authorization = self.assert_dispatch_blocked("tally_stock_deduction_not_allowed")
        TallyStockDeductionAuthorization.objects.create(
            company=self.brand, connection=self.first, is_authorized=True, risk_acknowledged=True,
            authorized_at=self.now, authorized_by=self.admin,
        )
        dispatch_publication = os.environ.get("STOCKFLOW_PHASE13A_DISPATCH_OVERLAP")
        if dispatch_publication in ("FULL", "NATIVE"):
            final_response, final_metrics = self.lifecycle_dispatch_publication(dispatch_publication)
        else:
            final_response, final_metrics = profile(self.dispatch_api)
        self.assertEqual(final_response.status_code, 200, final_response.data)
        final = DispatchInvoice.objects.get(pk=final_response.data["invoice_id"])
        self.assertEqual((final.original_order_id, final.dispatch_order_id), (order.pk, remainder.pk))
        if dispatch_publication in ("FULL", "NATIVE"):
            self.assertEqual(final.review_status, "AWAITING_REVIEW")
            self.assertFalse(final.approved_tally_snapshot)
            audit = DispatchInvoiceAudit.objects.get(invoice=final, action="AUTO_APPROVAL_HELD")
            self.assertEqual(audit.details["blocking"]["code"], "accounting_evidence_busy")
            final = approve_dispatch_invoice(final, company=self.brand, source="AUTO")
        self.assertEqual(final.review_status, "APPROVED")
        self.assertFalse(final.tally_sync_jobs.exists())
        self.workflow_call("post", "/api/tally/invoice-sync/", {"invoice": final.pk})
        self.assertEqual(final.tally_sync_jobs.count(), 1)
        partial.refresh_from_db()
        self.assertEqual(canonical_hash(partial.approved_tally_snapshot), approved_hash)
        self.assertEqual(OrderLog.objects.filter(order__in=[order, remainder], action="DISPATCHED").count(), 2)
        self.assertEqual([Decimal(str(row.subtotal)) for row in (partial, final)], [Decimal("990"), Decimal("3340")])
        self.assertEqual([row.approved_tally_snapshot["total"] for row in (partial, final)], ["1039.50", "3507.00"])
        self.assertEqual(self.workflow_stock(variants), stock_after_partial)
        return (partial, final), verified, imported, group, regular_job, optional, {
            "master_publication_and_readiness": master_run,
            "ledger_rejected": rejection.status_code, "mapping_rejected": rejected_mapping.status_code,
            "stock_effect_rejected": stock_authorization.status_code,
            "duplicate_dispatch_rejected": competing[0].status_code,
            "available_after_partial": stock_after_partial, "partial": partial_metrics,
            "competing": competing[1], "final": final_metrics,
        }

    approved_job = ledger.LedgerReadbackTests.approved_job

    @skipUnless(
        os.environ.get("STOCKFLOW_PHASE12B_REHEARSAL") == "1" and os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"),
        "requires the disposable Phase 12B rehearsal",
    )
    def test_phase12b_continuous_commercial_workflow(self):
        self.assertFalse(settings.TALLY_OUTBOUND_WRITES_ENABLED)
        self.assertFalse(settings.TALLY_INVOICE_WRITES_ENABLED)
        self.assertFalse(settings.TALLY_LEDGER_WRITES_ENABLED)
        self.config["ledger_group"] = self.group.name
        self.optional_policy()
        history = canonical_hash(self.invoice.approved_tally_snapshot)
        with (
            self.optional_settings(),
            self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness, TALLY_SYNTHETIC_INCIDENTS_ENABLED=True,
                          TALLY_SYNTHETIC_INCIDENT_ALERT_REASONS=("ACCOUNTING_DISCREPANCY",)),
            mock.patch("apps.orders.views.notify_user_safely"),
            mock.patch("apps.tally.tasks.evaluate_diagnostic_work.apply_async", side_effect=OSError("mock broker outage")),
        ):
            self.run_commercial_workflow(history)

    def workflow_population(self):
        customer = Customer.objects.get(pk=self.workflow_call("post", "/api/customers/", {
            "name": "Integrated wholesale buyer", "agent": self.agent.pk, "state": "Maharashtra", "state_code": "27",
            "gst_registration_type": "UNREGISTERED",
        }, status=201)["id"])
        variants = []
        lots = [("Shirts", "330", "M,L,XL", 2), ("Trousers", "470", "S,M,L,XL,XXL", 1)]
        for category, rate, size_group, _ in lots:
            item = Item.objects.create(brand=self.brand, name=f"Integrated {category}", item_type=size_chart(self.brand, category),
                                       type="gents", price=rate)
            variant = ItemVariant.objects.create(item=item)
            sizes = ["M,L,XL"] if size_group == "M,L,XL" else ["S", "M,L,XL", "XXL"]
            for size in sizes:
                ItemVariantSize.objects.create(item_variant=variant, size=size, stock=10)
            AgentItem.objects.create(agent=self.agent, variant=variant)
            variants.append(variant)
        before = self.workflow_stock(variants)
        agent = self.agent.user

        def order_for(actor, payload):
            return profile(lambda: self.admin_api(actor).post(
                "/api/orders/", payload, format="json", **headers(self.brand)))

        (opened, agent_metrics), (other_order, admin_metrics) = fleet.FleetTests.independent(
            self, lambda: order_for(agent, {"customer": customer.pk}),
            lambda: order_for(self.admin, {"customer": self.customer.pk, "agent": self.agent.pk}),
        )
        self.assertEqual((opened.status_code, other_order.status_code), (201, 201))
        order = Order.objects.get(pk=opened.data["id"])
        for (_, _, size_group, quantity), variant in zip(lots, variants, strict=True):
            self.workflow_call("post", f"/api/orders/{order.pk}/add-item/", {
                "qr_code": str(variant.qr_code), "size_group": size_group, "quantity": quantity,
            }, actor=agent, status=201)
        self.workflow_call("post", f"/api/orders/{order.pk}/place-order/", {}, actor=agent)
        reserved = self.workflow_stock(variants)
        self.assertEqual([row["available_sets"] for row in reserved], [8, 9, 9, 9])
        self.assertTrue(all(order.items.values_list("stock_reserved", flat=True)))
        ordered_sets = list(order.items.order_by("pk").values_list("quantity", flat=True))
        self.assertEqual(ordered_sets, [2, 1])
        self.workflow_call("patch", f"/api/customers/{customer.pk}/", {"contact": "5550101"})

        installation = uuid4()
        invoices, ledger_job, imported, group, regular_job, optional, dispatch_metrics = self.workflow_invoices(
            customer, order, variants, installation,
        )
        return {
            "customer": customer, "variants": variants, "before": before, "agent": agent, "order": order,
            "other_order": other_order.data["id"], "reserved": reserved, "ordered_sets": ordered_sets,
            "installation": installation, "invoices": invoices, "ledger_job": ledger_job, "imported": imported,
            "group": group, "regular_job": regular_job, "optional": optional,
            "metrics": {"agent_order": agent_metrics, "admin_order": admin_metrics, **dispatch_metrics},
        }

    def run_commercial_workflow(self, historical_invoice):
        sale = self.workflow_population()
        customer, variants, order = sale["customer"], sale["variants"], sale["order"]
        before, reserved, ordered_sets = sale["before"], sale["reserved"], sale["ordered_sets"]
        invoices, ledger_job, imported = sale["invoices"], sale["ledger_job"], sale["imported"]
        installation, group, regular_job = sale["installation"], sale["group"], sale["regular_job"]
        unknown = invoices[1].tally_sync_jobs.get()
        claim = claim_optional_invoice(job_id=unknown.pk, connector=self.first.agent, installation_id=installation)
        recheck_optional_invoice(job_id=unknown.pk, connector=self.first.agent, scope=claim["scope"])
        timeout_report = {"scope": claim["scope"], "status": "NEEDS_REVIEW"}
        held = report_optional_invoice(job_id=unknown.pk, connector=self.first.agent, report=timeout_report)
        exact = report_optional_invoice(job_id=unknown.pk, connector=self.first.agent, report=timeout_report)
        self.assertEqual((held.status, held.error_code, exact.attempt_count), ("NEEDS_REVIEW", "OUTCOME_UNKNOWN", 1))
        self.assertFalse(held.tally_voucher_identifier)
        with self.assertRaisesMessage(ValidationError, "Only the first untouched held intent"):
            claim_optional_invoice(job_id=unknown.pk, connector=self.first.agent, installation_id=installation)
        financial = self.workflow_finance(regular_job, customer, imported)
        finance_work = self.workflow_work("financial")
        failed_capture = DiagnosticIncident.objects.get(
            brand=self.brand, entity_key="outstanding", reason="capture_failed", state="OPEN",
        )
        # Only these synthetic endpoints can be selected by the mocked worker.
        recipient = fixtures.user(self.brand, "phase12b-recipient")
        escalation = fixtures.user(self.brand, "phase12b-escalation")
        for actor in (self.admin, recipient):
            DeviceToken.objects.create(user=actor, token=f"12b-fixture-{actor.pk}")
        policy = {
            **incidents.IncidentTests.policy(self, [self.admin.pk, recipient.pk], escalation.pk),
            "reasons": ["ACCOUNTING_DISCREPANCY"],
        }
        with self.settings(TALLY_SYNTHETIC_INCIDENT_NOTICE_POLICIES={(self.brand.pk, 1): policy}):
            reconciliation = self.workflow_reconciliation(regular_job, held, installation)
            outsider, isolation = self.workflow_isolation(customer, order, imported, group)
            recovery = self.workflow_notification_recovery(reconciliation["recurrence"], recipient, outsider)
        pending = self.capture_balances([self.row("900.00")], publish=False)
        fleet_evidence = self.workflow_fleet(installation)
        authority = self.workflow_stale_authority(held, timeout_report, pending)
        stock = self.workflow_stock(variants)
        self.assertEqual(reserved, stock)
        for invoice in invoices:
            fingerprint = canonical_hash(invoice.approved_tally_snapshot)
            invoice.refresh_from_db()
            self.assertEqual(fingerprint, canonical_hash(invoice.approved_tally_snapshot))
        shipped = [sum(line["quantity"] * line["piece_count"] for line in invoice.item_snapshot) for invoice in invoices]
        self.assertEqual(shipped, [3, 8])
        available = sum(row["available_sets"] * len(row["size"].split(",")) for row in stock)
        opening = sum(row["available_sets"] * len(row["size"].split(",")) for row in before)
        self.assertEqual((opening, available, opening - available), (80, 69, sum(shipped)))
        quantities = {
            "ordered_sets": ordered_sets, "dispatched_pieces_by_shipment": shipped,
            "available_physical_reserved": [
                {"stage": "opening", "available": opening, "physical": opening, "reserved": 0},
                {"stage": "placed", "available": available, "physical": opening, "reserved": sum(shipped)},
                {"stage": "partial", "available": available, "physical": opening - shipped[0], "reserved": shipped[1]},
                {"stage": "final", "available": available, "physical": available, "reserved": 0},
            ],
        }
        self.invoice.refresh_from_db()
        self.assertEqual(canonical_hash(self.invoice.approved_tally_snapshot), historical_invoice)
        print("PHASE12B_COMMERCIAL " + json.dumps({
            "brand": self.brand.pk, "dataset": self.a.pk, "connection": self.first.pk,
            "company_guid": self.first.external_id, "customer": customer.pk, "owner": sale["agent"].pk,
            "ledger_guid": str(ledger_job.tally_ledger_identifier), "ledger_job": ledger_job.pk,
            "ledger_snapshot_hash": canonical_hash(ledger_job.ledger_snapshot),
            "imported_customer": imported.pk, "nested_group": group.pk, "order": order.pk,
            "concurrent_admin_order": sale["other_order"],
            "invoices": [{"id": row.pk, "shipment": row.dispatch_order_id,
                          "subtotal": str(row.subtotal), "total": row.approved_tally_snapshot["total"],
                          "lines": row.item_snapshot, "hash": canonical_hash(row.approved_tally_snapshot)}
                         for row in invoices],
            "stock": {"before": before, "reserved": reserved, "after": stock, **quantities},
            "optional": sale["optional"], "unknown_invoice": {
                "job": held.pk, "invoice": held.invoice_id, "state": held.status, "error": held.error_code,
                "attempts": held.attempt_count, "report_sha256": canonical_hash(timeout_report),
            },
            "financial": financial, "reconciliation": reconciliation, "isolation": isolation,
            "fleet": fleet_evidence, "notification_recovery": recovery, "financial_incident": failed_capture.pk,
            "stale_authority": authority,
            "financial_incident_work": finance_work,
            "unauthorized_external_accounting_operations": 0, "real_pushes": 0,
            "measurements": sale["metrics"],
            "historical_approval_hash": historical_invoice,
        }, default=str), flush=True)
