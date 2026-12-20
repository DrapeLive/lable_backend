import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier
from time import perf_counter
from unittest import mock, skipUnless
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import override_settings
from django.utils import timezone

from apps.business.datasets import advance_workspace_revision, commercial_operation
from apps.business.models import Brand, CommercialDataset
from apps.business.test_commercial_relationships import accounting_fixture, bind
from apps.business.test_dataset_operating_context import user
from apps.business.test_phase_one_cutover import headers
from apps.items.models import Item
from apps.notification.models import DeviceToken, PushSubscription
from apps.orders.models import Order, OrderItem

from . import test_admin_health, test_financial_capture, test_fleet, test_voucher_history
from .incident_delivery import LEASE, MAX_ATTEMPTS, claim_delivery, deliver_next, finish_delivery, prepare_send
from .incident_models import (
    DiagnosticAcknowledgment, DiagnosticDelivery, DiagnosticIncident, DiagnosticNotice, DiagnosticRevision, DiagnosticWork,
)
from .incident_notices import materialize_notice, scoped_policy
from .incidents import SWEEP_LANES, WORK_SIZE, consume_work, enqueue_work, seed_sweeps
from .models import TallyStockMaster, TallySyncRun, TallyVoucherType
from .operating_scope import operational_connections
from .tasks import recover_diagnostic_incidents
from .test_activation import ActivationFixture


