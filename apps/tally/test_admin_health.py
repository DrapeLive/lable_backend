import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event
from time import perf_counter
from unittest import mock, skipUnless
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection
from django.test import override_settings
from django.utils import timezone

from apps.tally.catalogue_test_fixtures import size_chart
from apps.business.datasets import advance_workspace_revision, commercial_operation
from apps.business.historical_ownership import canonical_digest
from apps.business.models import Brand
from apps.business.test_dataset_operating_context import user
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.items.models import Item
from apps.orders.models import DispatchInvoice

from . import test_financial_capture, test_fleet
from .admin_health import HealthProjection
from .models import (
    TallyFleetState, TallyInvoiceSyncJob, TallyLedgerSyncJob, TallyManagementAudit,
    TallyOutstandingSnapshot, TallyStockMaster, TallyStockMasterConfiguration, TallySyncRun, TallyVoucherType,
)
from .test_activation import ActivationFixture


def read_during_change(case, action, change, *, brand_id):
    entered, release = Event(), Event()
    collect = HealthProjection.collect

    def hold(projection):
        if projection.company.pk == brand_id:
            entered.set()
            case.assertTrue(release.wait(20), "Independent writer did not finish.")
        return collect(projection)

    def read():
        close_old_connections()
        try:
            return action()
        finally:
            close_old_connections()

    lock_time = []

    def trace(execute, sql, params, many, context):
        started = perf_counter()
        result = execute(sql, params, many, context)
        if "business_brand" in sql and "FOR UPDATE" in sql:
            lock_time.append(round((perf_counter() - started) * 1000, 3))
        return result

    with mock.patch.object(HealthProjection, "collect", hold), ThreadPoolExecutor(max_workers=1) as worker:
        pending = worker.submit(read)
        try:
            case.assertTrue(entered.wait(20))
            started = perf_counter()
            with connection.execute_wrapper(trace):
                changed = change()
            timing = {"writer_ms": round((perf_counter() - started) * 1000, 3),
                      "writer_brand_lock_ms": lock_time}
        finally:
            release.set()
        return pending.result(timeout=20), changed, timing


