import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest import mock, skipUnless
from uuid import UUID, uuid4

from rest_framework.test import APIClient
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings
from django.utils import timezone

from apps.business.test_phase_one_cutover import headers
from apps.business.datasets import operating_context
from apps.customers.models import Customer

from . import fleet
from .activation import authorize_activation
from .company_lifecycle import authorize_disconnection, pause_disconnection, retire_connection
from .master_sync import ACTUAL_CUSTOMERS, MASTER, _hash, active_actual_baseline
from .models import (
    TallyAgent, TallyCompanyConnection, TallyFleetState, TallyLedger, TallyLedgerGroup, TallyLedgerSyncJob,
    TallyOutstandingSnapshot, TallySyncRequest, TallySyncRun,
)
from .test_activation import ActivationFixture
from . import test_financial_capture, test_scheduling


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires disposable PostgreSQL fleet rehearsal")
@override_settings(TALLY_SYNTHETIC_FLEET_ENABLED=True)
class FleetTests(ActivationFixture):
    fleet_url = "/api/tally/connector/fleet/"
    claims_url = "/api/tally/connector/sync-requests/"
    preserve = test_scheduling.SchedulingTests.preserve
    clear = {"provider_idle": True, "ledger": "CLEAR", "invoice": "CLEAR"}

    def admin_fleet(self, action, **payload):
        return self.admin_api().post(f"/api/tally/connections/{self.first.pk}/fleet/", {"action": action, **payload},
                                     format="json", **headers(self.brand))

    def post(self, path, body, device=None, *, window=None, lease=None, token=None, scope=None):
        extra = dict(scope or headers(self.brand))
        if device:
            extra.update(HTTP_X_TALLY_INSTALLATION=device["installation"], HTTP_X_TALLY_INSTALLATION_KEY=device["secret"])
        if window:
            extra["HTTP_X_TALLY_PROVIDER_WINDOW"] = window
        if lease:
            extra["HTTP_X_TALLY_WORK_LEASE"] = lease["lease"]
        return self.connector_api(token or self.token).post(path, body, format="json", **extra)

    def get(self, path, device=None, *, window=None):
        extra = dict(headers(self.brand))
        if device:
            extra.update(HTTP_X_TALLY_INSTALLATION=device["installation"], HTTP_X_TALLY_INSTALLATION_KEY=device["secret"])
        if window:
            extra["HTTP_X_TALLY_PROVIDER_WINDOW"] = window
        return self.connector_api(self.token).get(path, {"tally_company_identifier": self.first.external_id}, **extra)

    def initialize(self, count=3):
        result = self.admin_fleet("initialize", isolated_fixture=True)
        self.assertEqual(result.status_code, 200, result.data)
        owners = []
        for _ in range(count):
            invitation = self.admin_fleet("invite").data
            enrollment = self.post(self.fleet_url, {"action": "enroll", **invitation, "installation": str(uuid4()), "protocol": 1})
            self.assertEqual(enrollment.status_code, 201, enrollment.data)
            owners.append(enrollment.data)
        return owners

    def test_financial_year_handoff_reuses_enrollments_and_requires_positive_drain(self):
        cache.clear()
        self.initialize(0)
        original = headers(self.brand)
        admin = self.admin_api()
        original_journal = str(uuid4())
        invitation = admin.post("/api/tally/device-pairing/", {"device": original_journal}, format="json", **original)
        original_pair = APIClient().post("/api/tally/connector/device-pairing/",
            {"code": invitation.data["code"], "device": original_journal}, format="json")
        self.assertEqual(original_pair.status_code, 201, original_pair.data)
        device, original_token = original_pair.data, original_pair.data["token"]
        root = {"commercial_testing_brand": self.brand.pk, "database": connection.settings_dict["NAME"],
                "database_host": connection.settings_dict["HOST"], "connection": self.first.pk,
                "dataset": self.a.pk, "agent": self.first.agent.pk, "company": self.first.name,
                "workspace_revision": 1, "company_guid": self.first.external_id, "epoch": str(uuid4()),
                "profile": ACTUAL_CUSTOMERS, "endpoint": "http://127.0.0.1:9000",
                "manual_customer_refresh": {"installation": device["installation"], "data_directory": "Year A",
                                            "provider_version": "fixture"},
                "components": {"ledger_groups": {"count": 1, "digest": "a" * 64},
                               "ledgers": {"count": 1, "digest": "b" * 64}}}
        run = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=1, source_snapshot_at=timezone.now(), completed_at=timezone.now(), status="COMPLETED")
        TallyOutstandingSnapshot.objects.create(company=self.brand, connection=self.first, sync_run=run,
            snapshot_at=timezone.now(), status="COMPLETE", reconciliation={MASTER: {
                "source": {"epoch": root["epoch"], "company_guid": root["company_guid"]},
                "reference_digest": _hash(root["components"]),
            }})
        destination_guid, journal, group, buyer, sales_group_id, new_sales = (str(uuid4()) for _ in range(6))
        sales = TallyLedger.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
                                           name="Garment Sales")
        self.first.accounting_config = {"sales_ledger_id": sales.pk}
        self.first.accounting_config_state = "VERIFIED"
        self.first.save(update_fields=["accounting_config", "accounting_config_state"])
        prepared_url = "/api/tally/connector/prepared-masters/"
        with self.settings(TALLY_FINANCIAL_YEAR_SWITCH_ENABLED=True, TALLY_ACTUAL_MASTER_BASELINE=root,
                           TALLY_DISCOVERY_PAIRING_ENABLED=True):
            issued = admin.post("/api/tally/device-pairing/", {"action": "prepare_company", "device": journal,
                "company_guid": destination_guid}, format="json", **original)
            self.assertEqual(issued.status_code, 201, issued.data)
            enrolled = APIClient().post("/api/tally/connector/device-pairing/", {"code": issued.data["code"],
                "device": journal, "observed_guid": destination_guid, "observed_company": "Next financial year",
                "payload_sha256": "b" * 64}, format="json")
            self.assertEqual(enrolled.status_code, 201, enrolled.data)
            self.assertTrue(enrolled.data["preparation_only"])
            before_flip = self.post(self.fleet_url, {"action": "open"}, enrolled.data, token=enrolled.data["token"])
            self.assertEqual(before_flip.status_code, 401, before_flip.data)
            other = TallyCompanyConnection.objects.get(company=self.brand, external_id=destination_guid)
            rows = {"ledger_groups": [{"identity": group, "marker": 0, "operation": "UPSERT",
                        "data": {"external_id": group, "name": "Sundry Debtors"}},
                        {"identity": sales_group_id, "marker": 0, "operation": "UPSERT",
                         "data": {"external_id": sales_group_id, "name": "Sales Accounts"}}],
                    "ledgers": [{"identity": buyer, "marker": 0, "operation": "UPSERT",
                        "data": {"external_id": buyer, "name": "B Buyer", "group_external_id": group}},
                        {"identity": new_sales, "marker": 0, "operation": "UPSERT",
                         "data": {"external_id": new_sales, "name": "Garment Sales", "group_external_id": sales_group_id}}]}
            for records in rows.values():
                records.sort(key=lambda row: row["identity"])
            prepared = {**root, "brand": self.brand.pk, "dataset": other.dataset_id, "connection": other.pk,
                        "agent": other.agent.pk, "company_guid": destination_guid, "company": other.name,
                        "workspace": operating_context(self.brand.pk).event_scope, "epoch": str(uuid4()),
                        "data_directory": "Year B", "provider_version": "fixture",
                        "components": {name: {"count": len(records), "digest": _hash(records)} for name, records in rows.items()},
                        "manual_customer_refresh": {"installation": enrolled.data["installation"], "data_directory": "Year B",
                                                    "provider_version": "fixture"}, "workspace_revision": 3}
            settings = {"TALLY_PREPARED_LEDGER_BASELINE": prepared,
                        "TALLY_FINANCIAL_YEAR_MASTER_BASELINES": [prepared, {**root, "workspace_revision": 5}]}
            with self.settings(**settings, TALLY_SYNTHETIC_FLEET_ENABLED=False):
                connector = self.connector_api(enrolled.data["token"])
                claim = connector.post(prepared_url, {"action": "claim", "manual": True}, format="json")
                self.assertEqual(claim.status_code, 200, claim.data)
                proof = {key: claim.data[key] for key in ("request", "claim")}
                window = str(uuid4())
                for name, records in rows.items():
                    result = connector.post(prepared_url, {**proof, "action": "page", "page": {
                        "window": window, "component": name, "page": 0, "lower": 0, "upper": 0,
                        "terminal": True, "records": records}}, format="json")
                    self.assertEqual(result.status_code, 200, result.data)
                finished = connector.post(prepared_url, {**proof, "action": "finish"}, format="json")
                self.assertEqual(finished.status_code, 200, finished.data)
                destination_url = f"/api/tally/workspaces/{other.dataset_id}/"
                candidate = TallyLedger.objects.get(connection=other, external_id=new_sales)
                self.assertEqual(admin.get(destination_url).data["accounting_suggestions"]["matches"], [{
                    "field": "Sales ledger", "name": "Garment Sales", "status": "MATCH",
                    "candidate": {"id": candidate.pk, "name": "Garment Sales"},
                }])
                self.job.status = "QUEUED"
                self.job.save(update_fields=["status"])
                pending = admin.get(destination_url).data
                self.assertIn({"code": "UNRESOLVED_INVOICE_JOB", "count": 1}, pending["blockers"])
                self.assertEqual(pending["archive"]["pending_invoices"], 1)
                self.job.status = "VALIDATION_ONLY"
                self.job.save(update_fields=["status"])

                def switch(path, owner, token):
                    scope = headers(self.brand)
                    with self.settings(TALLY_SYNTHETIC_FLEET_ENABLED=True):
                        opened = self.post(self.fleet_url, {"action": "open"}, owner, token=token)
                        self.assertEqual(opened.status_code, 200, opened.data)
                    preview = admin.get(path)
                    self.assertTrue(preview.data.get("can_pause_for_switch"), preview.data)
                    self.assertNotIn("confirmation", preview.data)
                    pause = admin.post(path, {"action": "pause_for_switch"}, format="json", **scope)
                    self.assertEqual(pause.status_code, 200, pause.data)
                    self.assertNotIn("confirmation", admin.get(path).data)
                    with self.settings(TALLY_SYNTHETIC_FLEET_ENABLED=True):
                        ack = self.post(self.fleet_url, {"action": "ack", "pause": pause.data["pause"],
                                                       "completion": self.clear}, owner, token=token)
                        self.assertEqual(ack.status_code, 409, ack.data)
                        closed = self.post(self.fleet_url, {"action": "close", "window": opened.data["window"],
                                                          "completion": self.clear}, owner, token=token)
                        self.assertEqual(closed.status_code, 200, closed.data)
                        ack = self.post(self.fleet_url, {"action": "ack", "pause": pause.data["pause"],
                                                       "completion": self.clear}, owner, token=token)
                        self.assertEqual(ack.data["state"], "DRAINED", ack.data)
                    approved = admin.get(path)
                    self.assertEqual(approved.data["blockers"], [], approved.data)
                    changed = admin.post(path, {"archive_current": True, "confirmation": approved.data["confirmation"]},
                                         format="json", **scope)
                    self.assertEqual(changed.status_code, 200, changed.data)

                switch(destination_url, device, original_token)
                self.assertEqual(active_actual_baseline()["connection"], other.pk)
                other.refresh_from_db()
                self.assertEqual(other.accounting_config, {})
                archived = self.connector_api(original_token).get("/api/tally/connector/workspace/",
                    HTTP_X_TALLY_INSTALLATION=device["installation"], HTTP_X_TALLY_INSTALLATION_KEY=device["secret"])
                self.assertEqual(archived.status_code, 200, archived.data)
                self.assertFalse(archived.data["operational_company"])
                rejected = self.post(self.fleet_url, {"action": "open"}, device, token=original_token)
                self.assertEqual(rejected.status_code, 401, rejected.data)
                with self.settings(TALLY_SYNTHETIC_FLEET_ENABLED=True):
                    denied = self.post(self.fleet_url, {"action": "status"}, enrolled.data, token=enrolled.data["token"], scope=original)
                    self.assertEqual(denied.status_code, 409, denied.data)
                    ready = self.post(self.fleet_url, {"action": "status"}, enrolled.data, token=enrolled.data["token"])
                    self.assertEqual(ready.data["state"], "ACTIVE", ready.data)
                customer = Customer.objects.get(dataset_id=other.dataset_id)
                assignment = admin.post("/api/tally/assignments/", {"group": TallyLedgerGroup.objects.get(connection=other, external_id=group).pk,
                    "agent": self.agent.pk}, format="json", **headers(self.brand))
                self.assertEqual(assignment.status_code, 201, assignment.data)
                agent = APIClient()
                agent.force_authenticate(self.agent.user)
                self.assertEqual([row["id"] for row in agent.get("/api/customers/").data["results"]], [customer.pk])
                order = agent.post("/api/orders/", {"customer": customer.pk}, format="json", **headers(self.brand))
                self.assertEqual(order.status_code, 201, order.data)
                switch(f"/api/tally/workspaces/{self.a.pk}/", enrolled.data, enrolled.data["token"])
                self.assertEqual(active_actual_baseline()["connection"], self.first.pk)
                self.assertEqual(operating_context(self.brand.pk).provenance, 5)
                with self.settings(TALLY_SYNTHETIC_FLEET_ENABLED=True):
                    restored = self.post(self.fleet_url, {"action": "status"}, device, token=original_token)
                    self.assertEqual(restored.data["state"], "ACTIVE", restored.data)
                self.assertEqual(admin.get(f"/api/orders/{order.data['id']}/").status_code, 404)
                self.stock.refresh_from_db()
                self.order.refresh_from_db()
                self.assertEqual((self.stock.stock, self.order.dataset_id), (37, self.a.pk))

    def test_device_pairing_binds_one_installation_and_rejects_replay(self):
        from rest_framework.test import APIClient
        from django.core.cache import cache

        from apps.business.models import Brand

        cache.clear()
        self.initialize(0)
        path = "/api/tally/device-pairing/"
        redeem_path = "/api/tally/connector/device-pairing/"
        device = str(uuid4())
        other = Brand.objects.create(name="Other pairing tenant")
        rejected = self.admin_api().post(path + f"?company={other.pk}", {"device": device},
                                         format="json", **headers(self.brand))
        self.assertEqual(rejected.status_code, 403)
        issued = self.admin_api().post(path, {"device": device}, format="json", **headers(self.brand))
        self.assertEqual(issued.status_code, 201, issued.data)
        code = issued.data["code"]
        client = APIClient()
        self.assertEqual(client.post(redeem_path, {"code": code, "device": str(uuid4())}, format="json").status_code, 403)
        installed = client.post(redeem_path, {"code": code, "device": device}, format="json")
        self.assertEqual(installed.status_code, 201, installed.data)
        self.assertEqual(installed.data["company_guid"], self.first.external_id)
        self.assertEqual(client.post(redeem_path, {"code": code, "device": device}, format="json").status_code, 403)
        agent = self.connector_api(installed.data["token"])
        workspace = "/api/tally/connector/workspace/"
        self.assertEqual(agent.get(workspace).status_code, 401)
        proof = dict(HTTP_X_TALLY_INSTALLATION=installed.data["installation"], HTTP_X_TALLY_INSTALLATION_KEY=installed.data["secret"])
        restored = agent.get(workspace, **proof)
        self.assertEqual(restored.status_code, 200, restored.data)
        self.assertEqual(restored.data["company_guid"], self.first.external_id)
        self.assertEqual(self.post(self.fleet_url, {"action": "status"}, installed.data,
                                   token=installed.data["token"]).status_code, 200)
        TallyAgent.objects.filter(pk=self.first.agent.pk).update(revoked_at=timezone.now())
        self.assertEqual(agent.get(workspace, **proof).status_code, 401)

    def test_device_pairing_expiry_attempts_and_revocation(self):
        from rest_framework.test import APIClient
        from django.core.cache import cache

        cache.clear()
        self.initialize(0)
        path = "/api/tally/device-pairing/"
        redeem_path = "/api/tally/connector/device-pairing/"
        device = str(uuid4())
        client = APIClient()

        def issue():
            result = self.admin_api().post(path, {"device": device}, format="json", **headers(self.brand))
            self.assertEqual(result.status_code, 201, result.data)
            return result.data

        def redeem(code):
            return client.post(redeem_path, {"code": code, "device": device}, format="json")

        cancelled = issue()
        revoke = self.admin_api().post(path, {"action": "revoke", "invitation": cancelled["invitation"]},
                                      format="json", **headers(self.brand))
        self.assertEqual(revoke.status_code, 204)
        self.assertEqual(redeem(cancelled["code"]).status_code, 403)
        expired = issue()
        state = fleet.state_for(self.first)
        state.installations[expired["invitation"]]["expires_at"] = (timezone.now() - timedelta(seconds=1)).isoformat()
        state.save(update_fields=["installations"])
        self.assertEqual(redeem(expired["code"]).status_code, 403)
        current = issue()["code"]
        wrong = current.rsplit(".", 1)[0] + "." + ("x" * 43)
        for _ in range(5):
            self.assertEqual(redeem(wrong).status_code, 403)
        self.assertEqual(redeem(current).status_code, 403)
        for _ in range(4):
            self.assertEqual(redeem(current).status_code, 403)
        self.assertEqual(redeem(current).status_code, 429)

    def test_pause_invalidates_unredeemed_device_codes_and_retains_enrolled_device(self):
        from rest_framework.test import APIClient
        from django.core.cache import cache

        cache.clear()
        installed = self.initialize(1)[0]
        device = str(uuid4())
        path = "/api/tally/device-pairing/"
        grant = self.admin_api().post(path, {"device": device}, format="json", **headers(self.brand))
        self.assertEqual(grant.status_code, 201, grant.data)
        paused = self.admin_fleet("pause", purpose="RETIREMENT")
        self.assertEqual(paused.status_code, 200, paused.data)
        self.assertEqual([row["id"] for row in paused.data["installations"]], [installed["installation"]])
        denied = APIClient().post("/api/tally/connector/device-pairing/",
                                  {"code": grant.data["code"], "device": device}, format="json")
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.acknowledge(installed, paused.data["pause"]).data["state"], "DRAINED")

    def operate(self, device, action, **payload):
        return self.post(self.fleet_url, {"action": action, **payload}, device)

    def window(self, device):
        opened = self.operate(device, "open")
        self.assertEqual(opened.status_code, 200, opened.data)
        return opened.data["window"]

    def close(self, device, window, evidence=None):
        return self.operate(device, "close", window=window, completion=evidence or self.clear)

    def acknowledge(self, device, pause, evidence=None):
        return self.operate(device, "ack", pause=pause, completion=evidence or self.clear)

    def queue(self):
        return self.admin_api().post("/api/tally/sync-requests/", {"connection": self.first.pk},
                                     format="json", **headers(self.brand))

    def acquire(self, device, window):
        queued = self.queue()
        self.assertEqual(queued.status_code, 201, queued.data)
        claimed = self.get(self.claims_url, device, window=window)
        self.assertEqual(claimed.status_code, 200, claimed.data)
        return claimed.data["request"]

    def begin(self, device, window, lease):
        return self.post(self.fleet_url, {"action": "start_master", "request": lease["id"]}, device,
                         window=window, lease=lease)

    def independent(self, first, second):
        barrier = Barrier(2)

        def perform(action):
            close_old_connections()
            try:
                barrier.wait(15)
                return action()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as worker:
            a, b = worker.submit(perform, first), worker.submit(perform, second)
            return a.result(timeout=35), b.result(timeout=35)

    def test_unassigned_recovery_requires_idle_clear_journals_and_no_job(self):
        device = self.initialize(1)[0]
        window = self.window(device)

        def recover(proof):
            return self.operate(device, "close", window=window, unassigned_only=True, completion=proof)

        for field, value in (("provider_idle", False), ("ledger", "OPEN"), ("invoice", "POSSIBLE_SEND")):
            self.assertEqual(recover({**self.clear, field: value}).status_code, 409)
        self.assertEqual(recover(self.clear).status_code, 200)
        self.assertEqual(recover(self.clear).status_code, 200)
        window = self.window(device)
        lease = self.acquire(device, window)
        self.assertEqual(self.begin(device, window, lease).status_code, 200)
        self.assertEqual(recover(self.clear).status_code, 409)
        self.assertEqual(self.operate(device, "open").status_code, 409)

    def test_three_installations_finish_drain_and_restore(self):
        proof = self.observe(self.first, self.admin, self.first.agent, UUID(self.first.external_id))
        before = self.preserve()
        a, b, c = self.initialize()
        self.assertEqual(len({owner["installation"] for owner in (a, b, c)}), 3)
        working = self.window(b)
        lease = self.acquire(b, working)
        self.assertEqual(self.begin(b, working, lease).status_code, 200)
        with mock.patch("apps.tally.fleet.audit", side_effect=RuntimeError("pause rollback")):
            interrupted_pause = self.admin_fleet("pause", purpose="RETIREMENT")
        self.assertEqual(interrupted_pause.status_code, 500)
        self.assertEqual(self.admin_fleet("status").data["state"], "ACTIVE")
        paused = self.admin_fleet("pause", purpose="RETIREMENT")
        pause = paused.data["pause"]
        self.as_of = timezone.now()
        financial = test_financial_capture.FinancialCaptureTests.make_capture(self)
        denied = {
            "open": self.operate(a, "open").status_code,
            "master": self.get(self.claims_url, a, window=working).status_code,
            "invoice": self.get("/api/tally/connector/invoice-sync/", a).status_code,
            "ledger": self.get("/api/tally/connector/ledger-sync/", a).status_code,
            "identity": self.get("/api/tally/connector/identity-challenges/", a).status_code,
            "financial": self.post("/api/tally/sync/start/", financial, b, window=working).status_code,
            "new_invitation": self.admin_fleet("invite").status_code,
            "admin_sync_now": self.queue().status_code,
            "unproven_legacy": self.get(self.claims_url).status_code,
        }
        self.assertEqual(denied["unproven_legacy"], 403)
        self.assertTrue(all(value in (403, 409) for value in denied.values()), denied)
        self.assertEqual(self.acknowledge(a, pause).status_code, 200)
        self.assertEqual(self.acknowledge(b, pause).status_code, 409)
        start = self.post("/api/tally/sync/start/", {"tally_company_identifier": self.first.external_id,
            "source_snapshot_at": (timezone.now() + timedelta(seconds=1)).isoformat(), "expected_batches": 1,
            "total_ledger_count": 0, "sync_request_id": lease["id"]}, b, window=working, lease=lease)
        self.assertEqual(start.status_code, 201, start.data)
        run = f"/api/tally/sync/{start.data['sync_id']}"
        self.assertEqual(self.post(run + "/ledgers/", {"batch_index": 0, "ledgers": []}, b, lease=lease).status_code, 200)
        wrong = self.post(run + "/finalize/", {}, a, lease=lease)
        self.assertEqual(wrong.status_code, 403)
        final = self.post(run + "/finalize/", {}, b, lease=lease)
        self.assertEqual(final.status_code, 200, final.data)
        self.assertTrue(self.operate(b, "status").data["publication_recovery_available"])
        with mock.patch("apps.tally.fleet.audit", side_effect=RuntimeError("terminal evidence rollback")):
            terminal_failure = self.operate(b, "recover_published", pause=pause, completion=self.clear)
        self.assertEqual(terminal_failure.status_code, 500)
        self.assertTrue(self.operate(b, "status").data["publication_recovery_available"])
        recovered = self.operate(b, "recover_published", pause=pause, completion=self.clear)
        self.assertEqual(recovered.status_code, 200, recovered.data)
        self.assertEqual(self.acknowledge(b, pause).status_code, 200)
        offline = self.admin_fleet("status").data
        self.assertEqual(offline["blockers"], [{"code": "INSTALLATION_ACK_MISSING", "installation": c["installation"], "record": None}])
        admin_panel = self.admin_api().get("/api/tally/sync-requests/", {"connection": self.first.pk}, **headers(self.brand))
        self.assertEqual(admin_panel.data["fleet"]["blockers"], offline["blockers"])
        self.assertTrue(admin_panel.data["fleet"]["guidance"])
        args = dict(brand_id=self.brand.pk, actor_id=self.admin.pk, connection_id=self.first.pk,
            expected_revision=1, challenge_id=proof, reason="Synthetic fleet retirement", fleet_pause=pause)
        with self.assertRaises(ValidationError):
            authorize_disconnection(**args)
        conflict = self.acknowledge(a, pause, {**self.clear, "ledger": "OPEN"})
        stale = self.acknowledge(c, str(uuid4()))
        self.assertEqual((conflict.status_code, stale.status_code), (409, 409))
        ready = self.acknowledge(c, pause)
        self.assertEqual(ready.data["state"], "DRAINED")
        grant = authorize_disconnection(**args)
        self.assertTrue(grant)
        self.assertEqual(self.admin_fleet("resume", pause=pause).status_code, 200)
        second_pause = self.admin_fleet("pause", purpose="RETIREMENT").data["pause"]
        self.assertNotEqual(second_pause, pause)
        with self.assertRaises(ValidationError):
            pause_disconnection(authorization=grant, actor_id=self.admin.pk)
        for owner in (a, b, c):
            ready = self.acknowledge(owner, second_pause)
            self.assertEqual(ready.status_code, 200)
        self.assertEqual(ready.data["state"], "DRAINED")
        grant = authorize_disconnection(**{**args, "fleet_pause": second_pause})
        with mock.patch("apps.tally.company_lifecycle._record", side_effect=RuntimeError("retirement audit rollback")):
            pause_disconnection(authorization=grant, actor_id=self.admin.pk)
            with self.assertRaises(RuntimeError):
                retire_connection(authorization=grant, actor_id=self.admin.pk)
        self.first.refresh_from_db()
        self.assertIsNone(self.first.retired_at)
        retired = retire_connection(authorization=grant, actor_id=self.admin.pk)
        self.assertEqual(retired["outcome"], "ARCHIVED_CLOSED")
        prepared, _, _ = self.prepare(retired, UUID(self.first.external_id), name="Restored synthetic company")
        projection = self.projection(prepared, restore=True)
        activated = self.activate(authorize_activation(**self.scope(prepared, projection)), projection, "RESTORE")
        self.assertEqual(activated["dataset_id"], self.a.pk)
        self.assertNotEqual(activated["destination_connection_id"], self.first.pk)
        self.assertEqual(self.operate(a, "status").status_code, 401)
        after = self.preserve()
        self.assertEqual(before, after)
        print("PHASE10B_FLEET " + json.dumps({
            "paused": paused.data, "denied": denied, "active_request": lease["id"], "other_installation_report": wrong.status_code,
            "publication": final.status_code, "lost_publication_ack_recovered": recovered.status_code,
            "terminal_audit_rollback": terminal_failure.status_code, "prior_pause_grant_rejected": True,
            "unreachable": offline, "stale_ack": stale.status_code, "conflicting_ack": conflict.status_code,
            "drained": ready.data, "retirement": {"outcome": retired["outcome"], "workspace_revision": retired["workspace_revision"],
            "fleet_digest": retired["fleet_digest"]}, "restored": {"dataset": activated["dataset_id"], "connection": activated["destination_connection_id"]},
            "pause_rollback": interrupted_pause.status_code, "protected_before": before, "protected_after": after,
            "additional_accounting_jobs": after["invoice_jobs"] + after["ledger_jobs"] - before["invoice_jobs"] - before["ledger_jobs"],
        }, default=str), flush=True)

    def test_expiry_lost_claim_recovery_and_new_pause(self):
        a, b, c = self.initialize()
        work = self.window(a)
        lease = self.acquire(a, work)
        self.assertEqual(self.close(a, work).status_code, 200)
        TallySyncRequest.objects.filter(pk=lease["id"]).update(claim_expires_at=timezone.now() - timedelta(seconds=1))
        pause = self.admin_fleet("pause", purpose="MAINTENANCE").data["pause"]
        first, second = self.independent(lambda: self.acknowledge(a, pause), lambda: self.acknowledge(b, pause))
        self.assertEqual((first.status_code, second.status_code), (200, 200))
        blocked = self.acknowledge(c, pause).data
        self.assertEqual([issue["code"] for issue in blocked["blockers"]], ["MASTER_EXPIRED_HELD"])
        authorization = self.admin_fleet("recover_unstarted", request=lease["id"])
        self.assertEqual(authorization.status_code, 200, authorization.data)
        token = authorization.data["authorization"]
        with mock.patch("apps.tally.fleet.audit", side_effect=RuntimeError("recovery rollback")):
            failed = self.admin_fleet("recover_unstarted", request=lease["id"], authorization=token)
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(TallySyncRequest.objects.get(pk=lease["id"]).status, "CLAIMED")
        drained = self.admin_fleet("recover_unstarted", request=lease["id"], authorization=token)
        self.assertEqual(drained.data["state"], "DRAINED")
        self.assertEqual(self.admin_fleet("recover_unstarted", request=lease["id"], authorization=token).status_code, 409)
        resumed = self.admin_fleet("resume", pause=pause)
        self.assertEqual(resumed.data["state"], "ACTIVE")
        new = self.admin_fleet("pause", purpose="MAINTENANCE")
        self.assertNotEqual(new.data["pause"], pause)
        self.assertEqual(self.acknowledge(a, pause).status_code, 409)
        TallySyncRequest.objects.create(company=self.brand, connection=self.first, workspace_revision=1,
                                        status="CLAIMED", claim_expires_at=timezone.now() - timedelta(seconds=1))
        legacy = self.admin_fleet("status").data
        self.assertIn("LEGACY_MASTER_CLAIM", {entry["code"] for entry in legacy["blockers"]})
        print("PHASE10B_RECOVERY " + json.dumps({"expired": blocked, "recovered": drained.data, "resume": resumed.data,
            "rollback": failed.status_code, "next_pause": new.data["pause"], "legacy_claim": legacy}, default=str), flush=True)

    def test_pause_races_admission_and_approved_credential_replacement(self):
        a, b, c = self.initialize()
        opened, paused = self.independent(lambda: self.operate(b, "open"),
            lambda: self.admin_fleet("pause", purpose="CREDENTIAL_REPLACEMENT"))
        self.assertEqual(paused.status_code, 200, paused.data)
        pause = paused.data["pause"]
        self.assertIn(opened.status_code, (200, 409))
        self.assertEqual(self.admin_fleet("approve_replacement", pause=pause).status_code, 409)
        if opened.status_code == 200:
            self.assertEqual(self.close(b, opened.data["window"]).status_code, 200)
        self.assertEqual(self.operate(b, "open").status_code, 409)
        for installation in (a, b, c):
            self.assertEqual(self.acknowledge(installation, pause).status_code, 200)
        permitted = self.admin_fleet("approve_replacement", pause=pause)
        self.assertEqual(permitted.status_code, 200, permitted.data)
        replaced = self.connector_api().post("/api/tally/agents/register/", {
            **permitted.data, "tally_company_identifier": self.first.external_id,
        }, format="json")
        self.assertEqual(replaced.status_code, 200, replaced.data)
        self.assertEqual(self.operate(a, "status").status_code, 401)
        raw = self.post(self.fleet_url, {"action": "open"}, token=replaced.data["token"])
        self.assertEqual(raw.status_code, 403)
        self.assertEqual(self.admin_fleet("status").data["installations"], [])
        print("PHASE10B_REPLACEMENT " + json.dumps({"race_window": opened.status_code,
            "replacement": replaced.status_code, "fresh_registration_unenrolled": raw.status_code}, default=str), flush=True)

    def test_report_replay_possible_send_and_credential_change(self):
        a, b, c = self.initialize()
        expire = timezone.now() + timedelta(minutes=5)
        agent = TallyAgent.objects.get(connection=self.first)
        ledger = TallyLedgerSyncJob.objects.create(company=self.brand, connection=self.first,
            workspace_revision=1, customer=self.customer, customer_name=self.customer.name, idempotency_key="10b-ledger",
            operation="CREATE", status="CLAIMED", claimed_by=str(agent.identifier), claim_expires_at=expire,
            reconciliation_details={"fleet_owner": a["installation"]})
        self.job.status, self.job.claimed_by, self.job.claim_expires_at = "CLAIMED", str(agent.identifier), expire
        self.job.reconciliation_details = {"fleet_owner": b["installation"]}
        self.job.save(update_fields=["status", "claimed_by", "claim_expires_at", "reconciliation_details"])
        pause = self.admin_fleet("pause", purpose="RETIREMENT").data["pause"]
        self.acknowledge(a, pause, {**self.clear, "ledger": "REPORT_PENDING"})
        self.acknowledge(b, pause, {**self.clear, "invoice": "REPORT_PENDING"})
        pending = self.acknowledge(c, pause).data
        self.assertEqual(sum(row["code"] == "REPORT_PENDING" for row in pending["blockers"]), 2)
        ledger_uri = f"/api/tally/connector/ledger-sync/{ledger.pk}/report/"
        invoice_uri = f"/api/tally/connector/invoice-sync/{self.job.pk}/report/"
        self.assertEqual(self.post(ledger_uri, {"status": "VALIDATION_ONLY"}, b).status_code, 403)
        self.assertEqual(self.post(ledger_uri, {"status": "SYNCED"}, a).status_code, 400)
        ledger_ok = self.post(ledger_uri, {"status": "VALIDATION_ONLY"}, a)
        invoice_ok = self.post(invoice_uri, {"status": "VALIDATION_ONLY"}, b)
        self.assertEqual((ledger_ok.status_code, invoice_ok.status_code), (200, 200))
        self.assertEqual(self.post(invoice_uri, {"status": "VALIDATION_ONLY"}, b).status_code, 200)
        self.acknowledge(a, pause)
        held = self.acknowledge(b, pause, {**self.clear, "invoice": "POSSIBLE_SEND"}).data
        self.assertEqual([row["code"] for row in held["blockers"]], ["POSSIBLE_SEND"])
        raw_token = agent.issue_token()
        agent.save(update_fields=["token_hash", "token_prefix"])
        rotated = self.post(self.fleet_url, {"action": "ack", "pause": pause, "completion": self.clear}, c, token=raw_token)
        self.assertEqual(rotated.status_code, 403)
        blocked = self.admin_fleet("status").data
        self.assertIn("INSTALLATION_CREDENTIAL_CHANGED", {row["code"] for row in blocked["blockers"]})
        print("PHASE10B_REPORTS " + json.dumps({"pending": pending, "ledger_report": ledger_ok.status_code,
            "invoice_report": invoice_ok.status_code, "possible_send": held, "rotated": rotated.status_code,
            "credential_hold": blocked}, default=str), flush=True)

    def test_populated_migration_preserves_registration_ids(self):
        old = [("tally", "0048_sync_request_scheduling")]
        new = [("tally", "0049_tallyfleetstate")]
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        saved = self.first.agent.pk
        MigrationExecutor(connection).migrate(old)
        try:
            executor = MigrationExecutor(connection)
            executor.migrate(new)
            historical = executor.loader.project_state(new).apps
            registration = historical.get_model("tally", "TallyAgent")
            fleet_state = historical.get_model("tally", "TallyFleetState")
            self.assertEqual(registration.objects.get(connection_id=self.first.pk).pk, saved)
            self.assertFalse(fleet_state.objects.exists())
            fleet_state.objects.create(connection_id=self.first.pk, workspace_revision=1,
                                       scope={"registration": saved}, installations={str(uuid4()): {"enrolled": True}})
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(connection).migrate(old)
            self.assertTrue(fleet_state.objects.exists())
        finally:
            MigrationExecutor(connection).migrate(latest)
        print("PHASE10B_MIGRATION " + json.dumps({"registration": saved, "unsafe_reverse_rejected": True}), flush=True)
