import json
import os
import subprocess
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import mock, skipUnless
from uuid import uuid4

from django.test import LiveServerTestCase, override_settings
from django.utils import timezone

from . import fleet, test_fleet
from .models import TallyFleetState, TallyManagementAudit, TallySyncRequest
from .test_activation import ActivationFixture


class FleetAPI:
    fleet_url = test_fleet.FleetTests.fleet_url
    claims_url = test_fleet.FleetTests.claims_url
    clear = test_fleet.FleetTests.clear
    admin_fleet = test_fleet.FleetTests.admin_fleet
    post = test_fleet.FleetTests.post
    get = test_fleet.FleetTests.get
    initialize = test_fleet.FleetTests.initialize
    operate = test_fleet.FleetTests.operate
    window = test_fleet.FleetTests.window
    acquire = test_fleet.FleetTests.acquire
    begin = test_fleet.FleetTests.begin
    queue = test_fleet.FleetTests.queue
    independent = test_fleet.FleetTests.independent


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires disposable PostgreSQL fleet verification")
@override_settings(TALLY_SYNTHETIC_FLEET_ENABLED=True)
class SchedulerVerificationTests(FleetAPI, ActivationFixture):
    def test_enrollment_race_lost_response_and_expired_started_extraction(self):
        owner, peer = self.initialize(2)
        invitation = self.admin_fleet("invite").data
        journal = str(uuid4())
        body = {"action": "enroll", **invitation, "installation": journal, "protocol": 1}
        self.assertEqual(self.post(self.fleet_url, {**body, "protocol": True}).status_code, 403)
        results = self.independent(lambda: self.post(self.fleet_url, body), lambda: self.post(self.fleet_url, body))
        self.assertEqual(sorted(response.status_code for response in results), [201, 403])
        another = self.admin_fleet("invite").data
        duplicate = self.post(self.fleet_url, {**body, **another})
        self.assertEqual(duplicate.status_code, 409)
        raw = self.get(self.claims_url)
        self.assertEqual(raw.status_code, 403)
        window = self.window(owner)
        lease = self.acquire(owner, window)
        self.assertEqual(self.begin(owner, window, lease).status_code, 200)
        TallySyncRequest.objects.filter(pk=lease["id"]).update(claim_expires_at=timezone.now() - timedelta(seconds=1))
        pause = self.admin_fleet("pause", purpose="MAINTENANCE").data["pause"]
        rejected = self.admin_fleet("recover_unstarted", request=lease["id"])
        self.assertEqual(rejected.status_code, 409)
        missing = self.operate(peer, "ack", pause=pause, completion=self.clear).data
        blockers = missing["blockers"]
        self.assertIn("MASTER_EXPIRED_HELD", {row["code"] for row in blockers})
        self.assertIn(invitation["enrollment"], {row["installation"] for row in blockers if row["code"] == "INSTALLATION_ACK_MISSING"})
        self.assertEqual(missing["state"], "DRAIN_BLOCKED")
        print("PHASE10C_BOUNDARIES " + json.dumps({"enrollment_race": sorted(x.status_code for x in results),
             "duplicate_journal": duplicate.status_code, "copied_bearer": raw.status_code,
             "expired_started_recovery": rejected.status_code, "held": missing}), flush=True)

    def test_atomic_ack_recovers_only_the_original_published_window(self):
        owner, peer = self.initialize(2)
        window = self.window(owner)
        lease = self.acquire(owner, window)
        self.assertEqual(self.begin(owner, window, lease).status_code, 200)
        start = self.post("/api/tally/sync/start/", {"tally_company_identifier": self.first.external_id,
            "source_snapshot_at": (timezone.now() + timedelta(seconds=1)).isoformat(), "expected_batches": 1,
            "total_ledger_count": 0, "sync_request_id": lease["id"]}, owner, window=window, lease=lease)
        self.assertEqual(start.status_code, 201, start.data)
        stem = f"/api/tally/sync/{start.data['sync_id']}"
        pause = self.admin_fleet("pause", purpose="RETIREMENT").data["pause"]
        self.assertEqual(self.operate(owner, "ack", pause=pause, completion=self.clear, recover_published=True).status_code, 409)
        self.assertEqual(self.post(stem + "/ledgers/", {"batch_index": 0, "ledgers": []}, owner, lease=lease).status_code, 200)
        self.assertEqual(self.post(stem + "/finalize/", {}, owner, lease=lease).status_code, 200)
        peer_state = self.operate(peer, "ack", pause=pause, completion=self.clear, recover_published=True)
        self.assertEqual(peer_state.data["state"], "DRAIN_BLOCKED")
        self.assertEqual(self.operate(owner, "ack", pause=str(uuid4()), completion=self.clear,
                                      recover_published=True).status_code, 409)
        original_audit = fleet.audit
        def fail_ack(state, action, *args, **kwargs):
            if action == "FLEET_ACKNOWLEDGED":
                raise RuntimeError("fixture acknowledgment rollback")
            return original_audit(state, action, *args, **kwargs)
        with mock.patch("apps.tally.fleet.audit", side_effect=fail_ack):
            failed = self.operate(owner, "ack", pause=pause, completion=self.clear, recover_published=True)
        self.assertEqual(failed.status_code, 500)
        retained = TallyFleetState.objects.get(connection=self.first)
        self.assertEqual(retained.installations[owner["installation"]]["window"]["id"], window)
        self.assertNotIn(owner["installation"], retained.pause["acks"])
        self.assertFalse(TallyManagementAudit.objects.filter(connection=self.first, action="FLEET_PUBLICATION_RECOVERED").exists())
        accepted = self.operate(owner, "ack", pause=pause, completion=self.clear, recover_published=True)
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(accepted.data["state"], "DRAINED")
        replay = self.operate(owner, "ack", pause=pause, completion=self.clear, recover_published=True)
        self.assertEqual(replay.data, accepted.data)
        self.assertEqual(TallyManagementAudit.objects.filter(connection=self.first, action="FLEET_PUBLICATION_RECOVERED").count(), 1)
        print("PHASE10C_ATOMIC_ACK " + json.dumps({"rollback": failed.status_code, "held_after_peer_ack": peer_state.data,
              "ack_and_recovery": accepted.data, "replay": replay.status_code}), flush=True)


