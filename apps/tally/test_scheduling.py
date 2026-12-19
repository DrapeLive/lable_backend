import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest import mock, skipUnless

from django.test import SimpleTestCase, override_settings
from django.db import close_old_connections, connection
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.exceptions import IrreversibleError
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.business.datasets import advance_workspace_revision, operating_context
from apps.business.test_phase_one_cutover import headers

from . import scheduling
from .models import TallyAgent, TallyLedgerSyncJob, TallyOutstandingSnapshot, TallySyncRequest, TallySyncRun
from .services import canonical_hash
from .test_activation import ActivationFixture


class SchedulePolicyTests(SimpleTestCase):
    def test_named_ledger_verification_resumes_at_the_normal_interval(self):
        completed = timezone.now()
        due = scheduling.next_due(360, completed, completed=completed, failure="verification_pending", attempt=25)
        self.assertEqual(due, (completed + timedelta(seconds=360), None))
        self.assertEqual(scheduling.next_due(None, completed, completed=completed, failure="verification_pending"), (None, None))

    def test_prepared_count_only_checkpoint_has_full_capture_diagnostics(self):
        from .master_sync import ACTUAL_SETUP, MASTER, checkpoint_diagnostics

        run = SimpleNamespace(source_snapshot_at=timezone.now(), snapshot=SimpleNamespace(reconciliation={
            "preparation_only": True, MASTER: {"components": {"ledgers": {"records": 1}}},
        }))
        row = SimpleNamespace(component="ledgers", source={"version": ACTUAL_SETUP},
                              baseline=run, publication=run, cursor=0, recovery_reason="")
        with mock.patch("apps.tally.master_sync._rows") as rows:
            rows.return_value.select_related.return_value.defer.return_value = [row]
            result = checkpoint_diagnostics(SimpleNamespace(pk=1), 1)["ledgers"]
        self.assertEqual((result["strategy"], result["initial"]), ("FULL", True))
        self.assertEqual(result["last_observed"], run.source_snapshot_at)

    def test_capabilities_and_independent_times(self):
        now = timezone.now()
        values = {"invoice_poll": 30, "ledger_poll": 90, "master": 300, "outstanding": 300,
                  "ledger_balance": 300, "voucher_history": 300, "optional_observation": 60,
                  "reconciliation_observation": 120, "full_verification": None}
        self.assertEqual(scheduling.validate_intervals(values, set(values) - {"full_verification"}), values)
        due = {name: scheduling.next_due(interval, now, completed=now)[0] for name, interval in values.items()}
        self.assertEqual(due["invoice_poll"], now + timedelta(seconds=30))
        self.assertEqual(due["ledger_poll"], now + timedelta(seconds=90))
        self.assertIsNone(due["full_verification"])
        self.assertEqual(scheduling.next_due(120, now, completed=now)[0], now + timedelta(seconds=120))
        for invalid in (-1, 0, 29, 604801, "30", True, 30.0):
            with self.subTest(invalid=invalid), self.assertRaises(ValidationError):
                scheduling.validate_intervals({"invoice_poll": invalid}, {"invoice_poll"})
        with self.assertRaises(ValidationError):
            scheduling.validate_intervals({"voucher_history": 300}, {"master"})
        print("PHASE10A_POLICY " + json.dumps({"intervals": values, "completed_at": now,
            "due": due, "unsupported_voucher_configuration_rejected": True}, default=str), flush=True)


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires disposable PostgreSQL lease tests")
class SchedulingTests(ActivationFixture):
    claim_url = "/api/tally/connector/sync-requests/"
    admin_url = "/api/tally/sync-requests/"

    def test_master_status_preserves_last_good_and_independent_balance_coverage(self):
        now = timezone.now()
        scope = {"company": self.brand, "connection": self.first, "workspace_revision": 1}
        TallySyncRequest.objects.create(**scope, status="COMPLETED", claimed_at=now, completed_at=now)
        TallySyncRequest.objects.create(**scope, status="FAILED", claimed_at=now + timedelta(seconds=1),
            completed_at=now + timedelta(seconds=2), scheduling={"failure": "provider_unavailable"})
        TallySyncRequest.objects.create(**scope, status="COMPLETED", claimed_at=now + timedelta(seconds=3),
            completed_at=now + timedelta(seconds=4), scheduling={"synthetic_accounting": True})
        with self.settings(TALLY_SYNTHETIC_ACCOUNTING_ENABLED=False):
            diagnostics = scheduling.master_diagnostics(self.first, None, now + timedelta(seconds=5))
        self.assertEqual(diagnostics["last_verified_success"], now)
        self.assertEqual(diagnostics["failure"], "provider_unavailable")
        lines = scheduling.synchronization_status(self.first, diagnostics)
        self.assertIn("Independent financial balance coverage unavailable.", lines)
        self.assertIn("Last completed master attempt failed · provider_unavailable", lines)

    def scope_key(self):
        return f"{self.brand.pk}:{operating_context(self.brand.pk).event_scope}"

    def claim(self, token=None, **extra):
        return self.connector_api(token or self.token).get(self.claim_url, {
            "tally_company_identifier": self.first.external_id, "supports_master_schedule": "true", **extra,
        }, **headers(self.brand))

    def queue(self):
        return self.admin_api().post(self.admin_url, {"connection": self.first.pk}, format="json", **headers(self.brand))

    def concurrent_requests(self, operation):
        start = Barrier(2)

        def request():
            close_old_connections()
            try:
                start.wait(15)
                return operation()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as workers:
            first, second = workers.submit(request), workers.submit(request)
            return first.result(timeout=30), second.result(timeout=30)

    def post(self, path, payload=None, *, lease=None, token=None, workspace=None):
        scope = workspace or headers(self.brand)
        return self.connector_api(token or self.token).post(path, payload or {}, format="json", **scope,
            **({"HTTP_X_TALLY_WORK_LEASE": lease["lease"]} if lease else {}))

    def start(self, lease=None, *, token=None):
        body = {"tally_company_identifier": self.first.external_id,
            "source_snapshot_at": (timezone.now() + timedelta(seconds=1)).isoformat(),
            "expected_batches": 1, "total_ledger_count": 0}
        if lease:
            body["sync_request_id"] = lease["id"]
        return self.post("/api/tally/sync/start/", body, lease=lease, token=token)

    def preserve(self):
        self.stock.refresh_from_db()
        self.invoice.refresh_from_db()
        self.job.refresh_from_db()
        return {"stock": self.stock.stock, "price": str(self.variant.item.price),
                "customer": self.customer.pk, "order": self.order.pk, "shipment": self.invoice.dispatch_order_id,
                "invoice": canonical_hash(self.invoice.approved_tally_snapshot),
                "claim": canonical_hash(self.job.reconciliation_details), "voucher": self.voucher.pk,
                "invoice_jobs": type(self.job).objects.filter(company=self.brand).count(),
                "ledger_jobs": TallyLedgerSyncJob.objects.filter(company=self.brand).count()}

    def test_startup_manual_priority_competing_claims_and_exact_acknowledgment(self):
        startup = self.claim()
        self.assertEqual(startup.status_code, 200, startup.data)
        self.assertIsNone(startup.data["request"])
        self.assertIsNone(startup.data["scheduling"]["next_due_at"])
        before = self.preserve()
        inactive = self.queue()
        actor = type(self.admin).objects.filter(pk=self.admin.pk)
        actor.update(is_active=False)
        held_by_membership = self.claim()
        actor.update(is_active=True)
        self.assertIsNone(held_by_membership.data["request"])
        self.assertEqual(held_by_membership.data["scheduling"]["blocked_reason"], "request_administrator_inactive")
        self.assertEqual(TallySyncRequest.objects.get(pk=inactive.data["id"]).status, "FAILED")
        with override_settings(TALLY_SCHEDULE_INTERVALS={self.scope_key(): {"master": 600, "ledger_poll": 90, "invoice_poll": 30}}):
            leader, duplicate = self.concurrent_requests(self.queue)
            self.assertEqual(sorted((leader.status_code, duplicate.status_code)), [200, 201])
            self.assertEqual(leader.data["id"], duplicate.data["id"])
            first, second = self.concurrent_requests(self.claim)
            self.assertEqual((first.status_code, second.status_code), (200, 200))
            winning, blocked = sorted((first.data, second.data), key=lambda x: x["request"] is None)
            lease = winning["request"]
            self.assertEqual(lease["id"], leader.data["id"])
            self.assertIsNone(blocked["request"])
            self.assertEqual(blocked["scheduling"]["request_state"], "RUNNING")
            self.assertEqual(self.start().status_code, 409)
            stolen = {**lease, "lease": "another-installation"}
            self.assertEqual(self.start(stolen).status_code, 403)
            started = self.start(lease)
            self.assertEqual(started.status_code, 201, started.data)
            sync = "/api/tally/sync/" + str(started.data["sync_id"])
            self.assertEqual(self.post(sync + "/ledgers/", {"batch_index": 0, "ledgers": []}, lease=lease).status_code, 200)
            timed_out = self.post(sync + "/finalize/")
            self.assertEqual(timed_out.status_code, 403)
            actor.update(is_active=False)
            revoked_membership = self.post(sync + "/finalize/", lease=lease)
            actor.update(is_active=True)
            self.assertEqual(revoked_membership.status_code, 403)
            with mock.patch("apps.tally.scheduling.finish_request", side_effect=RuntimeError("injected acknowledgment failure")):
                rolled_back = self.post(sync + "/finalize/", lease=lease)
            self.assertEqual(rolled_back.status_code, 500)
            self.assertEqual(TallySyncRun.objects.get(sync_id=started.data["sync_id"]).status, "RUNNING")
            self.assertEqual(TallySyncRequest.objects.get(pk=lease["id"]).status, "CLAIMED")
            self.assertEqual(self.post(sync + "/finalize/", lease=lease).status_code, 200)
            ack = self.post(self.claim_url + str(lease["id"]) + "/report/", {"status": "COMPLETED"}, lease=lease)
            self.assertEqual(ack.status_code, 200, ack.data)
            self.assertEqual(ack.data["status"], "COMPLETED")
            self.assertEqual(self.post(sync + "/finalize/", lease=lease).status_code, 200)
            waiting = self.claim()
            self.assertIsNone(waiting.data["request"])
            self.assertEqual(waiting.data["scheduling"]["effective_interval_seconds"], 600)
            visible = self.admin_api().get(self.admin_url, {"connection": self.first.pk}, **headers(self.brand))
            self.assertNotIn("lease_digest", repr(visible.data))
            self.assertNotIn(lease["lease"], repr(visible.data))
        after = self.preserve()
        self.assertEqual(before, after)
        record = {"startup": startup.data["scheduling"], "request": lease["id"], "duplicate": duplicate.data["id"],
                  "winning_state": winning["scheduling"]["request_state"], "competing_state": blocked["scheduling"],
                  "publication_without_lease": timed_out.status_code, "membership_rejected": revoked_membership.status_code,
                  "disabled_requester": held_by_membership.data["scheduling"]["blocked_reason"], "atomic_rollback": rolled_back.status_code,
                  "exact_replay": ack.status_code, "after_success": waiting.data["scheduling"],
                  "protected_before": before, "protected_after": after,
                  "additional_accounting_jobs": after["invoice_jobs"] + after["ledger_jobs"] - before["invoice_jobs"] - before["ledger_jobs"]}
        print("PHASE10A_MANUAL " + json.dumps(record, default=str), flush=True)

    def test_expiration_rotation_and_workspace_fencing_preserve_evidence(self):
        before = self.preserve()
        self.queue()
        lease = self.claim().data["request"]
        started = self.start(lease)
        self.assertEqual(started.status_code, 201, started.data)
        route = "/api/tally/sync/" + str(started.data["sync_id"])
        self.assertEqual(self.post(route + "/ledgers/", {"batch_index": 0, "ledgers": []}, lease=lease).status_code, 200)
        TallySyncRequest.objects.filter(pk=lease["id"]).update(claim_expires_at=timezone.now() - timedelta(seconds=1))
        expired = self.claim()
        self.assertEqual(expired.data["scheduling"]["request_state"], "EXPIRED_HELD")
        self.assertIsNone(expired.data["request"])
        late = self.post(route + "/finalize/", lease=lease)
        self.assertEqual(late.status_code, 409)
        proof = self.post(self.claim_url + str(lease["id"]) + "/report/", {"status": "FAILED",
            "failure": "provider_unavailable", "provider_finished": True}, lease=lease)
        self.assertEqual(proof.status_code, 409)
        connector = TallyAgent.objects.get(connection=self.first)
        rotated_token = connector.issue_token()
        connector.save(update_fields=["token_hash", "token_prefix"])
        revoked = self.post(route + "/finalize/", lease=lease)
        rotated = self.post(route + "/finalize/", lease=lease, token=rotated_token)
        self.assertEqual(revoked.status_code, 401)
        self.assertEqual(rotated.status_code, 403)
        old_workspace = headers(self.brand)
        advance_workspace_revision(tenant=self.brand, expected_revision=1)
        stale = self.post(route + "/finalize/", lease=lease, token=rotated_token, workspace=old_workspace)
        self.assertEqual(stale.status_code, 409)
        next_generation = self.claim(rotated_token)
        self.assertIsNone(next_generation.data["request"])
        self.assertEqual(next_generation.data["scheduling"]["request_state"], "EXPIRED_HELD")
        old_request = TallySyncRequest.objects.get(pk=lease["id"])
        self.assertEqual(old_request.status, "CLAIMED")
        previous = TallyOutstandingSnapshot.objects.get(pk=self.balance.snapshot_id)
        self.assertEqual(previous.status, "COMPLETE")
        self.assertEqual(before, self.preserve())
        print("PHASE10A_FENCE " + json.dumps({"expiry": expired.data["scheduling"], "late": late.status_code,
            "unconfirmed_inflight_result": proof.status_code, "revoked": revoked.status_code, "rotated": rotated.status_code,
            "stale_workspace": stale.status_code, "old_request_state": old_request.status,
            "same_connection_next_revision": next_generation.data["scheduling"]["request_state"],
            "previous_snapshot": previous.pk, "previous_status": previous.status}, default=str), flush=True)

    def test_scheduled_retry_and_permanent_failure_use_positive_terminal_results(self):
        clock = timezone.now()
        records = []
        with override_settings(TALLY_SCHEDULE_INTERVALS={self.scope_key(): {"master": 300}}):
            with mock.patch("apps.tally.views.timezone.now", side_effect=lambda: clock):
                type(self.job).objects.filter(pk=self.job.pk).update(status="NEEDS_REVIEW", error_code="OUTCOME_UNKNOWN")
                unknown = self.claim()
                self.assertIsNone(unknown.data["request"])
                self.assertEqual(unknown.data["scheduling"]["blocked_reason"], "conflicting_provider_work")
                type(self.job).objects.filter(pk=self.job.pk).update(status="VALIDATION_ONLY", error_code="")
                with mock.patch("apps.tally.models.TallySyncRequest.save", side_effect=RuntimeError("request persistence")):
                    rolled_back = self.claim()
                self.assertEqual(rolled_back.status_code, 500)
                self.assertFalse(TallySyncRequest.objects.filter(company=self.brand).exists())
                for delay in (30, 60, 120, None):
                    row = self.claim().data["request"]
                    self.assertIsNotNone(row)
                    failed = self.post(self.claim_url + str(row["id"]) + "/report/", {"status": "FAILED",
                        "failure": "provider_unavailable", "provider_finished": True}, lease=row)
                    self.assertEqual(failed.status_code, 200, failed.data)
                    wait = self.claim()
                    self.assertIsNone(wait.data["request"])
                    self.assertEqual(wait.data["scheduling"]["retry_delay_seconds"], delay)
                    records.append(wait.data["scheduling"])
                    if delay:
                        clock += timedelta(seconds=delay)
                clock += timedelta(hours=24)
                self.assertIsNone(self.claim().data["request"])
                manual = self.queue()
                lease = self.claim().data["request"]
                self.assertEqual(lease["id"], manual.data["id"])
                started = self.start(lease)
                self.assertEqual(started.status_code, 201, started.data)
                route = "/api/tally/sync/" + str(started.data["sync_id"])
                self.assertEqual(self.post(route + "/ledgers/", {"batch_index": 0, "ledgers": []}, lease=lease).status_code, 200)
                self.assertEqual(self.post(route + "/finalize/", lease=lease).status_code, 200)
                reset = self.claim().data["scheduling"]
                self.assertEqual(reset["next_due_at"], clock + timedelta(seconds=300))
                self.assertEqual(reset["retry_count"], 0)
        print("PHASE10A_RETRY " + json.dumps({"attempts": records, "unknown_accounting_outcome": unknown.data["scheduling"],
            "persistence_failure": rolled_back.status_code, "reset": reset}, default=str), flush=True)

    def test_administrator_can_change_approved_interval_without_granting_accounting_authority(self):
        url = f"/api/tally/connections/{self.first.pk}/schedule/"
        api = self.admin_api()
        workspace = headers(self.brand)
        with override_settings(TALLY_SCHEDULE_INTERVALS={self.scope_key(): {"master": 300}}):
            initial = api.get(url, **workspace)
            self.assertEqual(initial.status_code, 200, initial.data)
            self.assertEqual(initial.data["minimums"], {"master": 300})
            rejected = api.patch(url, {"intervals": {"voucher_history": 300}}, format="json", **workspace)
            self.assertEqual(rejected.status_code, 400, rejected.data)
            updated = api.patch(url, {"intervals": {"master": None}}, format="json", **workspace)
            self.assertEqual(updated.status_code, 200, updated.data)
            self.assertIsNone(self.claim().data["request"])
            restored = api.patch(url, {"intervals": {"master": 900}}, format="json", **workspace)
            self.assertEqual(restored.status_code, 200, restored.data)
            self.assertEqual(self.claim().data["scheduling"]["effective_interval_seconds"], 900)

    def test_populated_schedule_migration_preserves_legacy_authority(self):
        previous = [("tally", "0047_voucher_capture_versions")]
        current = [("tally", "0048_sync_request_scheduling")]
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        executor.migrate(previous)
        try:
            old_request = executor.loader.project_state(previous).apps.get_model("tally", "TallySyncRequest")
            legacy = old_request.objects.create(company_id=self.brand.pk, connection_id=self.first.pk,
                                                workspace_revision=1, status="QUEUED", requested_by_id=self.admin.pk)
            MigrationExecutor(connection).migrate(current)
            migrated = TallySyncRequest.objects.get(pk=legacy.pk)
            self.assertEqual((migrated.status, migrated.scheduling), ("QUEUED", {}))
            MigrationExecutor(connection).migrate(latest)
            lease = self.claim().data["request"]
            self.assertEqual(lease["id"], legacy.pk)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(connection).migrate(previous)
            self.assertEqual(TallySyncRequest.objects.get(pk=lease["id"]).status, "CLAIMED")
        finally:
            MigrationExecutor(connection).migrate(latest)
        print("PHASE10A_MIGRATION " + json.dumps({"retained_request": legacy.pk, "legacy_schedule": migrated.scheduling,
              "issued_status": "CLAIMED", "refused_downgrade": True}), flush=True)