@skipUnless(os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"), "requires verified disposable PostgreSQL")
@override_settings(TALLY_SYNTHETIC_INCIDENTS_ENABLED=True,
                   TALLY_SYNTHETIC_INCIDENT_ALERT_REASONS=("stock_master_hsn_invalid",))
class IncidentTests(ActivationFixture):
    fixture_mapping = test_admin_health.AdminHealthTests.fixture_mapping
    preservation = test_admin_health.AdminHealthTests.preservation
    make_capture = test_financial_capture.FinancialCaptureTests.make_capture
    start = test_financial_capture.FinancialCaptureTests.start
    connector_post = test_financial_capture.FinancialCaptureTests.connector_post
    row = test_financial_capture.FinancialCaptureTests.row
    batch = test_financial_capture.FinancialCaptureTests.batch
    endpoint = test_financial_capture.FinancialCaptureTests.endpoint
    capture = test_voucher_history.VoucherHistoryTests.capture
    start_payload = test_voucher_history.VoucherHistoryTests.start_payload
    start_history = test_voucher_history.VoucherHistoryTests.start_history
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
        self.as_of = timezone.now() - timedelta(minutes=25)
        self.run = TallySyncRun.objects.create(company=self.brand, connection=self.first, agent=self.first.agent,
            workspace_revision=1, source_snapshot_at=self.as_of, started_at=self.as_of - timedelta(seconds=30),
            completed_at=self.as_of + timedelta(seconds=30), status="COMPLETED")
        self.enqueue = mock.patch("apps.tally.tasks.evaluate_diagnostic_work.apply_async").start()
        self.addCleanup(mock.patch.stopall)

    def work(self, lane, entity="", *, consume=True):
        with transaction.atomic():
            self.assertTrue(enqueue_work(self.brand.pk, lane, entity))
        job = DiagnosticWork.objects.get(brand=self.brand, lane=lane, entity_key=str(entity))
        if consume:
            self.assertTrue(consume_work(job.pk))
        return job

    def read(self, incident=None, *, actor=None, params=None, at=None):
        path = "/api/tally/incidents/" + (f"{incident.pk}/" if incident else "")
        return self.admin_api(actor).get(path, params or {}, **(at if at is not None else headers(self.brand)))

    def route(self, kind="FCM", actor=None, suffix="one"):
        actor = actor or self.admin
        if kind == "FCM":
            return DeviceToken.objects.create(user=actor, token=f"synthetic-fcm-{actor.pk}-{suffix}")
        return PushSubscription.objects.create(user=actor, endpoint=f"https://fixture.invalid/{actor.pk}/{suffix}",
                                               p256dh="synthetic-key", auth="synthetic-auth")

    def open_hsn(self):
        item, stock = self.fixture_mapping()
        self.work("item", item.pk)
        incident = DiagnosticIncident.objects.get(entity_key=str(item.pk), reason="stock_master_hsn_invalid", state="OPEN")
        return item, stock, incident

    def revise_stock(self, stock, **changes):
        with commercial_operation(self.brand.pk):
            TallyStockMaster.objects.filter(pk=stock.pk).update(**changes)

    def policy(self, reminder, escalation):
        return {"version": "fixture-11c-v1", "reasons": ["stock_master_hsn_invalid"], "severity": "blocking",
                "channels": ["FCM"], "reminder_seconds": 1800, "reminder_count": 2, "escalation_seconds": 7200,
                "reminder_admins": reminder, "escalation_admins": [escalation]}

    def acknowledge_incident(self, incident, revision, actor=None, *, at=None, history=False):
        query = f"?company={self.brand.pk}" + ("&history=true" if history else "")
        return self.admin_api(actor).post(f"/api/tally/incidents/{incident.pk}/acknowledgment/{query}",
            {"revision": revision}, format="json", **(at if at is not None else headers(self.brand)))

    def test_phase11c_administrator_workflow(self):
        other, escalated = (user(self.brand, name) for name in ("notice-reminder-peer", "notice-escalation"))
        self.route()
        self.route(suffix="another-device")
        self.route(actor=other)
        self.route(actor=escalated)
        policy = self.policy([self.admin.pk, other.pk], escalated.pk)
        self.enqueue.side_effect = OSError("mock broker outage")
        when = timezone.now() + timedelta(seconds=1)
        before = self.preservation()
        with (self.settings(TALLY_SYNTHETIC_INCIDENT_NOTICE_POLICIES={(self.brand.pk, 1): policy}),
              mock.patch("django.utils.timezone.now", side_effect=lambda: when),
              mock.patch("apps.notification.tasks._get_fcm_app", return_value=object()),
              mock.patch("apps.notification.tasks.submit_fcm") as transport):
            transport.side_effect = lambda *args: self.assertFalse(connection.in_atomic_block)
            valid, _ = self.fixture_mapping(hsn="6105", category="Earlier")
            Item.objects.bulk_create([Item(brand=self.brand, name=f"Sample {i}", item_type=valid.item_type, price=5)
                                      for i in range(31)])
            item, stock = self.fixture_mapping()
            sampled = self.admin_api().get("/api/tally/diagnostics/", {"feature": "accounting", "entity_type": "item",
                "overview": "true"}, **headers(self.brand))
            self.assertEqual(sampled.status_code, 200)
            self.assertNotIn(item.pk, {row["entity_id"] for row in sampled.data["results"]})
            source_work = self.work("item", item.pk, consume=False)
            self.assertFalse(DiagnosticIncident.objects.filter(entity_key=str(item.pk)).exists())
            recovery = recover_diagnostic_incidents.run()
            incident = DiagnosticIncident.objects.get(entity_key=str(item.pk), reason="stock_master_hsn_invalid")
            initial = DiagnosticDelivery.objects.filter(revision__incident=incident, notice__isnull=True)
            self.assertEqual(initial.filter(recipient_id=self.admin.pk, state="ACCEPTED").count(), 2)
            self.assertIsNone(self.read(incident).data["acknowledgment"])
            self.assertEqual(transport.call_count, 4)
            self.assertFalse(DiagnosticWork.objects.filter(pk=source_work.pk).exists())
            self.work("item", item.pk)
            self.assertEqual((incident.revisions.count(), initial.count(), DiagnosticNotice.objects.count()), (1, 4, 3))
            when += timedelta(seconds=1)
            late = self.route(suffix="registered-after-revision")
            when += timedelta(minutes=30, seconds=-1)
            reminders = DiagnosticNotice.objects.filter(revision__incident=incident, stage="REMINDER").order_by("sequence")
            first = reminders.first()
            self.assertTrue(materialize_notice(first.pk, when))
            self.assertFalse(materialize_notice(first.pk, when))
            # Simulate a process exiting after the intent commit and before delivery.
            self.assertEqual(first.deliveries.count(), 3)
            self.assertFalse(first.deliveries.filter(endpoint_id=late.pk).exists())
            self.assertEqual(first.deliveries.filter(state="PENDING").count(), 3)
            claimed = claim_delivery()
            self.assertIsNotNone(claimed)
            holding = DiagnosticDelivery.objects.get(pk=claimed[0])
            self.assertEqual(holding.recipient_id, self.admin.pk)
            ack = self.acknowledge_incident(incident, 1)
            self.assertEqual(ack.status_code, 200, ack.data)
            replay = self.acknowledge_incident(incident, 1)
            self.assertEqual(replay.data, ack.data)
            self.assertIsNone(prepare_send(*claimed))
            self.assertEqual(self.read(incident).data["acknowledgment"], ack.data)
            self.assertIsNone(self.read(incident, actor=other).data["acknowledgment"])
            self.assertEqual(self.acknowledge_incident(incident, 1, self.agent.user).status_code, 403)
            self.assertEqual(self.acknowledge_incident(incident, 1, history=True).status_code, 403)
            exact = self.admin_api().get("/api/tally/diagnostics/", {"feature": "accounting", "entity_type": "item",
                "entity_id": item.pk}, **headers(self.brand))
            finding = next(row for row in exact.data["results"] if row["reason"] == incident.reason)
            self.assertEqual(finding["operational_effect"], "tally_dispatch")
            self.assertEqual(self.read(incident).data["incident"]["state"], "OPEN")
            second_ack = self.acknowledge_incident(incident, 1, other)
            self.assertEqual(second_ack.status_code, 200)
            self.assertNotEqual(second_ack.data["operation"], ack.data["operation"])
            when += timedelta(minutes=90)
            recovered_notices = recover_diagnostic_incidents.run()
            first_row = DiagnosticNotice.objects.get(pk=first.pk)
            self.assertEqual(set(first_row.deliveries.values_list("state", flat=True)), {"SUPPRESSED"})
            self.assertEqual(reminders.last().state, "SUPPRESSED")
            escalation = DiagnosticNotice.objects.get(revision__incident=incident, stage="ESCALATION")
            self.assertEqual(list(escalation.deliveries.values_list("recipient_id", "state")), [(escalated.pk, "ACCEPTED")])
            self.assertEqual(self.preservation(), before)

            self.revise_stock(stock, hsn="different-invalid")
            self.work("item", item.pk)
            self.assertIsNone(self.read(incident).data["acknowledgment"])
            stale_ack = self.acknowledge_incident(incident, 1)
            self.assertEqual(stale_ack.status_code, 409)
            self.revise_stock(stock, hsn="6105")
            self.work("item", item.pk)
            resolved = self.read(incident).data
            proof = resolved["resolution"]
            self.assertEqual(resolved["incident"]["state"], "RESOLVED")
            self.assertEqual(proof["source"]["hsn"], "6105")
            self.assertEqual(proof["source"]["stock_master_id"], stock.pk)
            self.assertEqual(proof["source"]["run_id"], self.run.pk)
            self.assertEqual(proof["condition"], incident.reason)
            self.assertEqual(proof["workspace_revision"], 1)
            self.assertNotEqual(proof["source"]["stock_evidence_fingerprint"],
                                resolved["finding"]["evidence"]["reference"]["stock_evidence_fingerprint"])
            self.assertEqual(self.acknowledge_incident(incident, 1).status_code, 409)
            self.assertFalse(DiagnosticNotice.objects.filter(revision__incident=incident, state="PENDING").exists())
            self.revise_stock(stock, hsn="")
            self.work("item", item.pk)
            recurrence = DiagnosticIncident.objects.get(identity=incident.identity, occurrence=2)
            self.assertNotEqual(incident.pk, recurrence.pk)
            self.assertIsNone(self.read(recurrence).data["acknowledgment"])
            advance_workspace_revision(tenant=self.brand, expected_revision=1)
            self.assertEqual(self.read(recurrence).status_code, 404)
            self.assertEqual(self.acknowledge_incident(recurrence, 1).status_code, 404)
            retained = self.read(incident, params={"history": "true"}).data
            self.assertFalse(retained["can_acknowledge"])
            self.assertEqual(self.read(incident, actor=self.agent.user, params={"history": "true"}).status_code, 403)
            self.assertEqual(DiagnosticAcknowledgment.objects.filter(revision__incident=incident).count(), 2)
        print("PHASE11C_WORKFLOW " + json.dumps({
            "item_beyond_sample": item.pk, "outage_recovery": recovery,
            "initial_endpoint_count": initial.filter(revision__number=1).count(),
            "same_admin_accepted_endpoints": 2, "accepted_before_ack": True, "first_reminder": first.pk,
            "duplicate_reminder_suppressed": True, "acknowledgments": [ack.data, second_ack.data],
            "exact_replay": replay.data, "stale_ack_http": stale_ack.status_code,
            "dispatch_blocker_after_ack": finding["reason"], "reminder_states": list(reminders.values_list("state", flat=True)),
            "escalation": {"id": escalation.pk, "state": escalation.state, "recovery": recovered_notices},
            "incident": str(incident.pk), "revisions": retained["results"], "recurrence": str(recurrence.pk),
            "historical": retained["incident"]["historical"], "resolution": proof,
            "stock_before_and_after": [before["physical_stock"], self.preservation()["physical_stock"]],
            "historical_approval": before["approval"], "real_push": 0, "outbound_accounting_operations": 0,
        }, default=str), flush=True)

    def test_phase11c_acknowledgment_and_notice_races(self):
        from .incident_notices import current_notice_policy

        peer, escalation = (user(self.brand, name) for name in ("race-peer", "race-escalation"))
        self.route()
        self.route(actor=peer, suffix="before-reassignment")
        self.route(actor=escalation)
        policy = self.policy([self.admin.pk, peer.pk], escalation.pk)
        scope = (self.brand.pk, 1)
        self.assertEqual(scoped_policy(*scope), ("DISABLED", None))
        with self.settings(TALLY_SYNTHETIC_INCIDENT_NOTICE_POLICIES={scope: {**policy, "reminder_count": 6}}):
            self.assertEqual(scoped_policy(*scope), ("UNAVAILABLE", None))
        with self.settings(TALLY_SYNTHETIC_INCIDENT_NOTICE_POLICIES={scope: policy}):
            candidate, stock, incident = self.open_hsn()
            with mock.patch.object(DiagnosticAcknowledgment.objects, "get_or_create", side_effect=RuntimeError("fixture")):
                self.assertEqual(self.acknowledge_incident(incident, 1).status_code, 500)
            self.assertFalse(DiagnosticAcknowledgment.objects.exists())
            first, same = self.race(lambda: self.acknowledge_incident(incident, 1),
                                    lambda: self.acknowledge_incident(incident, 1))
            self.assertEqual(first.data, same.data)
            self.assertEqual(DiagnosticAcknowledgment.objects.count(), 1)
            self.assertEqual(self.acknowledge_incident(incident, 1, peer).status_code, 200)
            with mock.patch.object(DiagnosticNotice.objects, "bulk_create", side_effect=RuntimeError("stage persistence")):
                self.revise_stock(stock, hsn="different-invalid")
                interrupted = self.work("item", candidate.pk, consume=False)
                with self.assertRaises(RuntimeError):
                    consume_work(interrupted.pk)
            incident.refresh_from_db()
            self.assertEqual(incident.revision, 1)
            self.assertTrue(DiagnosticWork.objects.filter(pk=interrupted.pk).exists())
            _, stale = self.race(lambda: consume_work(interrupted.pk), lambda: self.acknowledge_incident(incident, 1))
            self.assertEqual(stale.status_code, 409)
            incident.refresh_from_db()
            revision_two = incident.revisions.get(number=2)
            reminder = revision_two.notices.get(stage="REMINDER", sequence=1)
            with mock.patch.object(DiagnosticDelivery.objects, "bulk_create", side_effect=RuntimeError("notice intent")):
                with self.assertRaises(RuntimeError):
                    materialize_notice(reminder.pk, reminder.ready_at)
            reminder.refresh_from_db()
            self.assertEqual(reminder.state, "PENDING")
            self.assertFalse(reminder.deliveries.exists())
            with mock.patch("django.utils.timezone.now", return_value=reminder.ready_at):
                scheduled = self.race(lambda: materialize_notice(reminder.pk, reminder.ready_at),
                                      lambda: materialize_notice(reminder.pk, reminder.ready_at))
                self.assertEqual(scheduled, (True, False))
                self.assertEqual(reminder.deliveries.count(), 2)
                route = reminder.deliveries.get(recipient_id=peer.pk)
                endpoint = DeviceToken.objects.get(pk=route.endpoint_id)
                endpoint.user_id = escalation.pk
                endpoint.save()
                escal = revision_two.notices.get(stage="ESCALATION")
                self.assertIsNotNone(current_notice_policy(escal))
                self.assertTrue(materialize_notice(escal.pk, escal.ready_at))
            # Expel earlier outbox rows and measure the due escalation under the disabled policy.
            DiagnosticDelivery.objects.exclude(notice=escal).update(ready_at=escal.ready_at + timedelta(days=1))
            with (self.settings(TALLY_SYNTHETIC_INCIDENT_NOTICE_POLICIES={scope: False}),
                  mock.patch("django.utils.timezone.now", return_value=escal.ready_at)):
                recovered = claim_delivery()
                self.assertIsNone(recovered[1])
                self.assertEqual(escal.deliveries.get().failure, "notice_policy_changed")
            with mock.patch("django.utils.timezone.now", return_value=escal.ready_at + timedelta(days=2)):
                while (claimed := claim_delivery()) is not None:
                    if claimed[1]:
                        # Complete the claimed synthetic intent without a real transport call.
                        finish_delivery(*claimed, "ACCEPTED")
            self.assertEqual(DiagnosticDelivery.objects.get(pk=route.pk).failure, "endpoint_changed")
            _, revoked = self.race(
                lambda: get_user_model().objects.filter(pk=peer.pk).update(is_active=False),
                lambda: self.acknowledge_incident(incident, 2, peer),
            )
            self.assertEqual(revoked.status_code, 403)
            self.revise_stock(stock, hsn="6105")
            finishing = self.work("item", candidate.pk, consume=False)
            _, resolved = self.race(lambda: consume_work(finishing.pk), lambda: self.acknowledge_incident(incident, 2))
            self.assertEqual(resolved.status_code, 409)
            self.revise_stock(stock, hsn="")
            self.work("item", candidate.pk)
            opened = DiagnosticIncident.objects.get(identity=incident.identity, occurrence=2)
            stale_headers = headers(self.brand)
            _, advanced = self.race(
                lambda: advance_workspace_revision(tenant=self.brand, expected_revision=1),
                lambda: self.acknowledge_incident(opened, 1, at=stale_headers),
            )
            self.assertEqual(advanced.status_code, 409)
        print("PHASE11C_RACES " + json.dumps({
            "concurrent_replay": first.data, "independent_actors": 2, "material_revision_http": stale.status_code,
            "revoked_http": revoked.status_code, "resolution_race_http": resolved.status_code,
            "workspace_race_http": advanced.status_code,
            "concurrent_notice": scheduled, "rotated_endpoint": "endpoint_changed",
            "policy_disabled": escal.deliveries.get().failure, "ack_rollback": True,
            "stage_rollback": True, "intent_rollback": True,
        }, default=str), flush=True)

    def test_phase11c_retired_history_and_restoration(self):
        from .activation import authorize_activation

        escalation = user(self.brand, "restoration-escalation")
        self.route()
        policy = self.policy([self.admin.pk], escalation.pk)
        before = self.preservation()
        with self.settings(TALLY_SYNTHETIC_INCIDENT_NOTICE_POLICIES={(self.brand.pk, 1): policy}):
            item, _, old = self.open_hsn()
            self.assertEqual(self.acknowledge_incident(old, 1).status_code, 200)
            delayed = self.work("item", item.pk, consume=False)
            stale = headers(self.brand)
            retired = self.retire_current(self.first, 1)
            self.assertEqual(self.read(old, at=stale).status_code, 409)
            self.assertEqual(self.read(old).status_code, 404)
            self.assertEqual(self.read(old, params={"history": "true"}).status_code, 200)
            first_notice = old.revisions.get(number=1).notices.order_by("ready_at").first()
            destination, _, _ = self.prepare(retired, uuid4(), "Independent destination")
            capture = self.projection(destination)
            activated = self.activate(authorize_activation(**self.scope(destination, capture)), capture)
            self.assertEqual(self.read().data["count"], 0)
            other = operational_connections(self.brand.pk).get()
            self.register(other)
            other.refresh_from_db()
            retired_other = self.retire_current(other, activated["workspace_revision"])
            restored, _, _ = self.prepare(retired_other, self.a.verified_tally_company_guid, "Restored company")
            proven = self.projection(restored, restore=True)
            result = self.activate(authorize_activation(**self.scope(restored, proven)), proven, "RESTORE")
            self.assertNotEqual(result["destination_connection_id"], old.connection_id)
            self.assertGreater(result["workspace_revision"], old.workspace_revision)
            self.assertTrue(materialize_notice(first_notice.pk, first_notice.ready_at))
            first_notice.refresh_from_db()
            self.assertEqual(first_notice.state, "SUPERSEDED")
            self.assertFalse(first_notice.deliveries.exists())
            self.assertEqual(self.read(old).status_code, 404)
            self.assertEqual(self.read(old, actor=self.agent.user, params={"history": "true"}).status_code, 403)
            history = self.read(old, params={"history": "true"}).data
            self.assertFalse(history["can_acknowledge"])
            self.assertIsNone(history["finding"]["destination"])
            self.assertEqual(DiagnosticAcknowledgment.objects.filter(revision__incident=old).count(), 1)
            self.assertTrue(consume_work(delayed.pk))
            self.assertFalse(DiagnosticWork.objects.filter(pk=delayed.pk).exists())
            old.refresh_from_db()
            self.assertEqual(old.state, "SUPERSEDED")
            self.assertEqual(old.revisions.get(number=1).acknowledgments.count(), 1)
            self.assertEqual(self.read().data["count"], 0)
        after = self.preservation()
        self.assertEqual((before["physical_stock"], before["approval"]), (after["physical_stock"], after["approval"]))
        print("PHASE11C_HISTORY " + json.dumps({
            "incident": str(old.pk), "original_generation": old.workspace_revision,
            "restored_generation": result["workspace_revision"], "old_delivery": first_notice.state,
            "retained_ack": history["acknowledgment"], "old_work_consumed": True, "approval_sha256": after["approval"],
            "stock_before_and_after": [before["physical_stock"], after["physical_stock"]],
        }, default=str), flush=True)

    def test_bounded_discovery_lifecycle_and_broker_recovery(self):
        self.route()
        valid, _ = self.fixture_mapping(hsn="6105", category="Valid")
        Item.objects.bulk_create([Item(brand=self.brand, name=f"Earlier {i}", item_type=valid.item_type, price="5") for i in range(31)])
        item, stock = self.fixture_mapping()
        before = self.preservation()
        sampled = self.admin_api().get("/api/tally/diagnostics/", {"feature": "accounting", "entity_type": "item"},
                                       **headers(self.brand))
        self.assertEqual(sampled.status_code, 200, sampled.data)
        self.assertNotIn(item.pk, {row["entity_id"] for row in sampled.data["results"]})
        self.enqueue.side_effect = OSError("simulated broker outage")
        event = self.work("item", item.pk, consume=False)
        self.assertFalse(DiagnosticIncident.objects.exists())
        seed_sweeps()
        sweep = DiagnosticWork.objects.get(brand=self.brand, lane="sweep")
        sweep.cursor = {"lane": SWEEP_LANES.index("item")}
        sweep.save(update_fields=["cursor"])
        cursors = []
        for step in range(3):
            DiagnosticWork.objects.filter(pk=sweep.pk).update(available_at=timezone.now())
            self.assertTrue(consume_work(sweep.pk))
            sweep.refresh_from_db()
            cursors.append(sweep.cursor)
            if step == 0:
                with transaction.atomic():
                    self.assertTrue(enqueue_work(self.brand.pk, "sweep"))
                sweep.refresh_from_db()
                self.assertEqual(sweep.cursor, cursors[0])
        incident = DiagnosticIncident.objects.get(reason="stock_master_hsn_invalid", entity_key=str(item.pk))
        self.assertEqual(sweep.cursor["evaluations"]["item"], "PARTIAL")
        intent = DiagnosticDelivery.objects.get(revision__incident=incident)
        self.assertEqual(intent.state, "PENDING")

        def mock_transport(*args):
            self.assertFalse(connection.in_atomic_block)

        with (mock.patch("apps.notification.tasks._get_fcm_app", return_value=object()),
              mock.patch("apps.notification.tasks.submit_fcm", side_effect=mock_transport) as send):
            recovered = recover_diagnostic_incidents.run()
            self.assertEqual(recovered["deliveries"], 1)
            self.assertEqual(send.call_count, 1)
            self.assertFalse(connection.in_atomic_block)
            args = send.call_args.args
            self.assertEqual(args[4]["incident_id"], str(incident.pk))
            self.assertNotIn(item.name, args[2] + args[3])
            self.assertNotIn("route", args[4])
        self.assertFalse(DiagnosticWork.objects.filter(pk=event.pk).exists())
        intent.refresh_from_db()
        self.assertEqual(intent.state, "ACCEPTED")
        for _ in range(3):
            self.work("item", item.pk)
        self.assertEqual(incident.revisions.count(), 1)
        self.assertEqual(DiagnosticDelivery.objects.filter(revision__incident=incident).count(), 1)

        self.revise_stock(stock, hsn="invalid")
        self.work("item", item.pk)
        self.assertEqual(list(incident.revisions.order_by("number").values_list("transition", flat=True)), ["OPENED", "CHANGED"])
        self.assertEqual(DiagnosticDelivery.objects.filter(revision__incident=incident).count(), 2)
        self.revise_stock(stock, hsn="6105", last_seen_at=self.as_of + timedelta(hours=1))
        self.work("item", item.pk)
        incident.refresh_from_db()
        self.assertEqual(incident.state, "OPEN")
        self.revise_stock(stock, last_seen_at=self.as_of)
        self.work("item", item.pk)
        incident.refresh_from_db()
        self.assertEqual(incident.state, "RESOLVED")
        self.revise_stock(stock, hsn="")
        self.work("item", item.pk)
        reopened = DiagnosticIncident.objects.get(identity=incident.identity, occurrence=2)
        self.assertNotEqual(incident.pk, reopened.pk)

        self.assertEqual(self.read(reopened).status_code, 200)
        self.assertEqual(self.read(reopened, actor=self.agent.user).status_code, 403)
        another_brand = Brand.objects.create(name="Unrelated incident tenant")
        outsider = user(another_brand, "foreign-incident-admin")
        self.assertEqual(self.read(reopened, actor=outsider, params={"company": self.brand.pk}).status_code, 403)
        platform = user(another_brand, "incident-platform")
        get_user_model().objects.filter(pk=platform.pk).update(is_superuser=True)
        platform.refresh_from_db()
        self.assertEqual(self.read(reopened, actor=platform).status_code, 400)
        self.assertEqual(self.read(reopened, actor=platform, params={"company": self.brand.pk}).status_code, 200)
        self.assertEqual(before, self.preservation())
        stale = headers(self.brand)
        advance_workspace_revision(tenant=self.brand, expected_revision=1)
        self.assertEqual(self.read(reopened, at=stale).status_code, 409)
        self.assertEqual(self.read(reopened).status_code, 404)
        seed_sweeps()
        current_sweep = DiagnosticWork.objects.get(brand=self.brand, workspace_revision=2, lane="sweep")
        old_scope = DiagnosticIncident.objects.filter(brand=self.brand, workspace_revision=1, state="OPEN")
        historical_batches = []
        remaining = old_scope.count()
        while remaining:
            DiagnosticWork.objects.filter(pk=current_sweep.pk).update(available_at=timezone.now())
            self.assertTrue(consume_work(current_sweep.pk))
            current = old_scope.count()
            self.assertEqual(remaining - current, min(remaining, WORK_SIZE))
            historical_batches.append(remaining - current)
            remaining = current
        reopened.refresh_from_db()
        self.assertEqual(reopened.state, "SUPERSEDED")
        self.assertEqual(self.read(reopened, at=stale).status_code, 409)
        self.assertEqual(self.read(reopened).status_code, 404)
        retained = self.read(reopened, params={"history": "true"})
        self.assertEqual(retained.status_code, 200)
        self.assertIsNone(retained.data["finding"]["destination"])
        self.assertEqual(self.read(reopened, actor=self.agent.user, params={"history": "true"}).status_code, 403)
        print("PHASE11B_LIFECYCLE " + json.dumps({
            "outside_sample_item": item.pk, "sweep_cursors": cursors, "queued_before_broker_failure": event.pk,
            "recovery": recovered, "intent": {"id": intent.pk, "state": intent.state, "attempts": intent.attempts},
            "original": str(incident.pk), "occurrence_2": str(reopened.pk),
            "revisions": list(incident.revisions.order_by("number").values("number", "transition", "fingerprint", "finding")),
            "duplicate_revisions": 0, "duplicate_intents": 0, "failed_evaluation_retained_open": True,
            "retained_state": retained.data["incident"], "historical_batches": historical_batches,
            "historical_push": 404, "stale_workspace": 409,
            "historical_agent": 403, "foreign_admin": 403, "unscoped_platform": 400, "scoped_platform": 200,
            "physical_stock": before["physical_stock"], "approved_invoice_sha256": before["approval"],
            "physical_and_accounting_preserved": True, "real_push": 0, "outbound_accounting_operations": 0,
        }, default=str), flush=True)

    @skipUnless(os.environ.get("STOCKFLOW_PHASE12D3_INCIDENT_LOAD") == "1", "requires the Phase 12D3 load rehearsal")
    def test_sustained_work_and_delivery_across_recovery_windows(self):
        self.route()
        self.enqueue.side_effect = OSError("simulated broker outage")
        seed_sweeps()
        sweep = DiagnosticWork.objects.get(brand=self.brand, lane="sweep")
        sweep.cursor = {"lane": SWEEP_LANES.index("item")}
        sweep.save(update_fields=["cursor"])
        measured, ids = [], []
        start = timezone.now()

        extended = os.environ.get("STOCKFLOW_PHASE13A_INCIDENT_LOAD") == "1"
        windows = 12 if extended else 6
        independent = Brand.objects.create(name="Notification load sibling") if extended else None
        outsider = user(independent, "incident-load-outsider") if extended else None

        def recover():
            close_old_connections()
            try:
                return recover_diagnostic_incidents.run()
            finally:
                close_old_connections()

        def send(*args):
            self.assertFalse(connection.in_atomic_block)

        with (mock.patch("apps.notification.tasks._get_fcm_app", return_value=object()),
              mock.patch("apps.notification.tasks.submit_fcm", side_effect=send) as submitted):
            for window in range(windows):
                now = start + timedelta(seconds=10 * window)
                with mock.patch("django.utils.timezone.now", return_value=now):
                    begin = perf_counter()
                    for index in range(8):
                        item, _ = self.fixture_mapping(category=f"Window {window} item {index}")
                        ids.append(str(item.pk))
                        self.work("item", item.pk, consume=False)
                    previous = DiagnosticWork.objects.get(pk=sweep.pk).cursor
                    with transaction.atomic():
                        self.assertTrue(enqueue_work(self.brand.pk, "sweep"))
                    self.assertEqual(DiagnosticWork.objects.get(pk=sweep.pk).cursor, previous)
                    pending = DiagnosticWork.objects.filter(brand=self.brand, lane="item")
                    oldest = pending.order_by("available_at").values_list("available_at", flat=True).first()
                    queued = pending.count()
                    load = {}
                    if extended and window >= 2:
                        from .test_scheduler_performance import profile
                        def request(actor, brand, path, params):
                            close_old_connections()
                            try:
                                response, stats = profile(lambda: self.admin_api(actor).get(path, params, **headers(brand)))
                                self.assertEqual(response.status_code, 200, response.data)
                                return stats
                            finally:
                                close_old_connections()
                        with ThreadPoolExecutor(max_workers=5) as pool:
                            workers = [pool.submit(recover) for _ in range(2)]
                            requests = {label: pool.submit(request, actor, brand, path, params)
                                for label, actor, brand, path, params in (
                                    ("orders", self.admin, self.brand, "/api/orders/", {}),
                                    ("finance", self.admin, self.brand, "/api/tally/outstanding/summary/", {"report": "financial"}),
                                    ("sibling", outsider, independent, "/api/orders/", {}))}
                            totals = [worker.result(timeout=90) for worker in workers]
                            load = {name: task.result(timeout=90) for name, task in requests.items()}
                        result = {key: sum(value.get(key, 0) for value in totals) for key in ("work", "deliveries")}
                    else:
                        result = recover_diagnostic_incidents.run() if window >= 2 else {"work": 0, "deliveries": 0}
                    measured.append({"window": window, "arrival": 8, "synthetic_seconds_between_windows": 10,
                        "pending_before": queued, "pending_after": pending.count(), "overlapping_requests": load,
                        "sweep": DiagnosticWork.objects.get(pk=sweep.pk).cursor,
                        "oldest_pending_before_seconds": (now - oldest).total_seconds(),
                        "elapsed_ms": round((perf_counter() - begin) * 1000, 3), **result})
            with mock.patch("django.utils.timezone.now", return_value=start + timedelta(seconds=windows * 10)):
                for _ in range(4):
                    if not pending.exists():
                        break
                    recover_diagnostic_incidents.run()
            self.assertFalse(pending.exists())
            incidents = DiagnosticIncident.objects.filter(brand=self.brand, entity_key__in=ids,
                                                        reason="stock_master_hsn_invalid")
            self.assertEqual(incidents.count(), len(ids))
            self.assertEqual(DiagnosticDelivery.objects.filter(revision__incident__in=incidents,
                                                               state="ACCEPTED").count(), len(ids))
            self.assertEqual(DiagnosticRevision.objects.filter(incident__in=incidents).count(), len(ids))
            self.assertEqual(submitted.call_count, len(ids))
        print("PHASE12D3_INCIDENT_LOAD " + json.dumps({"windows": measured, "expected": len(ids),
            "accepted": len(ids), "broker_submission_attempts": self.enqueue.call_count,
            "real_deliveries": 0}), flush=True)

    def test_claim_crash_ambiguity_bounded_retry_and_authorization(self):
        self.route()
        item, _, incident = self.open_hsn()
        row = DiagnosticDelivery.objects.get(revision__incident=incident)
        ready = Barrier(2)

        def competing_claim():
            close_old_connections()
            try:
                ready.wait(timeout=12)
                return claim_delivery()
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(competing_claim) for _ in range(2)]
            claimed = [future.result(timeout=20) for future in futures]
        self.assertEqual(sum(claim is not None for claim in claimed), 1)
        first = next(claim for claim in claimed if claim is not None)
        self.assertEqual(first[0], row.pk)
        DiagnosticDelivery.objects.filter(pk=row.pk).update(ready_at=timezone.now() - LEASE)
        second = claim_delivery()
        self.assertNotEqual(first, second)
        row.refresh_from_db()
        self.assertFalse(row.ambiguous)
        self.assertIsNotNone(prepare_send(*second))
        DiagnosticDelivery.objects.filter(pk=row.pk).update(ready_at=timezone.now() - LEASE)
        final_claim = claim_delivery()
        self.assertFalse(finish_delivery(*second, "ACCEPTED"))
        row.refresh_from_db()
        self.assertTrue(row.ambiguous)
        prepared, endpoint = prepare_send(*final_claim)
        from .incident_delivery import transport
        with (mock.patch("apps.notification.tasks._get_fcm_app", return_value=object()),
              mock.patch("apps.notification.tasks.submit_fcm", side_effect=TimeoutError)):
            result = transport(prepared, endpoint)
            self.assertEqual(result, ("RETRY", "transport_uncertain", True, False))
            self.assertTrue(finish_delivery(*final_claim, result[0], result[1], ambiguous=result[2]))
            row.refresh_from_db()
            self.assertGreater(row.ready_at, timezone.now())
            self.assertIsNone(claim_delivery())
            while row.attempts < MAX_ATTEMPTS:
                DiagnosticDelivery.objects.filter(pk=row.pk).update(ready_at=timezone.now() - timedelta(seconds=1))
                self.assertTrue(deliver_next())
                row.refresh_from_db()
        self.assertEqual((row.state, row.attempts, row.ambiguous), ("EXHAUSTED", MAX_ATTEMPTS, True))

        second_admin = user(self.brand, "incident-recipient-revoked")
        self.route(actor=second_admin, suffix="revoked")
        self.route(suffix="second-device")
        self.route(kind="WEB")
        stock = TallyStockMaster.objects.get(name=item.item_type.name, connection=self.first)
        self.revise_stock(stock, hsn="invalid")
        self.work("item", item.pk)
        get_user_model().objects.filter(pk=second_admin.pk).update(is_active=False)
        from pywebpush import WebPushException
        rejected = WebPushException("fixture only", response=mock.Mock(status_code=410))
        with (self.settings(PRIVATE_VAPID_KEY="synthetic"),
              mock.patch("apps.notification.tasks._get_fcm_app", return_value=object()),
              mock.patch("apps.notification.tasks.submit_fcm") as fcm,
              mock.patch("apps.notification.tasks.submit_web_push", side_effect=rejected) as web):
            while deliver_next():
                pass
        rows = list(DiagnosticDelivery.objects.filter(revision__incident=incident, revision__number=2)
                    .order_by("state").values("channel", "state", "failure", "ambiguous", "attempts"))
        self.assertEqual({row["state"] for row in rows}, {"ACCEPTED", "PERMANENT", "REVOKED"})
        self.assertEqual((fcm.call_count, web.call_count), (2, 1))
        self.assertFalse(PushSubscription.objects.exists())
        print("PHASE11B_DELIVERY " + json.dumps({
            "competing_claims_succeeded": sum(claim is not None for claim in claimed),
            "before_send_crash_ambiguous": False, "after_prepare_crash_ambiguous": True,
            "stale_claim_result_rejected": True, "lost_response": "transport_uncertain",
            "exhausted_attempts": row.attempts,
            "terminal_revision_two": rows, "real_push": 0,
        }), flush=True)

    def test_transactional_rollback_and_competing_workers(self):
        self.route()
        item, stock = self.fixture_mapping()
        with mock.patch.object(DiagnosticWork.objects, "get_or_create", side_effect=RuntimeError("queue")):
            with self.assertRaises(RuntimeError), commercial_operation(self.brand.pk):
                TallyStockMaster.objects.filter(pk=stock.pk).update(hsn="6105")
                enqueue_work(self.brand.pk, "item", item.pk)
        stock.refresh_from_db()
        self.assertEqual(stock.hsn, "")
        work = self.work("item", item.pk, consume=False)
        duplicate = self.work("item", item.pk, consume=False)
        self.assertEqual((work.pk, duplicate.version), (duplicate.pk, 2))
        for manager, method in ((DiagnosticIncident.objects, "create"), (DiagnosticRevision.objects, "create"),
                                (DiagnosticDelivery.objects, "bulk_create")):
            with mock.patch.object(manager, method, side_effect=RuntimeError("rolled back")), self.assertRaises(RuntimeError):
                consume_work(work.pk)
            self.assertFalse(DiagnosticIncident.objects.exists())
            self.assertFalse(DiagnosticRevision.objects.exists())
            self.assertFalse(DiagnosticDelivery.objects.exists())
            self.assertTrue(DiagnosticWork.objects.filter(pk=work.pk).exists())
        ready = Barrier(2)

        def worker():
            close_old_connections()
            try:
                ready.wait(timeout=12)
                return consume_work(work.pk)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as workers:
            futures = [workers.submit(worker) for _ in range(2)]
            results = [future.result(timeout=20) for future in futures]
        self.assertEqual(sorted(results), [False, True])
        incident = DiagnosticIncident.objects.get()
        self.assertEqual((incident.revisions.count(), DiagnosticDelivery.objects.count()), (1, 1))
        row = DiagnosticDelivery.objects.get()
        with mock.patch.object(DiagnosticDelivery, "save", side_effect=RuntimeError("claim")), self.assertRaises(RuntimeError):
            claim_delivery()
        row.refresh_from_db()
        self.assertEqual(row.state, "PENDING")
        claim = claim_delivery()
        self.assertIsNotNone(prepare_send(*claim))
        with mock.patch.object(DiagnosticDelivery, "save", side_effect=RuntimeError("result")), self.assertRaises(RuntimeError):
            finish_delivery(*claim, "ACCEPTED")
        row.refresh_from_db()
        self.assertEqual(row.state, "PROCESSING")
        self.revise_stock(stock, hsn="6105")
        clearing = self.work("item", item.pk, consume=False)
        with mock.patch("apps.tally.incidents.revise", side_effect=RuntimeError("resolve")), self.assertRaises(RuntimeError):
            consume_work(clearing.pk)
        self.assertEqual(DiagnosticIncident.objects.get(pk=incident.pk).state, "OPEN")
        self.assertTrue(consume_work(clearing.pk))
        self.assertEqual(DiagnosticIncident.objects.get(pk=incident.pk).state, "RESOLVED")
        row.refresh_from_db()
        self.assertEqual((row.state, row.ambiguous), ("SUPERSEDED", True))
        self.assertFalse(finish_delivery(*claim, "ACCEPTED"))
        self.revise_stock(stock, hsn="")
        reordered = self.work("item", item.pk, consume=False)
        _, consumed_after_correction = self.race(
            lambda: self.revise_stock(stock, hsn="6105"), lambda: consume_work(reordered.pk),
        )
        self.assertTrue(consumed_after_correction)
        self.assertEqual(DiagnosticIncident.objects.filter(identity=incident.identity).count(), 1)
        elsewhere = Brand.objects.create(name="Independent incident Brand")
        dataset, technical, proof = accounting_fixture(elsewhere)
        bind(elsewhere, dataset, technical, proof)
        CommercialDataset.objects.filter(pk=dataset.pk).update(status="ACTIVE")
        advance_workspace_revision(tenant=elsewhere, expected_revision=0)
        with transaction.atomic():
            self.assertTrue(enqueue_work(elsewhere.pk, "accounting"))
        other_work = DiagnosticWork.objects.get(brand=elsewhere, lane="accounting")

        def outside():
            close_old_connections()
            try:
                return consume_work(other_work.pk)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=1) as workers, commercial_operation(self.brand.pk):
            self.assertTrue(workers.submit(outside).result(timeout=20))
        self.assertTrue(DiagnosticIncident.objects.filter(brand=elsewhere).exists())
        print("PHASE11B_ROLLBACK " + json.dumps({"atomic_source_work": True, "creation_failures_rolled_back": 3,
            "competing_workers": results, "claim_rollback": True, "terminal_rollback": True,
            "resolution_rollback": True, "superseded_prior_result_rejected": True,
            "delayed_event_evaluated_after_competing_source_correction": True,
            "unrelated_brand_processed_under_other_brand_lock": True}), flush=True)

    def test_independent_sources_periods_and_fleet_pause(self):
        voucher = TallyVoucherType.objects.create(company=self.brand, connection=self.first, name="Synthetic Sales",
            external_id="f78aea08-352d-43fa-a967-9cc1fc16ae23", is_inventory_voucher=True, last_seen_at=self.as_of)
        self.first.accounting_config = {"voucher_type_id": voucher.pk, "voucher_type": voucher.name,
                                       "tax_ledgers": [{"ledger_id": 999999, "rate": "5"}]}
        self.first.save(update_fields=["accounting_config"])
        self.work("accounting")
        reasons = list(DiagnosticIncident.objects.filter(reason__in=("tax_ledger_unverified", "voucher_numbering_unverified"))
                       .order_by("reason"))
        self.assertEqual(len(reasons), 2)
        self.assertEqual(reasons[0].evidence_fingerprint, reasons[1].evidence_fingerprint)
        self.assertNotEqual(reasons[0].identity, reasons[1].identity)
        from apps.customers.models import Customer
        customer = Customer.objects.create(company=self.brand, dataset=self.a, name="Unverified")
        self.work("customer", customer.pk)
        self.assertTrue(DiagnosticIncident.objects.filter(entity_key=str(customer.pk), reason="customer_ledger_not_verified").exists())
        self.job.status, self.job.error_code = "NEEDS_REVIEW", "OUTCOME_UNKNOWN"
        self.job.save(update_fields=["status", "error_code"])
        self.work("invoice", self.invoice.pk)
        self.assertTrue(DiagnosticIncident.objects.filter(reason="OUTCOME_UNKNOWN", state="OPEN").exists())

        verified = self.start()
        self.assertEqual(self.batch(verified, [self.row()]).status_code, 200)
        self.assertEqual(self.endpoint(verified, "finalize").status_code, 200)
        failed = self.start()
        self.assertEqual(self.endpoint(failed, "fail").status_code, 200)
        self.work("financial")
        failed_finding = DiagnosticRevision.objects.get(incident__reason="capture_failed", incident__entity_key="outstanding").finding
        self.assertEqual(failed_finding["evidence"]["reference"]["retained_capture"]["capture_id"], verified[0])
        self.company, self.accounting_date = self.first.external_id, date(2026, 10, 31)
        periods = ("2026-07-01/2026-07-31", "2026-08-01/2026-08-31")
        for period in periods:
            start, end = period.split("/")
            opened = self.start_history([], [], period_start=start, period_end=end, completeness="INCOMPLETE")
            self.assertEqual(self.endpoint(opened, "fail").status_code, 200)
        seed_sweeps()
        sweep = DiagnosticWork.objects.get(brand=self.brand, lane="sweep")
        DiagnosticWork.objects.filter(pk=sweep.pk).update(cursor={"lane": SWEEP_LANES.index("financial_periods")})
        self.assertTrue(consume_work(sweep.pk))
        self.assertEqual(set(DiagnosticWork.objects.filter(lane="financial_period").values_list("entity_key", flat=True)), set(periods))
        for period in periods:
            self.work("financial_period", period)
        independent = list(DiagnosticRevision.objects.filter(incident__reason="capture_failed", incident__entity_key="activity")
                           .values_list("incident_id", "finding"))
        self.assertEqual({"/".join(row[1]["period"]) for row in independent if row[1].get("period")}, set(periods))
        recovery = self.start_history([], [], period_start="2026-07-01", period_end="2026-07-31")
        self.assertEqual(test_voucher_history.VoucherHistoryTests.batch(self, recovery, [], []).status_code, 200)
        self.assertEqual(self.endpoint(recovery, "finalize").status_code, 200)
        self.work("financial_period", periods[0])
        period_states = {"/".join(row[1]["period"]): DiagnosticIncident.objects.get(pk=row[0]).state for row in independent}
        self.assertEqual(period_states, {periods[0]: "RESOLVED", periods[1]: "OPEN"})

        with self.settings(TALLY_SYNTHETIC_FLEET_ENABLED=True):
            one, two = self.initialize(2)
            pause = self.admin_fleet("pause", purpose="MAINTENANCE").data["pause"]
            ack = self.acknowledge(one, pause, {**self.clear, "ledger": "REPORT_PENDING", "invoice": "REPORT_PENDING"})
            self.assertEqual(ack.status_code, 200, ack.data)
            self.work("fleet")
            pending = list(DiagnosticRevision.objects.filter(incident__reason="REPORT_PENDING").values_list("finding", flat=True))
            self.assertEqual({row["operation"] for row in pending}, {"ledger", "invoice"})
            self.assertEqual({row["entity_id"] for row in pending}, {one["installation"]})
            missing = DiagnosticIncident.objects.get(reason="INSTALLATION_ACK_MISSING", entity_key=two["installation"])
            self.assertEqual(self.admin_fleet("resume", pause=pause).status_code, 200)
            replacement = self.admin_fleet("pause", purpose="RETIREMENT").data["pause"]
            self.work("fleet")
            missing.refresh_from_db()
            self.assertEqual(missing.state, "SUPERSEDED")
            fresh = DiagnosticIncident.objects.get(reason="INSTALLATION_ACK_MISSING", entity_key=two["installation"], state="OPEN")
            self.assertNotEqual(missing.identity, fresh.identity)
            self.assertEqual(fresh.revisions.get(number=1).finding["cycle"], replacement)
        self.job.refresh_from_db()
        self.assertEqual((self.job.status, self.job.error_code), ("NEEDS_REVIEW", "OUTCOME_UNKNOWN"))
        print("PHASE11B_SOURCES " + json.dumps({"independent_accounting_reasons": [row.reason for row in reasons],
            "unverified_customer": customer.pk, "unknown_create_held": True, "retained_financial": failed_finding,
            "periods": [row[1] for row in independent], "period_states": period_states,
            "fleet_pending": pending, "old_pause": pause,
            "replacement_pause": replacement, "old_incident_state": missing.state, "outbound_accounting_operations": 0}, default=str), flush=True)

    def test_repeatable_discovery_claim_and_contention_measurements(self):
        from . import incidents
        from .tasks import WORK_PASS
        from .test_scheduler_performance import measure_overlap

        stats = []

        def measure(callback):
            queries, locks, intent_cost = [], [], {"queries": 0, "ms": 0.0}
            build_intents = incidents.synthetic_alerts

            def trace(execute, sql, params, many, context):
                before = perf_counter()
                result = execute(sql, params, many, context)
                queries.append(sql)
                if "business_brand" in sql and "FOR UPDATE" in sql:
                    locks.append((perf_counter(), round((perf_counter() - before) * 1000, 3)))
                return result

            def measure_intents(*args):
                before_queries = len(queries)
                before = perf_counter()
                result = build_intents(*args)
                intent_cost["queries"] += len(queries) - before_queries
                intent_cost["ms"] += (perf_counter() - before) * 1000
                return result

            start = perf_counter()
            with connection.execute_wrapper(trace), mock.patch.object(incidents, "synthetic_alerts", measure_intents):
                callback()
            end = perf_counter()
            return {"queries": len(queries), "ms": round((end - start) * 1000, 3),
                    "intent_creation": {**intent_cost, "ms": round(intent_cost["ms"], 3)},
                    "brand_wait_ms": [wait for _, wait in locks],
                    "lock_return_to_transaction_end_ms": round((end - locks[0][0]) * 1000, 3) if locks else None}

        self.route()
        for count, admins in ((1, 1), (12, 8)):
            if admins > 1:
                for index in range(admins - 1):
                    actor = user(self.brand, f"incident-bench-{index}")
                    self.route(actor=actor)
            item, _ = self.fixture_mapping(category=f"Set {count}")
            peers = Item.objects.bulk_create([
                Item(brand=self.brand, name=f"Item {index}", item_type=item.item_type, price="24.00")
                for index in range(count - 1)
            ])
            sweep, _ = DiagnosticWork.objects.get_or_create(
                brand=self.brand, workspace_revision=1, lane="sweep",
            )
            cursor = {"lane": SWEEP_LANES.index("item"), "after": item.pk - 1,
                      "upper": peers[-1].pk if peers else item.pk}
            DiagnosticWork.objects.filter(pk=sweep.pk).update(cursor=cursor, available_at=timezone.now())
            before = DiagnosticDelivery.objects.count()
            opened = measure(lambda: self.assertTrue(consume_work(sweep.pk)))
            self.assertEqual(DiagnosticDelivery.objects.count() - before, count * admins)
            DiagnosticWork.objects.filter(pk=sweep.pk).update(cursor=cursor, available_at=timezone.now())
            duplicate = measure(lambda: self.assertTrue(consume_work(sweep.pk)))
            self.assertEqual(DiagnosticDelivery.objects.count() - before, count * admins)
            stats.append({"candidates": count, "recipients": admins, "new_intents": count * admins,
                          "discovery_and_intents": opened, "duplicate_recheck": duplicate})
        held = self.work("item", item.pk, consume=False)
        scoped = headers(self.brand)
        order_effect = measure_overlap(self.brand.pk, lambda: consume_work(held.pk),
            lambda: self.admin_api().post("/api/orders/", {"customer": self.customer.pk, "agent": self.agent.pk},
                                          format="json", **scoped))
        self.assertEqual(order_effect["status"], 201)
        order = Order.objects.create(customer=self.customer, agent=self.agent, dataset=self.a, status="PENDING")
        line = OrderItem.objects.create(order=order, item=self.variant.item, variant=self.variant, item_name="Synthetic",
            item_price="25.00", size_group="M,L,XL", item_type="gents", quantity=1, packed_quantity=0, stock_reserved=True)
        work = self.work("item", item.pk, consume=False)
        packing_effect = measure_overlap(self.brand.pk, lambda: consume_work(work.pk),
            lambda: self.admin_api().patch(f"/api/orders/order-items/{line.pk}/", {"packed_quantity": 3},
                                           format="json", **scoped))
        self.assertEqual(packing_effect["status"], 200)
        claimed = []
        claims = measure(lambda: claimed.extend(claim_delivery() for _ in range(12)))
        self.assertEqual(len({row[0] for row in claimed}), 12)
        valid, _ = self.fixture_mapping(hsn="6105", category="Backlog")
        backlog = Item.objects.bulk_create([
            Item(brand=self.brand, name=f"Backlog {index}", item_type=valid.item_type, price="24.00")
            for index in range(WORK_PASS + 5)
        ])
        DiagnosticWork.objects.exclude(lane="item").update(available_at=timezone.now() + timedelta(minutes=5))
        self.assertFalse(DiagnosticWork.objects.filter(lane="item").exists())
        for candidate in backlog:
            self.work("item", candidate.pk, consume=False)
        recovered = []
        with mock.patch("apps.tally.tasks.deliver_next", return_value=False):
            recovery_cost = measure(lambda: recovered.extend(recover_diagnostic_incidents.run()["work"] for _ in range(2)))
        self.assertEqual(recovered, [WORK_PASS, 5])
        self.assertFalse(DiagnosticWork.objects.filter(lane="item").exists())
        retained = {}
        with connection.cursor() as cursor:
            for model in (DiagnosticIncident, DiagnosticRevision, DiagnosticDelivery):
                table = connection.ops.quote_name(model._meta.db_table)
                cursor.execute(f"SELECT count(*), sum(pg_column_size({table})) FROM {table}")
                count, size = cursor.fetchone()
                retained[model.__name__] = {"rows": count, "row_bytes": size}
        print("PHASE11B_PERFORMANCE " + json.dumps({"batched": stats, "claims_12": claims,
            "backlog": {"queued": len(backlog), "recovered_per_pass": recovered,
                        "queries": recovery_cost["queries"], "ms": recovery_cost["ms"]},
            "order_overlap": order_effect, "packing_overlap": packing_effect, "retained": retained}), flush=True)

        def overview(extra):
            response = self.admin_api().get("/api/tally/diagnostics/", extra, **scoped)
            self.assertEqual(response.status_code, 200, response.data)
            return response.data

        live = measure(lambda: overview({}))
        dashboard = measure(lambda: self.assertIn("integration_health", overview({"overview": "true"})))
        self.assertEqual(dashboard["brand_wait_ms"], [])
        lists = {}
        for size in (1, 50):
            lists[size] = measure(lambda: self.assertEqual(self.read(params={"page_size": size}).status_code, 200))

        admins = list(get_user_model().objects.filter(username__startswith="incident-bench-")
                      .order_by("pk").values_list("pk", flat=True))
        policy = self.policy([self.admin.pk, *admins[:-1]], admins[-1])
        with self.settings(TALLY_SYNTHETIC_INCIDENT_NOTICE_POLICIES={(self.brand.pk, 1): policy}):
            item, stock = self.fixture_mapping(category="Reminder performance")
            self.work("item", item.pk)
            incident = DiagnosticIncident.objects.get(entity_key=str(item.pk), reason="stock_master_hsn_invalid")
            revision = incident.revisions.get(number=1)
            reminder = revision.notices.get(stage="REMINDER", sequence=1)
            escalation = revision.notices.get(stage="ESCALATION")
            reminder_cost = measure(lambda: self.assertTrue(materialize_notice(reminder.pk, reminder.ready_at)))
            escal_cost = measure(lambda: self.assertTrue(materialize_notice(escalation.pk, escalation.ready_at)))
            self.assertEqual((reminder.deliveries.count(), escalation.deliveries.count()), (7, 1))
            acknowledge_cost = measure(lambda: self.assertEqual(self.acknowledge_incident(incident, 1).status_code, 200))
            detail_cost = measure(lambda: self.assertEqual(self.read(incident, params={"page_size": 1}).status_code, 200))
            if os.environ.get("STOCKFLOW_PHASE10C_BENCHMARK") == "phase12":
                self.revise_stock(stock, hsn="materially-changed")
                pending = self.work("item", item.pk, consume=False)
                material = measure(lambda: self.assertTrue(consume_work(pending.pk)))
                self.assertEqual(incident.revisions.order_by("-number").first().transition, "CHANGED")
                self.revise_stock(stock, hsn="6105")
                pending = self.work("item", item.pk, consume=False)
                resolution = measure(lambda: self.assertTrue(consume_work(pending.pk)))
                incident.refresh_from_db()
                self.assertEqual(incident.state, "RESOLVED")
                print("PHASE12A_TRANSITION_COST " + json.dumps({"revision": material, "resolution": resolution}), flush=True)
        print("PHASE11C_PERFORMANCE " + json.dumps({
            "live_projection": live, "dashboard": dashboard, "incident_pages": lists, "revision_page": detail_cost,
            "acknowledgment": acknowledge_cost, "reminder": {**reminder_cost, "intents": 7},
            "escalation": {**escal_cost, "intents": 1},
        }), flush=True)

    def test_additive_migration_preserves_populated_subscriptions_and_fences_reverse(self):
        token = self.route()
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        previous = [("tally", "0049_tallyfleetstate")]
        durable = [("tally", "0050_diagnostic_incidents")]
        try:
            MigrationExecutor(connection).migrate(previous)
            self.assertEqual(DeviceToken.objects.get(pk=token.pk).user_id, self.admin.pk)
            executor = MigrationExecutor(connection)
            executor.migrate(durable)
            old = executor.loader.project_state(durable).apps
            incident_model = old.get_model("tally", "DiagnosticIncident")
            self.assertFalse(incident_model.objects.exists())
            incident_id = incident_model.objects.create(
                brand_id=self.brand.pk, dataset_id=self.a.pk, connection_id=self.first.pk, workspace_revision=1,
                identity="b" * 64, occurrence=1, feature="accounting", entity_type="item",
                entity_key=str(self.variant.item_id), reason="stock_master_hsn_invalid", severity="blocking",
                first_detected_at=timezone.now(), last_observed_at=timezone.now(), evidence_fingerprint="d" * 64,
            ).pk
            revision_id = old.get_model("tally", "DiagnosticRevision").objects.create(
                incident_id=incident_id, number=1, transition="OPENED", fingerprint="d" * 64, observed_at=timezone.now(),
            ).pk
            delivery_id = old.get_model("tally", "DiagnosticDelivery").objects.create(
                revision_id=revision_id, recipient_id=self.admin.pk, endpoint_id=token.pk, channel="FCM", state="PENDING",
            ).pk
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(connection).migrate(previous)
            MigrationExecutor(connection).migrate(latest)
            incident = DiagnosticIncident.objects.get(pk=incident_id)
            delivery = DiagnosticDelivery.objects.get(pk=delivery_id)
            self.assertEqual((delivery.revision_id, delivery.state, delivery.endpoint_id), (revision_id, "PENDING", token.pk))
            self.assertIsNone(delivery.notice_id)
            self.assertIsNone(delivery.endpoint_version)
            self.assertFalse(DiagnosticAcknowledgment.objects.exists())
            self.assertFalse(DiagnosticNotice.objects.exists())
            self.assertEqual(incident.state, "OPEN")
            self.assertEqual(DeviceToken.objects.get(pk=token.pk).user_id, self.admin.pk)
            self.assertEqual(self.acknowledge_incident(incident, 1).status_code, 200)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(connection).migrate(durable)
            self.assertEqual(DiagnosticAcknowledgment.objects.get().revision_id, revision_id)
        finally:
            MigrationExecutor(connection).migrate(latest)
        print("PHASE11B_MIGRATION " + json.dumps({"legacy_subscription_id": token.pk,
            "evidence_discarding_reverse_rejected": True, "fabricated_deliveries": 0}), flush=True)
        print("PHASE11C_MIGRATION " + json.dumps({"legacy_subscription_id": token.pk, "legacy_delivery_id": delivery_id,
            "legacy_incident": str(incident_id), "legacy_delivery_state": delivery.state,
            "evidence_discarding_reverse_rejected": True, "fabricated_acknowledgments": 0}), flush=True)