@skipUnless(os.environ.get("STOCKFLOW_PHASE10C_DOTNET_ROUNDTRIP") == "1"
            and os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "opt-in Windows disposable fleet HTTP bridge")
@override_settings(TALLY_SYNTHETIC_FLEET_ENABLED=True)
class FleetHttpBridgeTests(FleetAPI, ActivationFixture, LiveServerTestCase):
    host = "127.0.0.1"

    def test_windows_worker_enrolls_opens_and_acknowledges_live_disposable_django(self):
        self.assertEqual(self.admin_fleet("initialize", isolated_fixture=True).status_code, 200)
        invitation = self.admin_fleet("invite").data
        project = Path(__file__).resolve().parents[3] / "tally-agent" / "tests" / "StockFlowTallyAgent.Tests" / "StockFlowTallyAgent.Tests.csproj"
        with TemporaryDirectory(prefix="stockflow-fleet-bridge-") as directory:
            request = Path(directory) / "fixture.json"
            payload = {"backend": self.live_server_url, "token": self.token,
                       "agent": str(self.first.agent.identifier), "company": self.first.external_id,
                       "invitation": f"{invitation['enrollment']}:{invitation['invitation']}"}
            request.write_text(json.dumps(payload), encoding="utf-8")
            def bridge(phase):
                environment = {**os.environ, "STOCKFLOW_PHASE10C_FLEET_INPUT": str(request),
                               "STOCKFLOW_PHASE10C_FLEET_STAGE": phase, "STOCKFLOW_RUN_LOCAL_TALLY_READONLY": "0"}
                result = subprocess.run(["dotnet", "test", str(project), "--no-build", "--filter",
                   "FullyQualifiedName~WindowsWorkerUsesDisposableDjangoFleet", "--logger", "console;verbosity=normal"],
                    env=environment, capture_output=True, text=True, timeout=90, check=False)
                if result.returncode:
                    # The bridge output can identify the failed phase without recording enrollment material.
                    details = (result.stdout + result.stderr).replace(self.token, "[fixture credential]").replace(
                        invitation["invitation"], "[fixture invitation]")
                    self.fail(f"Windows fleet stage {phase} failed: {details}")
                return result.returncode
            enrollment = bridge("enroll")
            active = TallyFleetState.objects.get(connection=self.first)
            original = active.installations[invitation["enrollment"]]
            self.assertTrue(original["last_window"]["completion"]["provider_idle"])
            self.assertFalse(original.get("window"))
            paused = self.admin_fleet("pause", purpose="MAINTENANCE").data
            ack = bridge("ack")
            final = self.admin_fleet("status").data
            self.assertEqual(final["state"], "DRAINED")
            self.assertEqual(final["pause"], paused["pause"])
            self.assertEqual(final["installations"][0]["acknowledgment"]["completion"], self.clear)
            print("PHASE10C_HTTP_BRIDGE " + json.dumps({"enroll_exit": enrollment, "ack_exit": ack,
                  "window_closed": True, "fleet": final}), flush=True)
