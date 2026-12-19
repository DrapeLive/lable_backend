"""Phase R1.3N — Optional Sales voucher synchronization.

Covers the backend half of the optional-voucher contract: enqueue policy,
OPTIONAL_PENDING reporting, duplicate/claim protection and the guarantee that
an optional voucher is never recorded as a verified regular sale.
"""

from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.test import SimpleTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.tally import test_approval
from apps.tally.models import TallyInvoiceSyncJob, TallyVoucher, TallyVoucherType
from apps.tally.serializers import TallyInvoiceSyncJobSerializer
from apps.tally.services import _outbound_invoice_snapshot, enqueue_dispatch_invoice


class OptionalReadbackSummaryTests(SimpleTestCase):
    def test_original_observation_checks_legacy_and_stock_impact_report_digests(self):
        from .invoice_rehearsal import _verify_creation_receipt
        from .services import canonical_hash

        scope = {"job_id": 18}
        receipt, readback = {"created": 1}, {"optional": True}
        original = {"scope": scope, "status": "OPTIONAL_PENDING", "receipt": receipt, "readback": readback}
        for wire_fields, stored_fields in (({}, {}), ({"impact_sha256": None}, {}),
                                           ({"impact_sha256": "a" * 64}, {"impact_sha256": "a" * 64})):
            with self.subTest(wire_fields=wire_fields, stored_fields=stored_fields):
                job = TallyInvoiceSyncJob(reconciliation_details={
                    "creation_receipt": receipt, "creation_readback": readback,
                    "report_sha256": canonical_hash({**original, **wire_fields}), **stored_fields,
                })
                _verify_creation_receipt(job, scope, required=True)
                job.reconciliation_details["creation_readback"] = {"optional": False}
                with self.assertRaisesMessage(ValidationError, "original verified receipt and readback changed"):
                    _verify_creation_receipt(job, scope, required=True)

    def test_live_retry_requires_acknowledged_presend_stop_and_preserves_invoice_reference(self):
        from . import services

        snapshot = {"execution_setup_check": 45, "approval_sha256": "b" * 64, "external_reference": "same-reference"}
        report = {"scope": {"job_id": 18}, "status": "NEEDS_REVIEW"}
        job = mock.Mock(pk=18, invoice_id=6, invoice_snapshot=snapshot, attempt_count=1, status="NEEDS_REVIEW",
            error_code="REHEARSAL_STOPPED", verified_at=None, tally_voucher_identifier="",
            reconciliation_details={"synthetic_claim": report["scope"], "report_sha256": services.canonical_hash(report)})
        job.invoice.approved_tally_snapshot = snapshot
        with (mock.patch.object(services, "installed_optional_job", return_value=True),
              mock.patch.object(services, "installed_optional_runtime", return_value={"installation": "device"}),
              mock.patch.object(services, "_current_dispatch_approval"),
              mock.patch.object(services, "_create_optional_sync_job") as create,
              mock.patch.object(services.TallyVoucher.objects, "filter") as vouchers,
              mock.patch.object(services.TallyInvoiceSyncAction.objects, "create") as audit,
              mock.patch("apps.tally.fleet.prevent_new")):
            job.actions.filter.return_value.exists.return_value = False
            self.assertFalse(services.can_retry_unsent_live_invoice(job))
            job.actions.filter.return_value.exists.return_value = True
            job.error_code = "OUTCOME_UNKNOWN"
            self.assertFalse(services.can_retry_unsent_live_invoice(job))
            job.error_code = "REHEARSAL_STOPPED"
            self.assertTrue(services.can_retry_unsent_live_invoice(job))
            vouchers.return_value.exists.return_value = True
            context, connection, actor = mock.Mock(), mock.Mock(), mock.Mock()
            with self.assertRaisesMessage(ValidationError, "existing Tally voucher"):
                services._replace_unsent_live_invoice(job, job.invoice, context, connection, actor)
            create.assert_not_called()
            vouchers.return_value.exists.return_value = False
            replacement = services._replace_unsent_live_invoice(job, job.invoice, context, connection, actor)
            self.assertEqual((job.status, job.error_code), ("FAILED", "SUPERSEDED_BEFORE_SEND"))
            self.assertIs(replacement, create.return_value)
            create.assert_called_once_with(job.invoice, context, connection, snapshot, actor, "MANUAL", retry_of=18)
            self.assertEqual(audit.call_args.kwargs["details"]["previous_job_id"], 18)
            self.assertTrue(services.stopped_before_optional_send(job, superseded=True))

    def test_first_customer_uses_verified_live_setup_without_an_execution_review(self):
        from . import optional_execution_authority as authority

        invoice, connection, context = mock.Mock(), mock.Mock(), mock.Mock()
        main = {"customer": "party", "stock": "item", "sales": "interstate", "voucher_type": "voucher",
                "registration": "registration", "tax_ledgers": {"IGST": "igst"}}
        expected = {"party_fingerprint": "party-facts", "party": {"id": main["customer"]}, "stock": {"id": main["stock"]},
                    "sales": {"id": main["sales"]}, "voucher": {"id": main["voucher_type"]},
                    "supplier": {"id": main["registration"]}, "taxes": [{"kind": "IGST", "ledger": "igst"}]}
        result = {"status": "VERIFIED", "request": 45, "bill_wise": True,
                  "igst_rate": "5", "gst_rate": "5", "tax_ledgers": ["IGST"],
                  "item_invoice_layout": {"allocation": {"godown": "Verified depot"}}}
        row = {"snapshot": {"sales_rule": {"name": "Interstate Sales"}, "bill_wise": True, "installation": "paired",
                            "master_identities": main}, "evidence": {"party_fingerprint": "party-facts", "verified": result}}
        with (mock.patch.object(authority, "runtime", return_value={"installation": "paired"}),
              mock.patch.object(authority.fleet, "state_for"),
              mock.patch.object(authority, "_setup_selection", return_value=((1, 2, "5%"), timezone.localdate())),
              mock.patch.object(authority, "_expectations", return_value=expected),
              mock.patch.object(authority, "_latest_result", return_value=result) as observed,
              mock.patch.object(authority, "_check") as check,
              mock.patch.object(authority, "_reviews") as reviews):
            live = authority.live_setup(invoice, connection, context, row)
            self.assertEqual((live.action, live.pk), (authority.LIVE_SETUP, 45))
            reviews.assert_not_called()
            check.assert_called_once()
            self.assertFalse(observed.call_args.kwargs["for_preparation"])
            self.assertEqual(authority.live_setup(invoice, connection, context, row, for_display=True).pk, 45)
            self.assertTrue(observed.call_args.kwargs["for_preparation"])
            observed.return_value = {**result, "bill_wise": False}
            with self.assertRaisesMessage(ValidationError, "accounting details changed"):
                authority.live_setup(invoice, connection, context, row)
            row["snapshot"]["bill_allocation_policy"] = "TALLY"
            observed.return_value = {**result, "bill_wise": True, "bill_credit_period": "30 Days"}
            self.assertTrue(authority.live_setup(invoice, connection, context, row).details["bill_wise"])

    def test_rule_date_edits_keep_existing_invoice_when_rule_still_applies(self):
        from . import optional_execution_authority as authority, sales_rules

        saved_rule = {"id": "local", "starts_on": None, "ends_on": None, "sales_ledger_id": 1}
        current_rule = {**saved_rule, "ends_on": "2026-12-31"}
        row = {"snapshot": {"invoice_date": "2026-12-11", "sales_rule": saved_rule}, "evidence": {"verified": {}}}
        invoice, connection, context = mock.Mock(), mock.Mock(), mock.Mock()
        with (mock.patch.object(authority.company_onboarding, "active_scope", return_value=None),
              mock.patch.object(sales_rules, "resolve", return_value=current_rule) as resolve,
              mock.patch.object(sales_rules, "scoped_config") as scoped):
            with self.assertRaisesMessage(ValidationError, "original approved company"):
                authority._check(invoice, connection, context, row, fresh=False)
            self.assertEqual(resolve.call_args.args[2].isoformat(), "2026-12-11")
            scoped.assert_called_once_with(connection, current_rule)
            resolve.return_value = {**current_rule, "sales_ledger_id": 2}
            with self.assertRaisesMessage(ValidationError, "The Sales rule changed"):
                authority._check(invoice, connection, context, row, fresh=False)

    def test_waiting_send_records_exact_intent_once_without_creating_a_job(self):
        from apps.orders.models import DispatchInvoiceAudit
        from . import optional_execution_authority as authority

        digest = "a" * 64
        invoice, actor, connection = mock.Mock(pk=12), mock.Mock(pk=4), mock.Mock(pk=8)
        context = mock.Mock(brand_id=2, provenance="dataset:7@3")
        draft = {"sha256": digest, "snapshot": {"connection_id": 8}}
        waiting = mock.Mock(action=authority.SEND_REQUESTED)
        with (mock.patch.object(authority, "_draft", return_value=draft),
              mock.patch.object(authority, "operational_connections") as scoped,
              mock.patch.object(authority, "active_request_administrator", return_value=True),
              mock.patch.object(authority, "business_review_draft"),
              mock.patch.object(authority, "business_approval", side_effect=[None, mock.Mock()]),
              mock.patch.object(authority, "latest_send_request", side_effect=[None, waiting]),
              mock.patch.object(authority, "_profile_key", return_value={"voucher_class": "5%"}),
              mock.patch.object(DispatchInvoiceAudit.objects, "create") as audit,
              mock.patch.object(TallyInvoiceSyncJob.objects, "create") as create_job):
            scoped.return_value.filter.return_value.first.return_value = connection
            with self.assertRaisesMessage(ValidationError, "This invoice changed"):
                authority.hold_send_request(invoice, context, actor, "b" * 64)
            audit.assert_not_called()
            for _ in range(2):
                self.assertEqual(authority.hold_send_request(invoice, context, actor, digest),
                                 {"status": "WAITING_COMPANY_SETUP", "invoice": 12})
            self.assertEqual(audit.call_count, 2)
            self.assertEqual(audit.call_args.kwargs["details"], {
                "candidate_sha256": digest, "connection": 8, "revision": "dataset:7@3",
                "profile": {"voucher_class": "5%"},
            })
            create_job.assert_not_called()

    def test_invoice_business_review_preserves_equal_tax_rates_when_sending_preferences_change(self):
        from . import optional_execution_authority as authority
        from .invoice_setup_verification import _config_digest

        tax = {"ledger_id": 1, "ledger": "CGST", "kind": "CGST", "rate": "2.50"}
        saved = {"voucher_class": "5%", "tax_ledgers": [tax], "tally_stock_deduction_allowed": False}
        changed = {**saved, "tax_ledgers": [{**tax, "rate": "2.5"}], "tally_stock_deduction_allowed": True}
        connection = mock.Mock(accounting_config=changed)
        digest = _config_digest(mock.Mock(accounting_config=saved))
        with mock.patch.object(authority.TallyManagementAudit.objects, "filter") as audits:
            audits.return_value.order_by.return_value.values_list.return_value = [saved]
            self.assertTrue(authority._business_config_matches(connection, digest))
            connection.accounting_config = {**changed, "tax_ledgers": [{**tax, "rate": "3.5"}]}
            self.assertFalse(authority._business_config_matches(connection, digest))

    def test_managed_summary_exposes_verified_optional_result_without_provider_payload(self):
        job = TallyInvoiceSyncJob(invoice_snapshot={"operation": "OPTIONAL_SALES"})
        summary = TallyInvoiceSyncJobSerializer().get_reconciliation_details
        self.assertEqual(summary(job), {"managed_observation": True})

        job.reconciliation_details = {
            "verified": True,
            "creation_readback": {"optional": True, "master_id": 57},
            "creation_receipt": {"created": 1},
        }
        self.assertEqual(summary(job), {"managed_observation": True, "verified": True, "is_optional": True})

    def test_profile_reuses_accounting_configuration_but_not_the_frozen_invoice(self):
        from . import optional_execution_authority as authority

        profile = {"master_identities": {"customer": "party-one", "stock": "item"},
                   "accounting_config": {"voucher_class": "Standard"}, "invoice_representation": "INVENTORY",
                   "source_epoch": "epoch", "installation": "connector", "workspace_revision": "dataset:1@3"}
        second = {**profile, "master_identities": {"customer": "party-two", "stock": "item"}}
        self.assertEqual(authority._profile_key(profile), authority._profile_key(second))
        self.assertNotEqual(authority._profile_key(profile), authority._profile_key({**profile, "bill_wise": True}))
        second["master_identities"]["stock"] = "different-item"
        self.assertNotEqual(authority._profile_key(profile), authority._profile_key(second))

        job = TallyInvoiceSyncJob(invoice_id=8, invoice_snapshot={**profile, "controlled_execution_review": 12,
            "operation_profile": 12, "candidate_sha256": "frozen-draft"})
        connection = mock.Mock()
        with mock.patch.object(authority, "_profiles") as profiles:
            profiles.return_value.filter.return_value.filter.return_value.exists.return_value = False
            self.assertFalse(authority.approved_job(job, connection))
            profiles.return_value.filter.assert_called_once_with(pk=12)
            profiles.return_value.filter.return_value.filter.assert_any_call(details__candidates__contains={"8": "frozen-draft"})

    def test_bill_wise_test_set_reuses_installed_layout_without_counting_non_bill_wise_witness(self):
        from apps.orders.models import DispatchInvoice
        from . import optional_execution_authority as authority

        sample = {"master_identities": {"customer": "old", "stock": "stock"},
                  "accounting_config": {"sales_ledger_id": 8, "voucher_type_id": 9, "voucher_class": "GST"},
                  "invoice_representation": "INVENTORY", "source_epoch": "epoch",
                  "installation": "device", "workspace_revision": 3, "stock_allocation_review": 15,
                  "controlled_execution_review": 11, "bill_wise": False,
                  "installed_gst_item_invoice": {"reference_voucher_guid": "voucher", "reference_master_id": 1,
                                                "reference_voucher_date": "2026-12-10"}}
        witness = mock.Mock(pk=1, invoice_id=1, invoice_snapshot=sample)
        invoices = [mock.Mock(pk=pk) for pk in (2, 3)]
        rule = {"id": "interstate"}
        rule_config = {**sample["accounting_config"], "tax_ledgers": [{"kind": "IGST"}]}
        drafts = [{"snapshot": {**sample, "bill_wise": True, "sales_rule": rule}, "sha256": str(invoice.pk)}
                  for invoice in invoices]
        request = {"invoices": [2, 3], "operator_approved": True, "stock_effect_accepted": True,
                   "automatic": False, "witness_job": 1}
        with (mock.patch.object(TallyInvoiceSyncJob.objects, "filter") as jobs,
              mock.patch.object(DispatchInvoice.objects, "filter", return_value=invoices),
              mock.patch.object(authority, "approved_job", return_value=True),
              mock.patch.object(authority.company_onboarding, "active_scope", return_value={"onboarding_decision": 7}),
              mock.patch("apps.tally.sales_rules.scoped_config", return_value=rule_config),
              mock.patch("apps.tally.invoice_class_qualification.current", side_effect=lambda *args, **kwargs:
                         {"decision": 12} if kwargs.get("config_override") == rule_config else None),
              mock.patch.object(authority, "_draft", side_effect=drafts * 2),
              mock.patch.object(authority, "_check"),
              mock.patch.object(authority, "_record_profile") as record):
            jobs.return_value.first.return_value = witness
            authority.review_profile(mock.Mock(), mock.Mock(), mock.Mock(), request)
            details = record.call_args.args[2]
            self.assertTrue(details["profile"]["bill_wise"])
            self.assertEqual(details["class_review"], 12)
            self.assertNotIn("legacy_impact_sha256", details)
            with self.assertRaisesMessage(ValidationError, "Only a distinct"):
                authority.review_profile(mock.Mock(), mock.Mock(), mock.Mock(), {**request, "legacy_impact": {}})
            self.assertEqual(record.call_count, 1)

    def test_bill_wise_hold_names_the_rule_and_missing_stock_allocation(self):
        from .invoice_setup_verification import shipment_execution_message

        draft = {"bill_wise": True, "invoice_representation": "INVENTORY", "sales_rule": {"name": "Interstate Sales"}}
        self.assertIn("Interstate Sales needs company-level approval", shipment_execution_message(draft))
        self.assertIn("Verify the Tally stock location and batch", shipment_execution_message(draft))
        self.assertNotIn("Verify the Tally stock location and batch",
                         shipment_execution_message({**draft, "stock_allocation": {"godown": "Main Location"}}))

    def test_an_expired_first_claim_queues_a_read_without_replacing_the_invoice_job(self):
        from . import optional_execution_authority as authority

        job = mock.Mock(invoice_snapshot={"operation_profile": 12})
        context, connection = mock.Mock(), mock.Mock()
        approval = mock.Mock(pk=12)
        from datetime import date

        draft = {"snapshot": {"invoice_date": "2026-12-10", "accounting_config": {
            "sales_ledger_id": 8, "voucher_type_id": 9, "voucher_class": "GST"}}}
        with (mock.patch.object(authority, "decision", return_value=approval),
              mock.patch.object(authority, "_draft", return_value=draft),
              mock.patch.object(authority, "_check", side_effect=ValidationError("Expired", code="optional_evidence_stale")),
              mock.patch.object(authority, "_expectations"),
              mock.patch.object(authority, "_latest_result", return_value={"status": "EXPIRED"}),
              mock.patch.object(authority.company_onboarding, "active_scope", return_value={
                  "manual_customer_refresh": {"installation": "enrolled"}}),
              mock.patch.object(authority.fleet, "state_for"),
              mock.patch.object(authority, "active_request_administrator", return_value=True),
              mock.patch("apps.tally.invoice_setup_verification.queue") as queue):
            self.assertFalse(authority.refresh_queued(job, connection, context))
            queue.assert_called_once_with(job.invoice.dispatch_order, context, job.requested_by, 8, 9, "GST",
                                          legacy=True, voucher_date=date(2026, 12, 10))
            job.save.assert_not_called()

    def test_unfinished_installed_set_cannot_activate_routine_sending(self):
        from . import optional_execution_authority as authority

        request = {"qualification": 12, "acceptance_sha256": "a" * 64, "operator_approved": True}
        test_scope = mock.Mock(pk=12, details={"candidates": {str(pk): str(pk) for pk in range(1, 6)},
            "scope": 7, "profile": {}, "class_review": 9, "allocation_review": 8, "reference": {},
            "risk_acknowledged": True})
        with (mock.patch.object(authority.company_onboarding, "active_scope", return_value={"onboarding_decision": 7}),
              mock.patch.object(authority, "_profiles") as profiles,
              mock.patch.object(authority.TallyInvoiceSyncJob.objects, "filter", return_value=[]),
              mock.patch.object(authority, "_record_profile") as record):
            profiles.return_value.filter.return_value.filter.return_value.first.return_value = test_scope
            with self.assertRaisesMessage(ValidationError, "Complete all qualified test shipments"):
                authority.promote_profile(mock.Mock(), mock.Mock(), mock.Mock(), request)
            record.assert_not_called()

    def test_promotion_combines_distinct_verified_shipments_with_the_same_bill_profile(self):
        from . import optional_execution_authority as authority

        details = {"scope": 7, "profile": {"bill_wise": True}, "class_review": 9, "allocation_review": 8,
                   "reference": {"master_id": 32}, "risk_acknowledged": True, "witness_job": 1}
        one = mock.Mock(pk=12, details={**details, "candidates": {"11": "a", "12": "b"}})
        two = mock.Mock(pk=14, details={**details, "candidates": {"13": "c", "14": "d", "15": "e"}})
        jobs = [mock.Mock(invoice_id=int(invoice), tally_voucher_identifier=f"voucher-{invoice}",
                          invoice_snapshot={"operation_profile": group.pk, "candidate_sha256": digest},
                          reconciliation_details={"impact_sha256": "c" * 64})
                for group in (one, two) for invoice, digest in group.details["candidates"].items()]
        request = {"qualification": 12, "related_qualifications": [14],
                   "acceptance_sha256": "a" * 64, "operator_approved": True}
        with (mock.patch.object(authority.company_onboarding, "active_scope", return_value={"onboarding_decision": 7}),
              mock.patch.object(authority, "_profiles") as profiles,
              mock.patch.object(authority.TallyInvoiceSyncJob.objects, "filter", return_value=jobs),
              mock.patch.object(authority, "_record_profile") as record):
            candidates = profiles.return_value.filter.return_value
            candidates.filter.side_effect = lambda **query: mock.Mock(first=lambda: one) if "pk" in query else [two]
            authority.promote_profile(mock.Mock(), mock.Mock(), mock.Mock(), request)
            saved = record.call_args.args[2]
            self.assertTrue(saved["routine"])
            self.assertEqual(saved["related_qualifications"], [14])
            two.details["profile"] = {"bill_wise": False}
            with self.assertRaisesMessage(ValidationError, "same verified company"):
                authority.promote_profile(mock.Mock(), mock.Mock(), mock.Mock(), request)
            self.assertEqual(record.call_count, 1)

    def test_a_qualified_routine_profile_applies_to_a_subsequent_invoice(self):
        from . import optional_execution_authority as authority

        invoice, connection, context = mock.Mock(pk=42), mock.Mock(), mock.Mock()
        row = {"sha256": "new-draft", "snapshot": object(), "evidence": {"verified": {}}}
        profile = mock.Mock(details={"routine": True})
        with (mock.patch.object(authority, "runtime", return_value={"installation": "enrolled"}),
              mock.patch.object(authority.company_onboarding, "active_scope", return_value={"onboarding_decision": 7}),
              mock.patch.object(authority, "_reviews") as reviews,
              mock.patch.object(authority, "_profiles") as profiles,
              mock.patch.object(authority, "_draft", return_value=row),
              mock.patch.object(authority, "_profile_key", return_value={"class": "GST"}),
              mock.patch.object(authority, "_check") as check):
            exact = reviews.return_value.filter.return_value
            exact.exists.return_value = False
            exact.filter.return_value.first.return_value = None
            selected = profiles.return_value.filter.return_value
            routine = selected.filter.return_value
            routine.exists.return_value = True
            routine.filter.return_value.order_by.return_value.first.return_value = profile
            self.assertIs(authority.decision(invoice, connection, context), profile)
            check.assert_called_once_with(invoice, connection, context, row, fresh=False, lock=False, profile=profile)


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    TALLY_OUTBOUND_WRITES_ENABLED=False,
    TALLY_RULE_ENGINE_ENABLED=False,
    TALLY_TEST_IMPORT_ENABLED=True,
    TALLY_OPTIONAL_VOUCHER_ENABLED=True,
    TALLY_TEST_COMPANY_IDENTIFIERS=frozenset({"tally-a"}),
)
class OptionalVoucherSyncTests(test_approval.ApprovalReadinessTests):
    def setUp(self):
        super().setUp()
        self.optional_type = TallyVoucherType.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="vt-optional",
            name="Optional Sales",
            is_inventory_voucher=True,
            numbering_method="Automatic",
        )
        config = dict(self.connection.accounting_config)
        config["optional_voucher_enabled"] = True
        config["optional_voucher_type_id"] = self.optional_type.pk
        self.connection.accounting_config = config
        self.connection.is_test_company = True
        self.connection.verified_company_identifier = self.connection.external_id
        self.connection.test_connector_identifier = str(self.tally_agent.identifier)
        self.connection.save()

    def _approved_invoice(self):
        invoice = self.make_invoice()
        invoice.approved_tally_snapshot = _outbound_invoice_snapshot(
            invoice, self.connection, self.ledger_row
        )
        invoice.review_status = "APPROVED"
        invoice.save(update_fields=["review_status", "approved_tally_snapshot"])
        return invoice

    def _enqueue_optional(self, **overrides):
        invoice = overrides.pop("invoice", None) or self._approved_invoice()
        return invoice, enqueue_dispatch_invoice(
            invoice,
            self.admin,
            "MANUAL",
            self.connection,
            job_type=overrides.pop("job_type", "TEST_IMPORT"),
            confirmed_at=timezone.now(),
            sync_intent=overrides.pop("sync_intent", "OPTIONAL"),
        )

    def _claim(self):
        self.agent_credentials()
        return self.client.get(
            "/api/tally/connector/invoice-sync/",
            {"supports_invoice_reconciliation": "true"},
        )

    def _report(self, job, **overrides):
        body = {
            "status": "OPTIONAL_PENDING",
            "tally_company_identifier": self.connection.external_id,
            "tally_voucher_identifier": "voucher-guid",
            "tally_voucher_number": "OPT-1",
            "tally_voucher_date": "2026-11-12",
            "is_optional": True,
            "voucher_state": "OPTIONAL_PENDING",
        }
        body.update(overrides)
        self.agent_credentials()
        return self.client.post(
            f"/api/tally/connector/invoice-sync/{job.pk}/report/", body, format="json"
        )

    def test_optional_enqueue_freezes_policy_and_intent(self):
        _, job = self._enqueue_optional()

        self.assertIsNotNone(job)
        self.assertEqual(job.status, "QUEUED")
        self.assertEqual(job.sync_intent, "OPTIONAL")
        self.assertEqual(job.voucher_state, "UNKNOWN")
        self.assertEqual(job.invoice_snapshot["sync_intent"], "OPTIONAL")
        self.assertEqual(job.invoice_snapshot["optional_voucher"], "Optional Sales")
        frozen = job.invoice_snapshot["accounting_config"]
        self.assertEqual(frozen["voucher_type"], "Optional Sales")
        self.assertEqual(frozen["voucher_type_id"], self.optional_type.pk)

    def test_optional_pending_report_stores_guid_and_voucher_number(self):
        _, job = self._enqueue_optional()
        job.reconciliation_only = True
        job.save(update_fields=["reconciliation_only"])
        self.assertEqual(self._claim().data["job"]["id"], job.pk)

        response = self._report(job)

        self.assertEqual(response.status_code, 200, response.data)
        job.refresh_from_db()
        self.assertEqual(job.status, "OPTIONAL_PENDING")
        self.assertEqual(job.voucher_state, "OPTIONAL_PENDING")
        self.assertEqual(job.reconciliation_status, "OPTIONAL_PENDING")
        self.assertEqual(job.tally_voucher_identifier, "voucher-guid")
        self.assertEqual(job.tally_voucher_number, "OPT-1")
        self.assertIsNone(job.verified_at)

    def test_optional_pending_requires_optional_readback_evidence(self):
        _, job = self._enqueue_optional()
        job.reconciliation_only = True
        job.save(update_fields=["reconciliation_only"])
        self._claim()

        for bad in (
            {"is_optional": False},
            {"voucher_state": "REGULAR_VERIFIED"},
            {"tally_voucher_identifier": ""},
        ):
            response = self._report(job, **bad)
            self.assertEqual(response.status_code, 400, (bad, response.data))

        job.refresh_from_db()
        self.assertEqual(job.status, "CLAIMED")
        self.assertEqual(job.voucher_state, "UNKNOWN")

    def test_optional_cannot_be_finalized_without_reconciliation(self):
        _, job = self._enqueue_optional()
        self.assertIsNone(self._claim().data["job"])
        job.status = "CLAIMED"
        job.claimed_by = str(self.tally_agent.identifier)
        job.claim_expires_at = timezone.now() + timedelta(minutes=1)
        job.save()

        response = self._report(
            job, status="SYNCED", voucher_state="REGULAR_VERIFIED", is_optional=False
        )

        self.assertEqual(response.status_code, 400, response.data)
        job.refresh_from_db()
        self.assertEqual(job.status, "CLAIMED")
        self.assertIsNone(job.verified_at)

    def test_optional_pending_blocks_duplicate_import_for_same_invoice(self):
        invoice, job = self._enqueue_optional()
        job.reconciliation_only = True
        job.save(update_fields=["reconciliation_only"])
        self._claim()
        self.assertEqual(self._report(job).status_code, 200)

        again = enqueue_dispatch_invoice(
            invoice,
            self.admin,
            "MANUAL",
            self.connection,
            job_type="TEST_IMPORT",
            confirmed_at=timezone.now(),
            sync_intent="OPTIONAL",
        )

        self.assertEqual(again.pk, job.pk)
        self.assertIsNone(self._claim().data["job"])
        again.refresh_from_db()
        self.assertEqual(again.status, "OPTIONAL_PENDING")
        self.assertEqual(TallyInvoiceSyncJob.objects.filter(invoice=invoice).count(), 1)

    def test_optional_pending_records_no_verified_sale_effect(self):
        before = TallyVoucher.objects.count()
        _, job = self._enqueue_optional()
        job.reconciliation_only = True
        job.save(update_fields=["reconciliation_only"])
        self._claim()
        self.assertEqual(self._report(job).status_code, 200)

        job.refresh_from_db()
        self.assertIsNone(job.verified_at)
        self.assertEqual(job.reconciliation_status, "OPTIONAL_PENDING")
        self.assertEqual(TallyVoucher.objects.count(), before)
        self.assertFalse(TallyInvoiceSyncJob.objects.filter(
            pk=job.pk, voucher_state="REGULAR_VERIFIED"
        ).exists())

    def test_optional_requires_authorized_test_connection(self):
        invoice = self._approved_invoice()

        with self.assertRaises(ValidationError):
            enqueue_dispatch_invoice(
                invoice,
                self.admin,
                "MANUAL",
                self.connection,
                job_type="STANDARD",
                confirmed_at=timezone.now(),
                sync_intent="OPTIONAL",
            )

        with self.settings(TALLY_OPTIONAL_VOUCHER_ENABLED=False):
            with self.assertRaises(ValidationError):
                enqueue_dispatch_invoice(
                    invoice,
                    self.admin,
                    "MANUAL",
                    self.connection,
                    job_type="TEST_IMPORT",
                    confirmed_at=timezone.now(),
                    sync_intent="OPTIONAL",
                )

        self.assertFalse(TallyInvoiceSyncJob.objects.filter(invoice=invoice).exists())