class AdminHealthTests(ActivationFixture):
    url = "/api/tally/diagnostics/"
    make_capture = test_financial_capture.FinancialCaptureTests.make_capture
    start = test_financial_capture.FinancialCaptureTests.start
    connector_post = test_financial_capture.FinancialCaptureTests.connector_post
    row = test_financial_capture.FinancialCaptureTests.row
    batch = test_financial_capture.FinancialCaptureTests.batch
    endpoint = test_financial_capture.FinancialCaptureTests.endpoint
    fleet_url = test_fleet.FleetTests.fleet_url
    clear = test_fleet.FleetTests.clear
    admin_fleet = test_fleet.FleetTests.admin_fleet
    post = test_fleet.FleetTests.post
    operate = test_fleet.FleetTests.operate
    initialize = test_fleet.FleetTests.initialize
    acknowledge = test_fleet.FleetTests.acknowledge

    def setUp(self):
        super().setUp()
        self.first.refresh_from_db()
        self.as_of = timezone.now() - timedelta(minutes=30)

    def read(self, *, actor=None, query=None, at=None, finding=None, status=200):
        response = self.admin_api(actor).get(
            f"{self.url}{finding}/" if finding else self.url, {"page_size": 50, **(query or {})},
            **(at if at is not None else headers(self.brand)),
        )
        self.assertEqual(response.status_code, status, response.data)
        if status == 200:
            self.assertEqual(response["Cache-Control"], "private, no-store")
        return response

    def evidence(self, data, reason, entity, severity, route, effect):
        row = next((row for row in data["results"] if row["reason"] == reason and row["entity_id"] == entity), None)
        self.assertIsNotNone(row, [row["reason"] for row in data["results"]])
        self.assertEqual((row["severity"], row["destination"], row["operational_effect"]), (severity, route, effect))
        self.assertEqual((row["brand_id"], row["dataset_id"], row["connection_id"], row["workspace_revision"]),
                         (self.brand.pk, self.a.pk, self.first.pk, 1))
        self.assertEqual(row["company_guid"], self.first.external_id)
        self.assertTrue(row["guidance"])
        self.assertEqual(len(row["id"]), 64)
        self.assertEqual(len(row["evidence_fingerprint"]), 64)
        return row

    def preservation(self):
        self.stock.refresh_from_db()
        return {
            "physical_stock": self.stock.stock, "price": str(self.stock.item_variant.item.price),
            "approval": canonical_digest(DispatchInvoice.objects.get(pk=self.invoice.pk).approved_tally_snapshot),
            "invoices": list(TallyInvoiceSyncJob.objects.order_by("pk").values(
                "id", "customer_id", "order_id", "status", "tally_voucher_identifier", "reconciliation_details")),
            "ledgers": TallyLedgerSyncJob.objects.count(),
            "audits": TallyManagementAudit.objects.count(),
            "snapshots": list(TallyOutstandingSnapshot.objects.order_by("pk").values_list("pk", "status")),
            "fleet": canonical_digest(list(TallyFleetState.objects.order_by("pk").values_list("pause", flat=True))),
        }

    def fixture_mapping(self, *, hsn="", category="Synthetic menswear", verified=True):
        item = Item.objects.create(brand=self.brand, name=category, item_type=size_chart(self.brand, category), price="31.00")
        master = TallyStockMaster.objects.create(company=self.brand, connection=self.first, name=category,
            external_id=str(uuid4()), hsn=hsn, unit="pcs", last_seen_at=self.as_of, verified_at=self.as_of)
        master.guid = master.external_id
        master.save(update_fields=["guid"])
        TallyStockMasterConfiguration.objects.create(company=self.brand, connection=self.first, category=item.size_chart_key,
            description=category, hsn="6105", unit="pcs", verified_stock_master=master,
            verified_tally_identity=master.external_id, mapping_status="VERIFIED" if verified else "UNVERIFIED")
        return item, master

    def test_proactive_findings_identity_source_correction_and_recurrence(self):
        master_run = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=1, source_snapshot_at=self.as_of, started_at=self.as_of - timedelta(seconds=30),
            completed_at=self.as_of + timedelta(seconds=30), status="COMPLETED")
        voucher = TallyVoucherType.objects.create(company=self.brand, connection=self.first, name="Synthetic Sales",
            external_id=str(uuid4()), is_inventory_voucher=True, last_seen_at=self.as_of)
        self.first.accounting_config = {"voucher_type_id": voucher.pk, "voucher_type": voucher.name,
                                       "tax_ledgers": [{"ledger_id": 999999, "rate": "5"}]}
        self.first.save(update_fields=["accounting_config"])
        item, stock = self.fixture_mapping()
        unverified, _ = self.fixture_mapping(category="Unverified", verified=False)
        customer = Customer.objects.create(company=self.brand, dataset=self.a, name="No verified ledger")
        self.job.status, self.job.error_code = "NEEDS_REVIEW", "OUTCOME_UNKNOWN"
        self.job.save(update_fields=["status", "error_code"])
        before = self.preservation()
        listing = self.read(query={"feature": "accounting"}).data
        checks = [
            self.evidence(listing, "voucher_numbering_unverified", self.first.pk, "blocking", "accounting", "invoice_configuration"),
            self.evidence(listing, "stock_master_hsn_invalid", item.pk, "blocking", "stock", "tally_dispatch"),
            self.evidence(listing, "tax_ledger_unverified", self.first.pk, "blocking", "accounting", "invoice_configuration"),
            self.evidence(listing, "stock_mapping_unverified", unverified.pk, "blocking", "stock", "tally_dispatch"),
            self.evidence(listing, "customer_ledger_not_verified", customer.pk, "blocking", "customers", "tally_dispatch"),
        ]
        self.assertEqual(checks[1]["evidence"]["reference"]["run_id"], master_run.pk)
        unknown = self.evidence(self.read(query={"feature": "invoice"}).data, "OUTCOME_UNKNOWN",
                               self.invoice.pk, "blocking", "invoice", "invoice_reconciliation")
        self.assertNotIn("retry", unknown["guidance"].lower())
        self.assertEqual(unknown["evidence"]["reference"]["job_id"], self.job.pk)
        original = self.read(finding=checks[1]["id"], query={"entity_type": "item", "entity_id": item.pk}).data["finding"]
        self.assertEqual(original, checks[1])
        preview = self.admin_api().get(f"/api/tally/connections/{self.first.pk}/accounting-readiness/",
                                       {"preview": "true"}, **headers(self.brand))
        self.assertEqual(preview.status_code, 200, preview.data)
        self.assertIn("voucher_numbering_unverified", {row["code"] for row in preview.data["issues"]})
        with mock.patch("apps.tally.views.accounting_config_readiness", return_value={"ready": True, "issues": []}):
            ready_preview = self.admin_api().get(f"/api/tally/connections/{self.first.pk}/accounting-readiness/",
                                                 {"preview": "true"}, **headers(self.brand))
        self.assertEqual(ready_preview.status_code, 200, ready_preview.data)
        self.assertTrue(ready_preview.data["ready"])
        self.assertEqual(self.first.accounting_config_state,
                         type(self.first).objects.get(pk=self.first.pk).accounting_config_state)
        self.assertEqual(self.preservation(), before)
        stock.hsn = "6105"
        stock.save(update_fields=["hsn"])
        self.read(finding=original["id"], query={"entity_type": "item", "entity_id": item.pk}, status=404)
        recovered = self.read(query={"entity_type": "item", "entity_id": item.pk}).data
        self.assertNotIn(original["reason"], [row["reason"] for row in recovered["results"]])
        stock.hsn = "invalid"
        stock.save(update_fields=["hsn"])
        recurring = self.read(finding=original["id"], query={"entity_type": "item", "entity_id": item.pk}).data["finding"]
        self.assertEqual(recurring["id"], original["id"])
        self.assertNotEqual(recurring["evidence_fingerprint"], original["evidence_fingerprint"])
        pinned = headers(self.brand)
        advance_workspace_revision(tenant=self.brand, expected_revision=1)
        self.read(at=pinned, finding=original["id"], status=409)
        self.read(finding=original["id"], status=404)
        self.assertEqual(self.preservation(), before)
        print("PHASE11A_PROACTIVE " + json.dumps({
            "findings": [*checks, unknown], "original": original, "corrected_source_status": 404,
            "recurrence": recurring, "stale_generation": 409, "new_generation_old_finding": 404,
            "corrective_accounting_preview": {"http": preview.status_code, "configuration_and_audits_unchanged": True},
            "preservation_unchanged": True, "physical_stock": before["physical_stock"], "approval_hash": before["approval"],
            "additional_accounting_jobs": 0, "outbound_accounting_operations": 0,
        }, default=str), flush=True)

    def test_authorization_and_closed_workspace(self):
        outside = Brand.objects.create(name="Foreign fixture tenant")
        foreign = user(outside, "phase11a-foreign")
        unassigned = user(self.brand, "phase11a-unassigned", role="AGENT")
        platform = user(outside, "phase11a-platform")
        get_user_model().objects.filter(pk=platform.pk).update(is_superuser=True)
        platform.refresh_from_db()
        self.read()
        self.read(actor=platform, query={"company": self.brand.pk})
        self.read(actor=platform, status=400)
        self.read(actor=self.agent.user, status=403)
        self.read(actor=unassigned, status=403)
        self.read(actor=foreign, query={"company": self.brand.pk}, status=403)
        disabled = user(self.brand, "phase11a-disabled")
        get_user_model().objects.filter(pk=disabled.pk).update(is_active=False)
        self.read(actor=disabled, status=403)
        revoked = user(self.brand, "phase11a-revoked")
        get_user_model().objects.filter(pk=revoked.pk).update(brand=None)
        self.read(actor=revoked, status=403)
        Brand.objects.filter(pk=self.brand.pk).update(commercial_pause_id=uuid4())
        maintenance = self.read(query={"feature": "switching"}).data
        self.assertIn("COMMERCIAL_MAINTENANCE", {row["reason"] for row in maintenance["results"]})
        Brand.objects.filter(pk=self.brand.pk).update(commercial_pause_id=None)
        self.retire_current(self.first, 1)
        self.first.refresh_from_db()
        self.a.refresh_from_db()
        self.assertIsNotNone(self.first.retired_at)
        self.assertEqual(self.a.status, "ARCHIVED")
        close_scope = headers(self.brand)
        closed = self.read(at=close_scope).data
        self.assertEqual([row["reason"] for row in closed["results"]], ["NO_OPERATIONAL_WORKSPACE"])
        self.read(at=close_scope, query={"dataset": self.a.pk}, status=404)
        self.read(at=close_scope, query={"connection": self.first.pk}, status=404)
        print("PHASE11A_AUTH " + json.dumps({"tenant": 200, "explicit_platform": 200, "unscoped_platform": 400,
            "assigned_agent": 403, "unassigned_agent": 403, "foreign": 403, "disabled": 403, "revoked": 403,
            "closed": closed["results"], "archived_dataset": 404, "retired_connection": 404,
            "maintenance": True}), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires disposable PostgreSQL financial and fleet rehearsal")
    @override_settings(TALLY_SYNTHETIC_FLEET_ENABLED=True, TALLY_FINANCIAL_STALE_MINUTES=15)
    def test_financial_and_fleet_reads_preserve_prior_sources(self):
        master = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=1, source_snapshot_at=self.as_of - timedelta(days=1),
            completed_at=self.as_of - timedelta(hours=1), status="COMPLETED")
        verified = self.start()
        self.assertEqual(self.batch(verified, [self.row()]).status_code, 200)
        self.assertEqual(self.endpoint(verified, "finalize").status_code, 200)
        failed = self.start()
        self.assertEqual(self.endpoint(failed, "fail").status_code, 200)
        financial = self.read(query={"feature": "financial"}).data
        finding = self.evidence(financial, "capture_failed", "outstanding", "warning", "financial", None)
        proof = finding["evidence"]["reference"]
        self.assertEqual(proof["attempt_id"], failed[0])
        self.assertEqual(proof["retained_capture"]["capture_id"], verified[0])
        self.assertIn("retained", finding["problem"])
        unsupported = self.start(capture_type="LEDGER_BALANCE", transport="ODBC", completeness="UNSUPPORTED")
        self.assertEqual(self.endpoint(unsupported, "finalize").status_code, 409)
        transport = self.evidence(self.read(query={"feature": "financial"}).data,
                                  "unsupported_transport", "ledger_balance", "warning", "financial", None)
        self.assertEqual(transport["evidence"]["availability"], "UNSUPPORTED")
        self.assertEqual(self.read(query={"feature": "connector"}).data["scheduling"]["last_verified_master_publication"],
                         master.completed_at)
        new = self.start()
        self.assertEqual(self.batch(new, [self.row("97000.00")]).status_code, 200)
        finance_query = {"feature": "financial", "entity_type": "financial_stream", "entity_id": "outstanding"}
        old_finance, publishing, financial_race = read_during_change(
            self, lambda: self.read(query=finance_query), lambda: self.endpoint(new, "finalize"), brand_id=self.brand.pk)
        self.assertEqual(publishing.status_code, 200, publishing.data)
        old_source = next(row for row in old_finance.data["results"] if row["reason"] == "stale")
        new_source = next(row for row in self.read(query=finance_query).data["results"] if row["reason"] == "stale")
        self.assertEqual(old_source["evidence"]["reference"]["retained_capture"]["capture_id"], verified[0])
        self.assertEqual(new_source["evidence"]["reference"]["retained_capture"]["capture_id"], new[0])
        one, two = self.initialize(2)
        pause = self.admin_fleet("pause", purpose="MAINTENANCE").data["pause"]
        self.assertEqual(self.acknowledge(one, pause, {**self.clear, "ledger": "REPORT_PENDING"}).status_code, 200)
        before = self.preservation()
        held = self.read(query={"feature": "fleet"}).data
        pending = self.evidence(held, "REPORT_PENDING", one["installation"], "blocking", "sync", "fleet_drain")
        absent = self.evidence(held, "INSTALLATION_ACK_MISSING", two["installation"], "blocking", "sync", "fleet_drain")
        self.assertEqual(pending["cycle"], pause)
        self.assertEqual(pending["evidence"]["reference"]["blocker_record"], "ledger")
        self.assertEqual(self.preservation(), before)

        def new_pause():
            self.assertEqual(self.admin_fleet("resume", pause=pause).status_code, 200)
            return self.admin_fleet("pause", purpose="RETIREMENT")

        old_fleet, paused, fleet_race = read_during_change(
            self, lambda: self.read(query={"feature": "fleet"}), new_pause, brand_id=self.brand.pk)
        self.assertEqual(paused.status_code, 200)
        new_missing = self.evidence(self.read(query={"feature": "fleet"}).data, "INSTALLATION_ACK_MISSING",
                                    two["installation"], "blocking", "sync", "fleet_drain")
        self.assertEqual(self.evidence(old_fleet.data, "INSTALLATION_ACK_MISSING", two["installation"],
                                      "blocking", "sync", "fleet_drain"), absent)
        self.assertNotEqual(new_missing["id"], absent["id"])
        self.read(finding=absent["id"], status=404)
        print("PHASE11A_FINANCE_FLEET " + json.dumps({"failed_retained": finding, "unsupported": transport,
            "missing_ack": absent, "pending_report": pending, "original_financial_capture": verified[0],
            "financial_publication_overlap": {**financial_race, "before": old_source, "after": new_source},
            "pause_overlap": {**fleet_race, "old": absent, "new": new_missing},
            "verified_master_retained_after_financial_capture": master.pk,
            "preservation_unchanged": True, "outbound_accounting_operations": 0}, default=str), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires disposable PostgreSQL lock checks")
    def test_diagnostic_snapshot_and_bounded_query_counts(self):
        measurements = []
        for population in (10, 100, 750):
            current = Customer.objects.filter(company=self.brand).count()
            Customer.objects.bulk_create([Customer(company=self.brand, dataset=self.a, name=f"Bench {index}")
                                          for index in range(current, population)])
            sql = []
            def trace(execute, query, params, many, context):
                sql.append(query)
                return execute(query, params, many, context)
            started = perf_counter()
            with connection.execute_wrapper(trace):
                response = self.read()
            elapsed = round((perf_counter() - started) * 1000, 3)
            self.assertFalse(any("FOR UPDATE" in query for query in sql))
            self.assertLess(len(sql), 90)
            measurements.append({"customers": population, "queries": len(sql), "bytes": len(response.content), "ms": elapsed,
                                 "brand_row_locks": 0, "sample": response.data["coverage"]})
        self.assertLessEqual(max(row["queries"] for row in measurements) - min(row["queries"] for row in measurements), 3)
        scoped = headers(self.brand)

        read, order, order_timing = read_during_change(self, lambda: self.read(at=scoped),
            lambda: self.admin_api().post("/api/orders/", {"customer": self.customer.pk, "agent": self.agent.pk},
                                          format="json", **scoped), brand_id=self.brand.pk)
        self.assertEqual(order.status_code, 201, order.data)
        self.assertEqual(read.status_code, 200)
        checking_admin = user(self.brand, "phase11a-concurrent-revoke")

        def revoke():
            with commercial_operation(self.brand.pk):
                get_user_model().objects.filter(pk=checking_admin.pk).update(brand=None)

        old_access, _, revoke_timing = read_during_change(self, lambda: self.read(actor=checking_admin),
                                                        revoke, brand_id=self.brand.pk)
        self.read(actor=checking_admin, status=403)
        self.assertEqual(old_access.data["workspace"]["workspace_revision"], 1)
        item, stock = self.fixture_mapping()
        item_query = {"feature": "accounting", "entity_type": "item", "entity_id": item.pk}

        def valid_hsn():
            with commercial_operation(self.brand.pk):
                TallyStockMaster.objects.filter(pk=stock.pk).update(hsn="6105")

        prior_hsn, _, evidence_timing = read_during_change(self, lambda: self.read(query=item_query),
                                                          valid_hsn, brand_id=self.brand.pk)
        old_finding = prior_hsn.data["results"][0]
        self.assertEqual(old_finding["reason"], "stock_master_hsn_invalid")
        self.read(finding=old_finding["id"], query=item_query, status=404)
        outside = Brand.objects.create(name="Independent diagnostic tenant")
        other_admin = user(outside, "phase11a-independent")

        def advance():
            other = self.read(actor=other_admin, at=headers(outside))
            advance_workspace_revision(tenant=self.brand, expected_revision=1)
            return other

        old_generation, other, generation_timing = read_during_change(self, lambda: self.read(at=scoped),
                                                                      advance, brand_id=self.brand.pk)
        self.assertEqual(other.data["workspace"]["company_id"], outside.pk)
        self.assertEqual(old_generation.data["workspace"]["workspace_revision"], 1)
        self.read(at=scoped, status=409)
        print("PHASE11A_PERFORMANCE " + json.dumps({"measurements": measurements, "overlap": {
            "order": {**order_timing, "order_created_before_snapshot_release": 201, "diagnostic_status": 200},
            "revocation": {**revoke_timing, "snapshot": 200, "new_request": 403},
            "changed_source": {**evidence_timing, "old_source": old_finding, "new_detail": 404},
            "workspace": {**generation_timing, "snapshot_generation": 1, "new_stale_request": 409, "independent_brand": 200},
        }}, default=str), flush=True)
