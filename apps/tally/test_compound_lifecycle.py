"""Synthetic continuity verification using the Phase 12B commercial fixture."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from copy import deepcopy
from datetime import timedelta
from unittest import mock, skipUnless
from uuid import UUID, uuid4

from django.conf import settings
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import close_old_connections, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError as APIValidationError

from apps.agents.models import Agent, AgentItem
from apps.business.datasets import operating_context
from apps.business.initial_cutover import verify_archived_history
from apps.business.models import Brand, CommercialDataset
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.notification.models import DeviceToken
from apps.orders.models import DispatchInvoice, Order, OrderItem
from apps.sync.models import SyncChange
from apps.sync.tickets import issue_ticket, resolve_ticket
from apps.sync.visibility import visible_changes

from . import test_activation as fixtures, test_financial_capture as capture, test_financial_lifecycle as financial
from . import test_fleet as fleet, test_incidents as incidents
from . import test_operating_modes as modes
from .activation import authorize_activation
from .company_lifecycle import (
    SALT, authorize_disconnection, authorize_preparation, begin_preparation, finish_preparation,
    historical_job_evidence, pause_disconnection, retire_connection,
)
from .customer_workflow import ancestry
from .incident_models import DiagnosticIncident, DiagnosticNotice, DiagnosticWork
from .incident_notices import materialize_notice
from .incidents import consume_work
from .invoice_rehearsal import claim_optional_invoice, recheck_optional_invoice, report_optional_invoice
from .models import (
    TallyAgent, TallyAgentGroupAssignment, TallyCompanyConnection, TallyInvoiceSyncAction, TallyInvoiceSyncJob,
    TallyBillOutstanding, TallyLedger, TallyLedgerGroup, TallyOutstandingSnapshot, TallyVoucherType,
    TallyVoucherVersion,
)
from .operating_scope import operational_connections
from .services import canonical_hash
from .switching_readiness import switching_readiness


ISOLATED = os.environ.get("STOCKFLOW_PHASE12C_REHEARSAL") == "1" and os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY")


class CompoundLifecycleRehearsal:
    fleet_initialize = fleet.FleetTests.initialize
    queue = fleet.FleetTests.queue
    get_fleet = fleet.FleetTests.get
    claims_url = fleet.FleetTests.claims_url
    window = fleet.FleetTests.window
    begin = fleet.FleetTests.begin
    acknowledge_fleet = fleet.FleetTests.acknowledge
    archive = financial.FinancialLifecycleTests.archive
    read_archive = financial.FinancialLifecycleTests.read_archive

    def lifecycle_environment(self):
        self.assertFalse(settings.TALLY_OUTBOUND_WRITES_ENABLED)
        self.assertFalse(settings.TALLY_INVOICE_WRITES_ENABLED)
        self.assertFalse(settings.TALLY_LEDGER_WRITES_ENABLED)
        self.config["ledger_group"] = self.group.name
        self.optional_policy()
        return self.settings(TALLY_DISPATCH_FRESHNESS_POLICY=self.freshness, TALLY_SYNTHETIC_INCIDENTS_ENABLED=True,
                             TALLY_SYNTHETIC_FLEET_ENABLED=True,
                             TALLY_SYNTHETIC_INCIDENT_ALERT_REASONS=("ACCOUNTING_DISCREPANCY",))

    def lifecycle_authority(self, technical, revision, challenge, pause):
        return authorize_disconnection(
            brand_id=self.brand.pk, actor_id=self.admin.pk, connection_id=technical.pk, expected_revision=revision,
            challenge_id=challenge, reason="Disposable compound lifecycle", fleet_pause=pause,
        )

    def lifecycle_claim(self, invoice, installation):
        job = invoice.tally_sync_jobs.get()
        args = {"job_id": job.pk, "connector": self.first.agent}
        claim = claim_optional_invoice(**args, installation_id=installation)
        recheck_optional_invoice(**args, scope=claim["scope"])
        return job, claim

    def lifecycle_verified_invoice(self, invoice, installation, *, native_master):
        job, claim = self.lifecycle_claim(invoice, installation)
        report = self._optional_readback(claim)
        report["receipt"]["master_id"] = native_master
        report["readback"].update(master_id=native_master, voucher_number=f"MOCK-{native_master}")
        observed = report_optional_invoice(job_id=job.pk, connector=self.first.agent, report=report)
        self.assertEqual(observed.status, "OPTIONAL_PENDING")
        regular = self._phase7c_report(observed, installation, candidate_changes={"voucher_number": f"REGULAR-{native_master}"})
        self.assertEqual(self._phase7c_apply(observed, regular)["outcome"], "REGULAR_VERIFIED")
        observed.refresh_from_db()
        self.assertEqual(observed.tally_voucher_identifier, report["readback"]["voucher_guid"])
        return observed

    @skipUnless(ISOLATED, "requires the disposable Phase 12C rehearsal")
    def test_phase12c_unknown_second_invoice_prevents_retirement(self):
        incremental = os.environ.get("STOCKFLOW_PHASE12D3_COMMERCIAL_REHEARSAL") == "1"
        with (self.lifecycle_environment(), self.optional_settings(),
              self.settings(TALLY_SYNTHETIC_MASTER_ENABLED=True, TALLY_SYNTHETIC_ACCOUNTING_ENABLED=True)
                  if incremental else nullcontext(),
              mock.patch("apps.orders.views.notify_user_safely"),
              mock.patch("apps.tally.tasks.evaluate_diagnostic_work.apply_async")):
            sale = self.workflow_population()
            job, claim = self.lifecycle_claim(sale["invoices"][1], sale["installation"])
            report = {"scope": claim["scope"], "status": "NEEDS_REVIEW"}
            held = report_optional_invoice(job_id=job.pk, connector=self.first.agent, report=report)
            self.assertEqual((held.status, held.error_code, held.attempt_count), ("NEEDS_REVIEW", "OUTCOME_UNKNOWN", 1))
            pending_order = Order.objects.get(pk=self.workflow_call("post", "/api/orders/", {
                "customer": sale["customer"].pk, "agent": self.agent.pk,
            }, status=201)["id"])
            self.workflow_call("post", f"/api/orders/{pending_order.pk}/add-item/", {
                "qr_code": str(sale["variants"][0].qr_code), "size_group": "M,L,XL", "quantity": 1,
            }, status=201)
            self.workflow_call("post", f"/api/orders/{pending_order.pk}/place-order/", {})
            self.workflow_pack(pending_order, full=True)
            source = self.first
            challenge = self.observe(source, self.admin, source.agent, UUID(source.external_id))
            idle, unreachable = self.fleet_initialize(2)
            unredeemed = self.admin_fleet("invite")
            self.assertEqual(unredeemed.status_code, 201)
            paused = self.admin_fleet("pause", purpose="RETIREMENT")
            self.assertEqual(paused.status_code, 200, paused.data)
            pause = paused.data["pause"]
            unknown = self.acknowledge_fleet(idle, pause, {**self.clear, "invoice": "POSSIBLE_SEND"})
            self.assertEqual(unknown.status_code, 200, unknown.data)
            codes = {entry["code"] for entry in unknown.data["blockers"]}
            self.assertIn("INSTALLATION_ACK_MISSING", codes)
            self.assertIn("UNACCOUNTED_INSTALLATION", codes)
            readiness = switching_readiness(actor_id=self.admin.pk, brand_id=self.brand.pk)
            self.assertIn({"code": "UNKNOWN_VOUCHER_OUTCOME", "record": ["tally.TallyInvoiceSyncJob", job.pk]},
                          readiness["operational"])
            self.assertIn({"code": "PACKED_UNDISPATCHED_ORDER", "record": ["orders.Order", pending_order.pk]},
                          readiness["operational"])
            before = canonical_hash(held.reconciliation_details)
            with self.assertRaisesMessage(ValidationError, "UNKNOWN_VOUCHER_OUTCOME") as denied:
                self.lifecycle_authority(source, 1, challenge, pause)
            held.refresh_from_db()
            source.refresh_from_db()
            self.assertEqual(canonical_hash(held.reconciliation_details), before)
            self.assertIsNone(source.retired_at)
            self.assertIsNone(held.claim_expires_at)
            self.assertEqual(operating_context(self.brand.pk).revision, 1)
            print("PHASE12C_NEGATIVE " + json.dumps({
                "company_guid": source.external_id, "dataset": source.dataset_id, "connection": source.pk,
                "invoice": held.invoice_id, "job": held.pk, "receipt": held.tally_voucher_identifier,
                "state": held.status, "reason": held.error_code, "attempts": held.attempt_count,
                "unchanged_claim_sha256": before, "fleet_blockers": sorted(codes),
                "undispatched_order": pending_order.pk, "operational_blockers": readiness["operational"],
                "workspace": operating_context(self.brand.pk).metadata(), "retirement_rejected": denied.exception.messages,
                "unreachable_installation": unreachable["installation"], "additional_external_operations": 0, "real_pushes": 0,
            }, default=str), flush=True)

    @skipUnless(ISOLATED, "requires the disposable Phase 12C rehearsal")
    def test_phase12c_populated_company_lifecycle(self):
        incremental = os.environ.get("STOCKFLOW_PHASE12D3_COMMERCIAL_REHEARSAL") == "1"
        with (self.lifecycle_environment(), self.optional_settings(),
              self.settings(TALLY_SYNTHETIC_MASTER_ENABLED=True, TALLY_SYNTHETIC_ACCOUNTING_ENABLED=True)
                  if incremental else nullcontext(),
              mock.patch("apps.orders.views.notify_user_safely"),
              mock.patch("apps.tally.tasks.evaluate_diagnostic_work.apply_async")):
            self.run_compound_lifecycle()

    @skipUnless(ISOLATED and os.environ.get("STOCKFLOW_PHASE13A_MIXED"), "opt-in combined release workload")
    def test_phase12c_release_mixed_workload(self):
        from threading import Barrier, BrokenBarrierError, Event
        from time import perf_counter, process_time
        from pathlib import Path
        from django.db import connection, connections
        from apps.sync.events import tail_cursor
        from .incident_delivery import deliver_next
        from .incident_models import DiagnosticDelivery
        from .test_scheduler_performance import profile

        from functools import partial

        self.race = partial(self.race, timeout=150)
        readers = int(os.environ["STOCKFLOW_PHASE13A_MIXED"])
        continuous = bool(os.environ.get("STOCKFLOW_PHASE13A1_TRACE"))
        capacity_result = os.environ.get("STOCKFLOW_OVERLAP_CAPACITY_RESULT")
        observation_seconds = int(os.environ.get("STOCKFLOW_PHASE13A1_DURATION", "300"))
        observe_overload = continuous and os.environ.get("STOCKFLOW_PHASE13A1_OBSERVE_OVERLOAD") == "1"
        if capacity_result:
            self.assertTrue(continuous, "Capacity overlap requires continuous monitored readers.")
        if continuous:
            from .contention_rehearsal import monitor
        self.mixed_parties = [capture.FinancialCaptureTests.linked_customer(self, f"Release buyer {i}")[1]
                              for i in range(120)]
        sibling = Brand.objects.create(name="Unrelated release customer")
        outsider = fixtures.user(sibling, "release-sibling-admin")
        second_agent = Agent.objects.create(user=fixtures.user(self.brand, "release-agent-two", role="AGENT"))
        second_buyer = Customer.objects.create(company=self.brand, dataset=self.a, agent=second_agent,
                                               name="Release buyer for second agent")
        initial_cursor = tail_cursor(self.brand.pk)
        actors = [self.admin, self.agent.user]
        http_auth = os.environ.get("STOCKFLOW_PHASE13A1_HTTP_AUTH")
        if http_auth:
            from rest_framework_simplejwt.tokens import AccessToken

            principals = [actors[index % 2] if index < readers else outsider for index in range(readers + 1)]
            if http_auth == "shared":
                tokens = {actor.pk: str(AccessToken.for_user(actor)) for actor in (*actors, outsider)}
                reader_tokens = [tokens[actor.pk] for actor in principals]
            elif http_auth == "separate":
                reader_tokens = [str(AccessToken.for_user(actor)) for actor in principals]
            else:
                self.fail("Use the shared or separate fixture session scenario.")
        start = perf_counter()
        cpu = process_time()
        ready, cohort, stop = Barrier(readers + 2), Barrier(readers), Event()
        def reads(index):
            close_old_connections()
            samples = []
            actor = outsider if index == readers else actors[index % 2]
            brand = sibling if index == readers else self.brand
            try:
                if http_auth:
                    from rest_framework.test import APIClient

                    client = APIClient()
                    client.credentials(HTTP_AUTHORIZATION=f"Bearer {reader_tokens[index]}")
                else:
                    client = self.admin_api(actor)
                scope = headers(brand)
                retry_started = None
                ready.wait(50)
                if continuous:
                    stop.wait((index % 10) * .017)
                while not stop.is_set():
                    if continuous and os.environ.get("STOCKFLOW_PHASE13A1_BURSTS") and index < readers:
                        # Four readers remain continuous. The others rejoin in staggered bursts.
                        if index >= 4 and int((perf_counter() - start + index * .017) / 12) % 2:
                            stop.wait(.15)
                            continue
                    if index < readers and not continuous:
                        try:
                            cohort.wait(100)
                        except BrokenBarrierError:
                            if stop.is_set():
                                break
                            raise
                    if not continuous and stop.wait(1):
                        break
                    offset = perf_counter() - start
                    url = "/api/orders/" if index == readers else (
                        "/api/tally/outstanding/agent/" if index % 2 else "/api/tally/outstanding/summary/")
                    response, stats = profile(lambda: client.get(url, {"report": "financial"}, **scope))
                    samples.append({"start_s": round(offset, 3), "status": response.status_code, **stats})
                    if observe_overload and index < readers and response.status_code == 503:
                        self.assertEqual(response.json()["code"], "financial_report_busy")
                        self.assertEqual(response["Retry-After"], "2")
                        if retry_started is None:
                            retry_started = offset
                        stop.wait(int(response["Retry-After"]))
                        continue
                    self.assertEqual(response.status_code, 200, response.content[:250])
                    if retry_started is not None:
                        samples[-1]["eventual_ms"] = round((perf_counter() - start - retry_started) * 1000, 3)
                        retry_started = None
                    if index != readers:
                        totals = {row["currency"]: row for row in response.json()["currencies"]}
                        # Only separately published balances may appear, including during the injected failure.
                        if "receivable" in totals.get("INR", {}):
                            self.assertEqual(totals["INR"]["receivable"], "680.00")
                    if perf_counter() - start > max(900, observation_seconds):
                        raise TimeoutError("Combined synthetic workload exceeded its observation window.")
                return samples
            finally:
                connections.close_all()

        with (self.lifecycle_environment(), self.optional_settings(),
              self.settings(TALLY_SYNTHETIC_MASTER_ENABLED=True, TALLY_SYNTHETIC_ACCOUNTING_ENABLED=True),
              mock.patch("apps.orders.views.notify_user_safely"),
              mock.patch("apps.sync.events.get_channel_layer", return_value=None) if continuous else nullcontext(),
              mock.patch("apps.tally.tasks.evaluate_diagnostic_work.apply_async"),
              mock.patch("apps.notification.tasks._get_fcm_app", return_value=object()),
              mock.patch("apps.notification.tasks.submit_fcm") as transport,
              monitor(stop) if continuous else nullcontext(),
              ThreadPoolExecutor(max_workers=readers + 1) as pool):
            workers = [pool.submit(reads, i) for i in range(readers + 1)]
            ready.wait(50)
            try:
                sale = self.workflow_population()
                other_orders = fleet.FleetTests.independent(self,
                    lambda: self.workflow_call("post", "/api/orders/", {"customer": sale["customer"].pk},
                                               actor=self.agent.user, status=201),
                    lambda: self.workflow_call("post", "/api/orders/", {"customer": second_buyer.pk},
                                               actor=second_agent.user, status=201))
                self.assertEqual(len({row["id"] for row in other_orders}), 2)
                owner = self.incremental_owners[0]
                window = self.window(owner)
                self.lifecycle_provider = owner, window
                try:
                    finance = self.workflow_finance(sale["regular_job"], sale["customer"], sale["imported"])
                finally:
                    del self.lifecycle_provider
                    self.assertEqual(fleet.FleetTests.close(self, owner, window).status_code, 200)
                DeviceToken.objects.create(user=self.admin, token="synthetic-release-capacity")
                self.workflow_reconciliation(sale["regular_job"], None, sale["installation"], reopen=True)
                # Materialized recipient intents may include superseded revisions.
                claims = 0
                while deliver_next():
                    claims += 1
                self.assertGreater(claims, 0)
                self.assertEqual(transport.call_count, 1)
                self.assertFalse(DiagnosticDelivery.objects.filter(state="PROCESSING").exists())
                with connection.cursor() as cursor:
                    cursor.execute("SELECT count(*) FROM pg_stat_activity WHERE datname=current_database()")
                    sessions, = cursor.fetchone()
                # These checks follow the measured commercial and publication stages.
                ending_stock = self.workflow_stock(sale["variants"])
                self.assertEqual(ending_stock, sale["reserved"])
                for invoice in sale["invoices"]:
                    self.assertEqual(invoice.tally_sync_jobs.count(), 1)
                    self.assertTrue(invoice.dispatch_order.items.filter(stock_reserved=True).exists())
                client = self.admin_api()
                changes = []
                cursor = initial_cursor
                while True:
                    recovered = client.get("/api/sync/changes/", {"cursor": cursor, "limit": 100},
                                           **headers(self.brand))
                    self.assertEqual(recovered.status_code, 200, recovered.data)
                    self.assertFalse(recovered.data["resync_required"])
                    changes.extend(recovered.data["changes"])
                    if not recovered.data["has_more"]:
                        break
                    self.assertGreater(recovered.data["next_cursor"], cursor)
                    cursor = recovered.data["next_cursor"]
                observed_orders = {row["entity_id"] for row in changes if row["entity"] == "order"}
                self.assertTrue({str(sale["order"].pk), *(str(row["id"]) for row in other_orders)} <= observed_orders)
                self.assertTrue(any(row["entity"] == "financial" for row in changes))
                reconciled = {"stock": ending_stock, "durable_changes": len(changes),
                              "cursor": recovered.data["next_cursor"]}
                extra = int(os.environ.get("STOCKFLOW_PHASE13A1_EXTRA_ORDER_ROUNDS", "0"))
                if extra:
                    self.assertTrue(continuous)
                    diagnostic = settings.CONTENTION_TRACE
                    diagnostic["extra_commercial_start_s"] = perf_counter() - diagnostic["origin"]
                    reconciled["additional_orders"] = self.sustained_order_sample(sale["customer"], extra)
                    diagnostic["extra_commercial_end_s"] = perf_counter() - diagnostic["origin"]
                if capacity_result:
                    result = Path(capacity_result)
                    while not result.exists() and not stop.wait(1):
                        pass
                    self.assertFalse(stop.is_set(), "Continuous demand stopped before the capacity workload finished.")
                    self.assertEqual(result.read_text(encoding="ascii").strip(), "PASS",
                                     "The overlapping capacity workload did not pass.")
            finally:
                stop.set()
                cohort.abort()
            samples = [worker.result(timeout=90) for worker in workers]
            if continuous:
                recovered = self.admin_api(self.admin).get("/api/tally/outstanding/summary/",
                    {"report": "financial"}, **headers(self.brand))
                self.assertEqual(recovered.status_code, 200, recovered.data)
                inr = next(row for row in recovered.data["currencies"] if row["currency"] == "INR")
                self.assertEqual(inr["receivable"], "680.00")
        self.assertTrue(all(any(row["status"] == 200 for row in worker) for worker in samples))
        print("PHASE13A_MIXED " + json.dumps({"financial_readers": readers, "additional_party_ledgers": 120,
            "requests": samples[:-1], "unrelated_requests": samples[-1], "commercial": sale["metrics"],
            "financial": finance["retained_after_failure"], "agent_orders": [row["id"] for row in other_orders],
            "reconciled_stock_and_event_recovery": reconciled,
            "claim_count": claims, "mock_transports": transport.call_count, "database_sessions_sample": sessions,
            "wall_seconds": perf_counter() - start, "process_cpu_seconds": process_time() - cpu,
            "approval_sha256": canonical_hash(sale["invoices"][0].approved_tally_snapshot)}, default=str), flush=True)

    def sustained_order_sample(self, customer, rounds):
        from django.db import connections

        item = Item.objects.create(brand=self.brand, name="Synthetic sustained order sample", price=100, type="gents")
        variant = ItemVariant.objects.create(item=item)
        stock = ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=rounds)
        AgentItem.objects.create(agent=self.agent, variant=variant)

        def order(index):
            close_old_connections()
            try:
                actor = self.agent.user if index % 2 else self.admin
                created = self.workflow_call("post", "/api/orders/",
                    {"customer": customer.pk, "agent": self.agent.pk}, actor=actor, status=201)
                url = f"/api/orders/{created['id']}/"
                self.workflow_call("post", url + "add-item/", {
                    "qr_code": str(variant.qr_code), "size_group": "M,L,XL", "quantity": 1,
                }, actor=actor, status=201)
                self.workflow_call("patch", url, {"notes": "Sustained sample"}, actor=actor)
                self.workflow_call("post", url + "place-order/", {}, actor=actor)
                self.workflow_pack(Order.objects.get(pk=created["id"]), full=True)
                return created["id"]
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=4) as workers:
            orders = set(workers.map(order, range(rounds)))
        stock.refresh_from_db()
        self.assertEqual(len(orders), rounds)
        self.assertEqual(Order.objects.filter(pk__in=orders, status="PACKED").count(), rounds)
        self.assertEqual(OrderItem.objects.filter(
            order_id__in=orders, variant=variant, stock_reserved=True, quantity=1, packed_quantity=3,
        ).count(), rounds)
        self.assertEqual(stock.stock, 0)
        self.assertFalse(DispatchInvoice.objects.filter(original_order_id__in=orders).exists())
        return {"orders": len(orders), "packed_sets": rounds, "remaining_stock_sets": stock.stock}

    def run_compound_lifecycle(self):
        sale = self.workflow_population()
        final_job = self.lifecycle_verified_invoice(sale["invoices"][1], sale["installation"], native_master=64)
        self.assertEqual(final_job.status, "SYNCED")
        if hasattr(self, "incremental_owners"):
            owner = self.incremental_owners[0]
            window = self.window(owner)
            self.lifecycle_provider = owner, window
        try:
            finance = self.workflow_finance(sale["regular_job"], sale["customer"], sale["imported"])
        finally:
            if hasattr(self, "lifecycle_provider"):
                del self.lifecycle_provider
                self.assertEqual(fleet.FleetTests.close(self, owner, window).status_code, 200)
        del self.master  # Release the voucher fixture's counter so the stock fixture remains callable.
        self.lifecycle_transition(sale, finance)

    def lifecycle_incremental_before_dispatch(self, customer, stock):
        from .connection_lifecycle import guid
        from .models import TallyMasterCheckpoint, TallyStockMaster, TallyUnitOfMeasure
        from .test_master_sync import MasterSyncTests

        self.incremental_owners = self.fleet_initialize(3)
        owner = self.incremental_owners[0]
        epoch = str(uuid4())
        ledgers = TallyLedger.objects.filter(connection=self.first, parent_group__isnull=False).select_related("parent_group")
        rows = self.lifecycle_verified_master_rows(self.first, [
            row for row in ledgers if guid(row.external_id) and guid(row.parent_group.external_id)
        ])
        rows["units"] = [MasterSyncTests.upsert(row.external_id, row.name, guid=row.external_id)
                         for row in TallyUnitOfMeasure.objects.filter(connection=self.first) if guid(row.external_id)]
        rows["stock_masters"] = [MasterSyncTests.upsert(row.external_id, row.name, guid=row.external_id,
            unit=row.unit, hsn=row.hsn, hsn_source=row.hsn_source,
            closing_balance=str(row.closing_balance) if row.closing_balance is not None else None)
            for row in TallyStockMaster.objects.filter(connection=self.first) if guid(row.external_id)]
        rows["voucher_types"] = [MasterSyncTests.upsert(row.external_id, row.name, guid=row.external_id,
            numbering_method=row.numbering_method, is_inventory_voucher=row.is_inventory_voucher)
            for row in TallyVoucherType.objects.filter(connection=self.first) if guid(row.external_id)]
        with self.settings(TALLY_SYNTHETIC_MASTER_ENABLED=True, TALLY_SYNTHETIC_ACCOUNTING_ENABLED=True):
            self.lifecycle_publish_verified_masters(self.first, owner, epoch, {}, rows, "FULL", 1)
            self.accounting_date = timezone.localdate()
            self.incremental_empty_financial = self.lifecycle_verified_financial(self.first, owner, None, [], [], "FULL", 1)
            customer.refresh_from_db()
            self.assertEqual((customer.agent_id, customer.contact), (self.agent.pk, "5550101"))
            wanted = {"ledgers": customer.tally_ledger.external_id, "stock_masters": stock.external_id}
            changes = {}
            for component, external_id in wanted.items():
                entry = next(row for row in rows[component] if row["identity"] == external_id)
                edits = {"bill_credit_period": "45 Days"} if component == "ledgers" else {"closing_balance": "-81.00"}
                changes[component] = [{**entry, "marker": 2, "data": {**entry["data"], **edits}}]
            previous = {row.component: {"publication": str(row.publication.sync_id), "cursor": row.cursor}
                        for row in TallyMasterCheckpoint.objects.filter(connection=self.first).select_related("publication")}
            self.lifecycle_publish_verified_masters(self.first, owner, epoch, previous, changes, "NATIVE", 2)
        for component, changes_for_component in changes.items():
            changed, = changes_for_component
            rows[component] = [{**changed, "marker": 0} if entry["identity"] == changed["identity"] else entry
                               for entry in rows[component]]
        self.incremental_master_rows = rows
        self.incremental_master_epoch = epoch
        customer.tally_ledger.refresh_from_db()
        stock.refresh_from_db()
        self.assertEqual(customer.tally_ledger.bill_credit_period, "45 Days")
        self.assertEqual(stock.closing_balance, -81)
        result = {"customer": customer.pk, "ledger": customer.tally_ledger_id, "stock_master": stock.pk,
                  "master_sizes": {key: len(items) for key, items in rows.items()}, "master_delta_cursor": 2,
                  "initial_financial_cursor": self.incremental_empty_financial.cursor}
        print("PHASE12D3_PREDISPATCH " + json.dumps(result), flush=True)
        return result

    def lifecycle_begin_master(self, owner, window, *, synthetic_master=False, synthetic_accounting=False):
        request = self.queue()
        self.assertEqual(request.status_code, 201, request.data)
        claimed = self.get_fleet(self.claims_url, owner, window=window)
        self.assertEqual(claimed.status_code, 200, claimed.data)
        lease = claimed.data["request"]
        self.assertEqual(lease["id"], request.data["id"])
        if synthetic_master or synthetic_accounting:
            admitted = self.post(fleet.FleetTests.fleet_url,
                {"action": "start_master", "request": lease["id"], "synthetic_master": synthetic_master,
                 "synthetic_accounting": synthetic_accounting}, owner, window=window, lease=lease)
        else:
            admitted = self.begin(owner, window, lease)
        self.assertEqual(admitted.status_code, 200, admitted.data)
        return lease

    def lifecycle_master_api(self, owner, window, lease, ledgers, *, groups=None, stocks=None, types=None, after=None):
        started = self.post("/api/tally/sync/start/", {
            "tally_company_identifier": self.first.external_id,
            "source_snapshot_at": timezone.now().isoformat(),
            "expected_batches": 1, "total_ledger_count": len(ledgers), "sync_request_id": lease["id"],
        }, owner, window=window, lease=lease)
        self.assertEqual(started.status_code, 201, started.data)
        path = f"/api/tally/sync/{started.data['sync_id']}/"
        if groups:
            saved = self.post(path + "groups/", {"groups": groups}, owner, lease=lease)
            self.assertEqual(saved.status_code, 200, saved.data)
        if stocks:
            saved = self.post(path + "stock-masters/", {"stock_masters": stocks}, owner, lease=lease)
            self.assertEqual(saved.status_code, 200, saved.data)
        if types:
            saved = self.post(path + "master-extraction/", {
                "units": [{"external_id": str(uuid4()), "name": "pcs", "decimal_places": 0}],
                "voucher_types": types,
            }, owner, lease=lease)
            self.assertEqual(saved.status_code, 200, saved.data)
        staged = self.post(path + "ledgers/", {"batch_index": 0, "ledgers": ledgers}, owner, lease=lease)
        self.assertEqual(staged.status_code, 200, staged.data)
        if after is not None:
            after(path)
        finished = self.post(path + "finalize/", {}, owner, lease=lease)
        self.assertEqual(finished.status_code, 200, finished.data)
        return path

    def lifecycle_retire(self, *, owners=None, observed_ledgers=None, unrelated=None):
        source = self.first
        revision = operating_context(self.brand.pk).revision
        proof = self.observe(source, self.admin, source.agent, UUID(source.external_id))
        people = owners or self.fleet_initialize(3)
        evidence = {"enrollments": [owner["installation"] for owner in people]}
        exercise_drain = observed_ledgers is not None
        if exercise_drain:
            idle, active, unreachable = people
            working = self.window(active)
            lease = self.lifecycle_begin_master(active, working)
        paused = self.admin_fleet("pause", purpose="RETIREMENT")
        self.assertEqual(paused.status_code, 200, paused.data)
        pause = paused.data["pause"]
        evidence["first_pause"] = pause
        if exercise_drain:
            accepted = self.acknowledge_fleet(idle, pause)
            self.assertEqual(accepted.status_code, 200, accepted.data)
            blocked = self.acknowledge_fleet(active, pause)
            self.assertEqual(blocked.status_code, 409, blocked.data)
            before_positive = self.admin_fleet("status").data["blockers"]
            with self.assertRaises(ValidationError):
                self.lifecycle_authority(source, revision, proof, pause)
            opened = self.operate(unreachable, "open")
            self.assertEqual(opened.status_code, 409, opened.data)

            def wrong_owner(path):
                refused = self.post(path + "finalize/", {}, idle, lease=lease)
                self.assertEqual(refused.status_code, 403, refused.data)

            drained_path = self.lifecycle_master_api(
                active, working, lease, self.lifecycle_customer_rows(observed_ledgers), after=wrong_owner,
            )
            recovered = self.operate(active, "recover_published", pause=pause, completion=self.clear)
            self.assertEqual(recovered.status_code, 200, recovered.data)
            self.assertEqual(self.acknowledge_fleet(active, pause).status_code, 200)
            self.assertEqual(self.acknowledge_fleet(unreachable, str(uuid4())).status_code, 409)
            conflict = self.acknowledge_fleet(idle, pause, {**self.clear, "invoice": "POSSIBLE_SEND"})
            self.assertEqual(conflict.status_code, 409, conflict.data)
            self.assertEqual(self.acknowledge_fleet(unreachable, pause).data["state"], "DRAINED")
            old_grant = self.lifecycle_authority(source, revision, proof, pause)
            resumed = self.admin_fleet("resume", pause=pause)
            self.assertEqual(resumed.status_code, 200, resumed.data)
            paused = self.admin_fleet("pause", purpose="RETIREMENT")
            self.assertEqual(paused.status_code, 200, paused.data)
            pause = paused.data["pause"]
            self.assertNotEqual(pause, evidence["first_pause"])
            with self.assertRaises(ValidationError):
                pause_disconnection(authorization=old_grant, actor_id=self.admin.pk)
            evidence.update(pre_drain_blockers=before_positive, lost_publication_ack_http=recovered.status_code,
                            drained_master_path=drained_path, superseded_grant=True, stale_and_conflicting_ack=[409, 409])
        for owner in people:
            ack = self.acknowledge_fleet(owner, pause)
            self.assertEqual(ack.status_code, 200, ack.data)
        self.assertEqual(ack.data["state"], "DRAINED")
        readiness = switching_readiness(brand_id=self.brand.pk, actor_id=self.admin.pk)
        self.assertEqual(readiness["operational"] + readiness["identity"] + readiness["historical"], [])
        grant = self.lifecycle_authority(source, revision, proof, pause)
        payload = signing.loads(grant, salt=SALT)
        self.assertEqual((payload["brand_id"], payload["actor_id"], payload["source_dataset_id"], payload["source_connection_id"],
                          payload["previous_revision"], payload["fleet_pause"], payload["purpose"]),
                         (self.brand.pk, self.admin.pk, source.dataset_id, source.pk, revision, pause, "DISCONNECT"))
        outsider = fixtures.user(self.brand, f"phase12c-different-actor-{revision}")
        with self.assertRaises(PermissionDenied):
            pause_disconnection(authorization=grant, actor_id=outsider.pk)
        with self.assertRaises(PermissionDenied):
            pause_disconnection(authorization=grant, actor_id=self.admin.pk, purpose="STANDALONE_RETIREMENT")
        with (mock.patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 3600),
              self.assertRaises(PermissionDenied)):
            pause_disconnection(authorization=grant, actor_id=self.admin.pk)
        pause_disconnection(authorization=grant, actor_id=self.admin.pk)
        if exercise_drain:
            with mock.patch("apps.tally.company_lifecycle._record", side_effect=RuntimeError("controlled retirement rollback")):
                with self.assertRaisesMessage(RuntimeError, "controlled retirement rollback"):
                    retire_connection(authorization=grant, actor_id=self.admin.pk)
            self.assertIsNone(TallyCompanyConnection.objects.get(pk=source.pk).retired_at)
            self.assertEqual(operating_context(self.brand.pk).revision, revision)
            self.assertTrue(TallyAgent.objects.get(connection=source).is_active)
            self.assertIsNotNone(unrelated)

            def retire():
                result = retire_connection(authorization=grant, actor_id=self.admin.pk)

                def unrelated_request():
                    close_old_connections()
                    try:
                        return self.admin_api(unrelated).post(
                            "/api/customers/", {"name": "Independent during retirement"}, format="json", **headers(unrelated.brand),
                        ).status_code
                    finally:
                        close_old_connections()

                with ThreadPoolExecutor(max_workers=1) as workers:
                    independent = workers.submit(unrelated_request).result(timeout=20)
                self.assertEqual(independent, 201)
                return result

            old_headers = headers(self.brand)
            retired, stale_reader = self.race(
                retire, lambda: self.get("outstanding/summary/", scope=old_headers),
            )
            self.assertEqual(stale_reader.status_code, 409, stale_reader.data)
            evidence.update(retirement_audit_rollback=True, unrelated_tenant_http=201, stale_financial_reader_http=409)
        else:
            retired = retire_connection(authorization=grant, actor_id=self.admin.pk)
        self.assertEqual(retired, retire_connection(authorization=grant, actor_id=self.admin.pk))
        self.assertEqual((retired["workspace_revision"], retired["outcome"]), (revision + 1, "ARCHIVED_CLOSED"))
        self.assertFalse(operating_context(self.brand.pk).available)
        source.refresh_from_db()
        self.assertFalse(source.is_enabled)
        self.assertIsNotNone(source.retired_at)
        if exercise_drain:
            stale_window = fleet.FleetTests.close(self, active, working)
            stale_ack = self.acknowledge_fleet(idle, pause)
            self.assertEqual((stale_window.status_code, stale_ack.status_code), (401, 401))
            evidence.update(stale_window_completion_http=stale_window.status_code, stale_ack_http=stale_ack.status_code)
        evidence.update(grant=payload, verified_company=source.external_id, retired_revision=retired["workspace_revision"],
                        replay_identical=True, other_actor_rejected=True, wrong_purpose_and_expiry_rejected=True)
        return retired, evidence

    def connector_post(self, path, payload=None, *, token=None):
        if hasattr(self, "lifecycle_provider") and token is None:
            owner, window = self.lifecycle_provider
            return self.post(path, payload or {}, owner, window=window)
        return super().connector_post(path, payload, token=token)

    def lifecycle_preserved(self, sale, source):
        orders = [sale["order"].pk, *(invoice.dispatch_order_id for invoice in sale["invoices"])]
        invoices = DispatchInvoice.objects.filter(pk__in=[invoice.pk for invoice in sale["invoices"]]).order_by("pk")
        result = {
            "customers": list(Customer.objects.filter(dataset_id=source.dataset_id).order_by("pk").values(
                "pk", "dataset_id", "name", "source", "contact")),
            "orders": list(Order.objects.filter(pk__in=orders).order_by("pk").values(
                "pk", "dataset_id", "customer_id", "split_from_id", "agent_id", "status")),
            "invoices": [{"id": invoice.pk, "shipment": invoice.dispatch_order_id, "customer": invoice.customer_id,
                          "approval": canonical_hash(invoice.approved_tally_snapshot),
                          "items": canonical_hash(invoice.item_snapshot)} for invoice in invoices],
        }
        source_jobs = TallyInvoiceSyncJob.objects.filter(connection=source)
        sections = {
            "invoice_jobs": source_jobs.values("pk", "invoice_id", "ledger_id", "status", "invoice_snapshot",
                                               "reconciliation_details"),
            "ledger_job": sale["customer"].tally_ledger_jobs.filter(connection=source).values(
                "pk", "ledger_id", "status", "attempt_count", "ledger_snapshot", "reconciliation_details"),
            "reconciliation": TallyInvoiceSyncAction.objects.filter(job__connection=source).values("pk", "action", "details"),
            "financial_captures": TallyOutstandingSnapshot.objects.filter(
                connection=source, reconciliation__has_key="financial_capture").values("pk", "status", "reconciliation"),
            "archive_bills": TallyBillOutstanding.objects.filter(snapshot__connection=source).values(),
            "archive_versions": TallyVoucherVersion.objects.filter(run__connection=source).values(),
        }
        for label, rows in sections.items():
            content = list(rows.order_by("pk"))
            result[label] = {"ids": [data["pk"] if "pk" in data else data["id"] for data in content],
                             "sha256": canonical_hash(content)}
        return result

    def lifecycle_permanent(self):
        return {
            "items": list(Item.objects.filter(brand=self.brand).order_by("pk").values("pk", "name", "category", "price")),
            "variants": list(ItemVariant.objects.filter(item__brand=self.brand).order_by("pk").values(
                "pk", "item_id", "qr_code", "image")),
            "agents": list(type(self.agent).objects.filter(user__brand=self.brand).order_by("pk").values(
                "pk", "user_id", "is_active")),
        }

    def lifecycle_stock(self):
        return dict(ItemVariantSize.objects.filter(item_variant__item__brand=self.brand)
                    .order_by("pk").values_list("pk", "stock"))

    def lifecycle_finance_set(self, technical, customer, owner, amount, *, require_fresh_master=False):
        self.first, self.ledger = technical, customer.tally_ledger
        self.company = self.first.external_id
        self.as_of = timezone.now() - timedelta(minutes=5)
        provider = self.window(owner)
        self.lifecycle_provider = owner, provider
        try:
            if require_fresh_master:
                pending = self.start_payload(self.make_capture())
                rejected = capture.FinancialCaptureTests.batch(self, pending, [self.row(amount)])
                self.assertEqual((rejected.status_code, rejected.data.get("code")), (400, "ledger_attribution_unverified"))
                published = {"http": rejected.status_code, "reason": rejected.data["code"]}
            else:
                published = self.capture_balances([self.row(amount)])
        finally:
            del self.lifecycle_provider
        reply = fleet.FleetTests.close(self, owner, provider)
        self.assertEqual(reply.status_code, 200, reply.data)
        return published

    def lifecycle_verify_current_company(self, technical):
        self.observe(technical, self.admin, technical.agent, UUID(technical.external_id))
        result = self.workflow_call("patch", f"/api/tally/connections/{technical.pk}/test-authorization/", {
            "is_test_company": False, "observed_company_name": technical.name,
            "observed_company_guid": technical.external_id, "confirmation": True,
        })
        self.assertTrue(result["verified_identity_matches"])
        self.assertFalse(result["test_import_enabled"])
        technical.refresh_from_db()

    def lifecycle_customer_rows(self, observed_ledgers):
        return [
            {"external_id": old.external_id, "name": old.name, "group_external_id": old.parent_group.external_id,
             "signed_closing_balance": "0", "is_customer": True,
             **{field: getattr(old, field) for field in ("state", "gstin", "address", "gst_registration_type",
                                                        "country", "pincode", "pan")}}
            for old in observed_ledgers
        ]

    def lifecycle_restored_master(self, technical, owner, observed_ledgers):
        groups = list(TallyLedgerGroup.objects.filter(connection=technical).values(
            "external_id", "name", "path", "parent_external_id", "depth",
        ))
        window = self.window(owner)
        lease = self.lifecycle_begin_master(owner, window)
        run_path = self.lifecycle_master_api(owner, window, lease, self.lifecycle_customer_rows(observed_ledgers), groups=groups)
        closed = fleet.FleetTests.close(self, owner, window)
        self.assertEqual(closed.status_code, 200, closed.data)
        return run_path

    def lifecycle_dispatch_publication(self, strategy):
        from .models import TallyMasterCheckpoint

        previous = {row.component: {"publication": str(row.publication.sync_id), "cursor": row.cursor}
                    for row in TallyMasterCheckpoint.objects.filter(connection=self.first).select_related("publication")}
        rows = self.incremental_master_rows if strategy == "FULL" else {"ledgers": []}
        response = []
        def dispatch():
            response.append(self.dispatch_api())
            return response[0]

        with self.settings(TALLY_SYNTHETIC_MASTER_ENABLED=True):
            self.lifecycle_publish_verified_masters(self.first, self.incremental_owners[0],
                self.incremental_master_epoch, previous, rows, strategy, 3, contender=dispatch)
        return response[0], self.dispatch_overlap["contender"]

    def lifecycle_publish_verified_masters(self, technical, owner, epoch, previous, rows, strategy, marker, *, archived=None, contender=None):
        from types import SimpleNamespace
        from .test_master_sync import MasterSyncTests

        window = self.window(owner)
        lease = self.lifecycle_begin_master(owner, window, synthetic_master=True)
        fixture = SimpleNamespace(first=technical, headers={"lease": lease})

        def send(path, data):
            return self.post(path, data, owner, window=window, lease=lease)

        body, url, pages = MasterSyncTests.envelope(fixture, previous, rows, strategy, marker, epoch=epoch)
        if archived:
            read = send("/api/tally/sync/master-checkpoints/", {"sync_request_id": lease["id"]})
            self.assertEqual((read.status_code, read.data), (200, {}))
            old = send(f"/api/tally/sync/{archived.publication.sync_id}/finalize/", {})
            self.assertEqual(old.status_code, 404)
            wrong = {**body, "master_capture": {**body["master_capture"], "company_guid": str(uuid4())}}
            self.assertEqual(send("/api/tally/sync/start/", wrong).status_code, 400)
            obsolete, _, _ = MasterSyncTests.envelope(fixture, {"ledgers": {
                "publication": str(archived.publication.sync_id), "cursor": archived.cursor,
            }}, {"ledgers": []}, "NATIVE", archived.cursor + 1, epoch=archived.source["epoch"])
            self.assertEqual(send("/api/tally/sync/start/", obsolete).status_code, 409)
        result = send("/api/tally/sync/start/", body)
        self.assertEqual(result.status_code, 201, result.data)
        for page in pages:
            result = send(url + "/master-pages/", page)
            self.assertEqual(result.status_code, 200, result.data)
        if contender:
            from .contention_rehearsal import commit_while_held
            from .test_scheduler_performance import profile

            def measured_dispatch():
                response, metrics = profile(contender)
                self.dispatch_overlap = {"status": response.status_code, "contender": metrics}
                return response

            publication, dispatch = commit_while_held(
                f"{strategy} master publication and valid dispatch", lambda: send(url + "/finalize/", {}), measured_dispatch,
            )
            self.assertEqual((publication.status_code, dispatch.status_code), (200, 200))
            print("PHASE13A_DISPATCH " + json.dumps({"strategy": strategy, **self.dispatch_overlap}), flush=True)
        else:
            result = send(url + "/finalize/", {})
            self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(fleet.FleetTests.close(self, owner, window).status_code, 200)
        return url

    def lifecycle_verified_master_rows(self, technical, observed_ledgers):
        from .connection_lifecycle import guid
        from .master_sync import COMPONENTS
        from .test_master_sync import MasterSyncTests

        rows = {key: [] for key in COMPONENTS}
        groups = TallyLedgerGroup.objects.filter(connection=technical).select_related("parent")
        for group in groups:
            if not guid(group.external_id):
                continue  # Generic-import fallback group, outside the independent fixture's stable identity census.
            parent = group.parent.external_id if group.parent else group.parent_external_id
            if parent and not guid(parent):
                continue
            rows["ledger_groups"].append(MasterSyncTests.upsert(group.external_id, group.name,
                parent_external_id=parent, path=group.path, depth=group.depth))
        for data in self.lifecycle_customer_rows(observed_ledgers):
            rows["ledgers"].append({"identity": data["external_id"], "marker": 0, "operation": "UPSERT", "data": data})
        return rows

    def lifecycle_incremental_restored_master(self, technical, owner, observed_ledgers, archived, customer):
        from time import perf_counter
        from django.db import connection as db
        from django.test.utils import CaptureQueriesContext
        from .financial_capture import restored_financial_ledgers
        from .models import TallyMasterCheckpoint

        epoch = str(uuid4())
        rows = self.lifecycle_verified_master_rows(technical, observed_ledgers)
        baseline_path = self.lifecycle_publish_verified_masters(technical, owner, epoch, {}, rows, "FULL", 7, archived=archived)
        proof = TallyMasterCheckpoint.objects.get(connection=technical, component="ledgers")
        entry = next(row for row in rows["ledgers"] if row["identity"] == customer.tally_ledger.external_id)
        changed = {**entry, "marker": 8, "data": {**entry["data"], "bill_credit_period": "45 Days"}}
        self.lifecycle_publish_verified_masters(technical, owner, epoch, {
            "ledgers": {"publication": str(proof.publication.sync_id), "cursor": proof.cursor},
        }, {"ledgers": [changed]}, "NATIVE", 8)
        customer.tally_ledger.refresh_from_db()
        self.assertEqual(customer.tally_ledger.bill_credit_period, "45 Days")
        context = operating_context(self.brand.pk)
        group = customer.tally_ledger.parent_group
        measurements = []
        previous_size = 0
        for size in (0, 50, 200):
            TallyLedger.objects.bulk_create([TallyLedger(company_id=self.brand.pk, connection=technical,
                external_id=str(uuid4()), name=f"Unpermitted restored master {index}", parent_group=group,
                is_customer=True) for index in range(previous_size, size)])
            started = perf_counter()
            with CaptureQueriesContext(db) as queries:
                permitted = list(restored_financial_ledgers(context, agent_id=technical.agent.pk).values_list("pk", flat=True))
            self.assertEqual(permitted, [customer.tally_ledger_id])
            measurements.append({"additional_unpermitted_ledgers": size, "sql": len(queries),
                                 "elapsed_ms": round((perf_counter() - started) * 1000, 3)})
            previous_size = size
        evidence = {"old_generation_rejected": True, "archived_checkpoint_cursor": archived.cursor,
                    "baseline": True, "ledger_delta": True, "wrong_guid_rejected": True,
                    "scoped_restoration_queries": measurements}
        print("PHASE12D1_RESTORATION " + json.dumps(evidence), flush=True)
        return baseline_path

    def lifecycle_verified_financial(self, technical, owner, previous, entries, bills, strategy, upper, *,
                                     archived=None, coverage=None, fail_once=False, incomplete=False):
        from types import SimpleNamespace
        from .models import TallyFinancialCheckpoint
        from .test_accounting_incremental import IncrementalAccountingTests

        window = self.window(owner)
        lease = self.lifecycle_begin_master(owner, window, synthetic_accounting=True)
        day = self.accounting_date.isoformat()
        epoch = str(uuid4()) if previous is None else previous.source["epoch"]
        fixture = SimpleNamespace(company=technical.external_id, epoch=epoch, accounting_date=self.accounting_date,
                                  headers={"lease": lease})
        prior = {"publication": str(previous.publication.sync_id), "cursor": previous.cursor} if previous else None
        body, url, pages = IncrementalAccountingTests.envelope(fixture, prior, entries, bills, strategy, upper,
                                                                coverage=entries if coverage is None else coverage)
        body["financial_capture"].update(period_start=day, period_end=day)

        def send(endpoint, payload):
            return self.post(endpoint, payload, owner, window=window, lease=lease)

        if archived:
            self.assertIsNone(send("/api/tally/sync/financial-checkpoint/", {"sync_request_id": lease["id"]}).data["checkpoint"])
            self.assertEqual(send(f"/api/tally/sync/{archived.publication.sync_id}/finalize/", {}).status_code, 404)
            wrong = deepcopy(body)
            wrong["financial_capture"]["incremental"].update(previous=str(archived.publication.sync_id),
                lower=archived.cursor, upper=archived.cursor + 1, epoch=archived.source["epoch"], strategy="NATIVE")
            self.assertEqual(send("/api/tally/sync/start/", wrong).status_code, 409)
        start = send("/api/tally/sync/start/", body)
        self.assertEqual(start.status_code, 201, start.data)
        if incomplete:
            result = send(url + "/finalize/", {})
            self.assertEqual(result.status_code, 400, result.data)
            self.assertEqual(send(url + "/fail/", {}).status_code, 200)
            self.assertEqual(TallyFinancialCheckpoint.objects.get(connection=technical).publication_id,
                             previous.publication_id)
            self.assertEqual(fleet.FleetTests.close(self, owner, window).status_code, 200)
            return (body["sync_id"],)
        for page in pages:
            result = send(url + "/vouchers/", page)
            self.assertEqual(result.status_code, 200, result.data)
        if fail_once:
            with mock.patch("apps.tally.accounting_incremental.advance", side_effect=RuntimeError("commit interrupted")):
                self.assertEqual(send(url + "/finalize/", {}).status_code, 500)
            self.assertEqual(TallyFinancialCheckpoint.objects.get(connection=technical).publication_id,
                             previous.publication_id)
            for page in pages:
                duplicate = send(url + "/vouchers/", page)
                self.assertEqual(duplicate.status_code, 200, duplicate.data)
                self.assertTrue(duplicate.data["duplicate"])
        result = send(url + "/finalize/", {})
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(fleet.FleetTests.close(self, owner, window).status_code, 200)
        return TallyFinancialCheckpoint.objects.select_related("publication").get(connection=technical)

    def lifecycle_publish_commercial_history(self, vouchers, bills):
        from .models import TallyMasterCheckpoint
        from .test_master_sync import MasterSyncTests

        owner = self.incremental_owners[1]
        rows = self.incremental_master_rows
        extra = self.lifecycle_verified_master_rows(self.first, [self.counter])
        group_ids = {row["identity"] for row in rows["ledger_groups"]}
        rows["ledger_groups"].extend(row for row in extra["ledger_groups"] if row["identity"] not in group_ids)
        rows["ledgers"].extend(extra["ledgers"])
        types = {row["data"]["name"]: row["identity"] for row in rows["voucher_types"]}
        for label in {row["voucher_type"] for row in vouchers} - types.keys():
            identity = types[label] = str(uuid4())
            rows["voucher_types"].append(MasterSyncTests.upsert(identity, label, guid=identity))
        prior = {row.component: {"publication": str(row.publication.sync_id), "cursor": row.cursor}
                 for row in TallyMasterCheckpoint.objects.filter(connection=self.first).select_related("publication")}
        self.lifecycle_publish_verified_masters(self.first, owner, self.incremental_master_epoch, prior, rows, "FULL", 3)
        if hasattr(self, "mixed_parties"):
            vouchers = [*vouchers, *[self.make_voucher(f"Release receipt {i}", "RECEIPT", "-3.00",
                [self.allocation("-3.00", classification="ON_ACCOUNT")], ledger=ledger,
                voucher_date=self.accounting_date.isoformat()) for i, ledger in enumerate(self.mixed_parties)]]
        entries = [{**row, "voucher_type_guid": types[row["voucher_type"]]} for row in vouchers]
        initial = [{**row, "state": "REGULAR"} if row["state"] == "DELETED" else row for row in entries]
        full = self.lifecycle_verified_financial(
            self.first, owner, self.incremental_empty_financial, initial, bills, "FULL", 3,
        )
        deleted = [{**row, "alter_id": row["alter_id"] + 1, "change_marker": 4}
                   for row in entries if row["state"] == "DELETED"]
        self.incremental_commercial_history = self.lifecycle_verified_financial(
            self.first, owner, full, deleted, [], "NATIVE", 4, coverage=entries,
        )
        replacements = {row["voucher_guid"]: row for row in deleted}
        self.incremental_commercial_entries = [replacements.get(row["voucher_guid"], row) for row in initial]
        self.incremental_commercial_bills = bills
        return (str(full.publication.sync_id),)

    def lifecycle_incomplete_commercial_history(self):
        current = self.incremental_commercial_history
        return self.lifecycle_verified_financial(self.first, self.incremental_owners[1],
            current, [], [], "NATIVE", current.cursor + 1, incomplete=True)

    def lifecycle_financial_masters(self, technical, owner, ledgers, types, *, previous=None):
        from .models import TallyMasterCheckpoint
        from .test_master_sync import MasterSyncTests

        rows = self.lifecycle_verified_master_rows(technical, ledgers)
        rows["voucher_types"] = [MasterSyncTests.upsert(identity, name, guid=identity) for name, identity in types.items()]
        anchors = list(TallyMasterCheckpoint.objects.filter(connection=technical).select_related("publication")) if previous else []
        self.lifecycle_publish_verified_masters(technical, owner, previous or str(uuid4()), {
            row.component: {"publication": str(row.publication.sync_id), "cursor": row.cursor} for row in anchors
        }, rows, "FULL", 9 if previous else 3)
        return TallyMasterCheckpoint.objects.get(connection=technical, component="ledgers")

    def lifecycle_settle_incremental_finding(self, job, installation, rounding):
        from .invoice_rehearsal import observation_accounting

        approved = observation_accounting(job.invoice_snapshot)
        report = self._phase7c_report(job, installation, candidate_changes={"accounting": {**approved, "rounding": rounding}})
        self.assertEqual(self._phase7c_apply(job, report)["outcome"], "ACCOUNTING_DISCREPANCY")
        finding = self._phase8a_scope(job).data["evidence"]
        decision = self._phase8a_decide(job, self._phase8a_decision_body(finding, choice="REQUEST_TALLY_CORRECTION"))
        self.assertEqual(decision.status_code, 200, decision.data)
        self.assertTrue(self._phase7c_apply(job, self._phase7c_report(job, installation))["review_required"])
        approver = fixtures.user(self.brand, f"incremental-finance-approver-{rounding}")
        authorization = self._phase8b_grant(job, approver)
        settlement = self._phase8a_decide(job, self._phase8b_settlement(finding, authorization))
        self.assertEqual(settlement.status_code, 200, settlement.data)
        return finding["finding_audit_id"], settlement.data["id"]

    def lifecycle_restored_history(self, customer, owner, archived=None):
        self.counter = self.imported_ledger("Restored financial counterparty", "Sales Accounts")
        self.master = 300
        day = self.accounting_date.isoformat()
        bill = {**self.bill("Current restored bill", "90.00"), "bill_date": day}
        receipt = self.make_voucher("Restored receipt", "RECEIPT", "-10.00",
            [self.allocation("-10.00", bill)], voucher_date=day)
        window = self.window(owner)
        self.lifecycle_provider = owner, window
        try:
            self.capture_balances([self.row("580.00", opening_balance="123.00")], "LEDGER_BALANCE")
            if not archived:
                seen, _ = self.complete([receipt], [bill], period_start=day, period_end=day)
        finally:
            del self.lifecycle_provider
        closed = fleet.FleetTests.close(self, owner, window)
        self.assertEqual(closed.status_code, 200, closed.data)
        if archived:
            from .models import TallyMasterCheckpoint

            master_checkpoint = TallyMasterCheckpoint.objects.get(connection=self.first, component="ledgers")
            ids = master_checkpoint.evidence["records"].keys()
            ledgers = list(TallyLedger.objects.filter(connection=self.first, external_id__in=ids).select_related("parent_group"))
            types = {receipt["voucher_type"]: str(uuid4())}
            self.lifecycle_financial_masters(self.first, owner, [*ledgers, self.counter], types,
                                             previous=master_checkpoint.source["epoch"])
            fresh = self.lifecycle_verified_financial(self.first, owner, None, [], [], "FULL", 7, archived=archived)
            receipt.update(change_marker=8, voucher_type_guid=types[receipt["voucher_type"]])
            current = self.lifecycle_verified_financial(self.first, owner, fresh, [receipt], [bill], "NATIVE", 8)
            self.assertNotEqual(current.connection_id, archived.connection_id)
            seen = (str(current.publication.sync_id),)
            print("PHASE12D2_RESTORATION " + json.dumps({"archived_cursor": archived.cursor, "fresh_cursor": fresh.cursor,
                "delta_cursor": current.cursor, "old_generation_rejected": True, "fresh_master_and_continuation": True}), flush=True)
        path = f"customers/{customer.pk}/outstanding/"
        query = {"from": day, "to": day}
        admin = self.get(path, params=query)
        assigned = self.get(path, params=query, actor=self.agent.user)
        self.assertEqual((admin.status_code, assigned.status_code), (200, 200))
        self.assertEqual(admin.data["currencies"], assigned.data["currencies"])
        current = admin.data["currencies"][0]
        self.assertEqual({key: current[key] for key in ("receivable", "receipt", "pending_bills")},
                         {"receivable": "540.00", "receipt": "10.00", "pending_bills": "90.00"})
        balance = admin.data["ledger_balance"][0]
        self.assertEqual((balance["opening"]["amount"], balance["closing_amount"]), ("123.00", "580.00"))
        return {"history_run": seen[0], "bill_guid": bill["bill_guid"], "receipt_guid": receipt["voucher_guid"],
                "currency_totals": current, "opening": balance["opening"]["amount"], "closing": balance["closing_amount"]}

    def lifecycle_b_sale(self, customer, variant, owner):
        technical = self.first
        self.observed = timezone.now()
        self.config = {
            "invoice_representation": "ACCOUNTING", "accounting_voucher_verified": True, "ledger_group": customer.tally_ledger.parent_group.name,
            "supplier_gstin": "27ABCDE1234F1Z5", "supplier_state": "Maharashtra", "supplier_state_code": "27",
        }
        sales = self.imported_ledger("B garment sales", "Sales Accounts")
        taxes = [
            {"ledger_id": row.pk, "ledger": row.name, "kind": kind, "rate": rate}
            for kind, rate in (("CGST", "2.5"), ("SGST", "2.5"), ("IGST", "5"))
            for row in [self.imported_ledger(f"B {kind}", "Duties & Taxes")]
        ]
        standard = TallyVoucherType.objects.create(company=self.brand, connection=technical, external_id=str(uuid4()),
            name="B automatic sales", is_inventory_voucher=True, numbering_method="Automatic")
        self.config.update(sales_ledger_id=sales.pk, sales_ledger=sales.name, tax_ledgers=taxes,
                           voucher_type_id=standard.pk, voucher_type=standard.name)
        # A current contradictory identity must block dispatch even after a verified switch.
        order = Order.objects.get(pk=self.workflow_call("post", "/api/orders/", {
            "customer": customer.pk, "agent": self.agent.pk,
        }, status=201)["id"])
        self.order = order
        self.workflow_call("post", f"/api/orders/{order.pk}/add-item/", {
            "qr_code": str(variant.qr_code), "size_group": "M,L,XL", "quantity": 1,
        }, status=201)
        self.workflow_call("post", f"/api/orders/{order.pk}/place-order/", {})
        self.workflow_pack(order, full=True)
        # Keep this negative control out of the fixture used to prove clean retirement.
        with transaction.atomic():
            self.observe(technical, self.admin, technical.agent, uuid4())
            identity_rejected = self.assert_dispatch_blocked("company_identity_mismatch")
            transaction.set_rollback(True)
        self.lifecycle_verify_current_company(technical)
        rejected = self.assert_dispatch_blocked("accounting_config_unverified")
        with self.settings(TALLY_TEST_COMPANY_IDENTIFIERS=frozenset({technical.external_id})):
            self.optional_policy()
            stock = self.master("B independently verified shirts")
            self.mapping_for("Shirts", stock)
            groups = list(TallyLedgerGroup.objects.filter(connection=technical).values(
                "external_id", "name", "path", "parent_external_id", "depth"))
            rows = [
                {"external_id": ledger.external_id, "name": ledger.name, "group_external_id": ledger.parent_group.external_id,
                 "signed_closing_balance": "0", "is_customer": ledger.is_customer,
                 **({"gst_registration_type": "UNREGISTERED", "state": "Maharashtra", "country": "India"}
                    if ledger.pk == customer.tally_ledger_id else {})}
                for ledger in TallyLedger.objects.filter(connection=technical).select_related("parent_group")
            ]
            types = list(TallyVoucherType.objects.filter(connection=technical).values(
                "external_id", "name", "numbering_method", "is_inventory_voucher"))
            provider = self.window(owner)
            lease = self.lifecycle_begin_master(owner, provider)
            master = self.lifecycle_master_api(owner, provider, lease, rows, groups=groups, types=types, stocks=[{
                "external_id": stock.external_id, "name": stock.name, "guid": stock.guid, "unit": stock.unit, "hsn": stock.hsn,
            }])
            finished = fleet.FleetTests.close(self, owner, provider)
            self.assertEqual(finished.status_code, 200, finished.data)
            dispatched = self.dispatch_api()
            self.assertEqual(dispatched.status_code, 200, dispatched.data)
            invoice = DispatchInvoice.objects.get(pk=dispatched.data["invoice_id"])
            approved = self.approve(invoice)
            self.assertEqual(approved.status_code, 200, approved.data)
            settled = self.lifecycle_verified_invoice(invoice, UUID(owner["installation"]), native_master=81)
            self.assertEqual(settled.status, "SYNCED")
        return {"order": order.pk, "invoice": invoice.pk, "customer": customer.pk, "job": settled.pk,
                "before_operational_identity_http": identity_rejected.status_code,
                "before_configuration_http": rejected.status_code, "master": master}

    def lifecycle_activate(self, retired, guid, name, *, restoration=None):
        prepared, token, prep_grant = self.prepare(retired, guid, name)
        if guid is None:
            result = self.activate(authorize_activation(**self.scope(prepared)))
            self.assertIsNone(result.get("destination_connection_id"))
            return result, {}
        active_scope = operating_context(self.brand.pk)
        self.assertFalse(active_scope.available)
        self.assertEqual(self.connector_api(token).get("/api/tally/connector/invoice-sync/").status_code, 401)
        projection = self.projection(prepared)
        if restoration is not None:
            projection.update(restoration)
        activation_scope = self.scope(prepared, projection)
        for invalid in ({**projection, "complete": False},
                        {**projection, "groups": projection["groups"] + [projection["groups"][0]]},
                        {**projection, "challenge_id": str(uuid4())}):
            with self.assertRaises(ValidationError):
                authorize_activation(**{**activation_scope, "projection": invalid})
        other = fixtures.user(self.brand, f"12c-preparation-other-{active_scope.revision}")
        with self.assertRaises(PermissionDenied):
            begin_preparation(authorization=prep_grant, actor_id=other.pk)
        self.assertEqual(finish_preparation(authorization=prep_grant, actor_id=self.admin.pk), prepared)
        grant = authorize_activation(**activation_scope)
        purpose = activation_scope["purpose"]
        with mock.patch("apps.tally.activation._record", side_effect=RuntimeError("controlled activation rollback")):
            with self.assertRaisesMessage(RuntimeError, "controlled activation rollback"):
                self.activate(grant, projection, purpose)
        self.assertFalse(operating_context(self.brand.pk).available)
        result = self.activate(grant, projection, purpose)
        self.assertEqual(self.activate(grant, projection, purpose), result)
        self.assertEqual(self.connector_api(token).get("/api/tally/connector/workspace/").status_code, 401)
        return result, {"bad_projections": 3, "other_actor_preparation_rejected": True,
                        "activation_rollback": True, "exact_activation_replay": True}

    def lifecycle_transition(self, sale, finance):
        source = self.first
        original_token = self.token
        original_connector = TallyAgent.objects.get(connection=source)
        original_headers = headers(self.brand)
        ticket = issue_ticket(self.admin)
        customer = sale["customer"]
        variant = sale["variants"][0]
        size = ItemVariantSize.objects.get(item_variant=variant)
        independent = Brand.objects.create(name="Unrelated lifecycle tenant")
        unrelated = fixtures.user(independent, "phase12c-unrelated")
        escalation = fixtures.user(self.brand, "phase12c-escalation")
        DeviceToken.objects.create(user=self.admin, token="phase12c-isolated-endpoint")
        policy = {
            **incidents.IncidentTests.policy(self, [self.admin.pk], escalation.pk),
            "reasons": ["ACCOUNTING_DISCREPANCY"],
        }
        with self.settings(TALLY_SYNTHETIC_INCIDENT_NOTICE_POLICIES={(self.brand.pk, 1): policy}):
            settled = self.workflow_reconciliation(sale["regular_job"], None, sale["installation"], reopen=False)
        incident = DiagnosticIncident.objects.get(pk=settled["incident"])
        notice = DiagnosticNotice.objects.filter(revision__incident=incident).order_by("pk").first()
        self.assertIsNotNone(notice)
        self.assertGreater(incident.revisions.get(number=1).deliveries.count(), 0)
        late_work = DiagnosticWork.objects.filter(brand=self.brand, workspace_revision=1, lane="connector").first()
        initial_outstanding = TallyOutstandingSnapshot.objects.get(
            connection=source, status="COMPLETE", reconciliation__financial_capture__capture_type="OUTSTANDING",
        ).sync_run.sync_id
        opening_closing = TallyOutstandingSnapshot.objects.get(
            connection=source, status="COMPLETE", reconciliation__financial_capture__capture_type="LEDGER_BALANCE",
        ).sync_run.sync_id
        scoped_groups = {row.pk: row for row in TallyLedgerGroup.objects.filter(connection=source)}
        linked = list(TallyLedger.objects.filter(connection=source, customer__dataset_id=source.dataset_id)
                      .select_related("parent_group"))
        used_groups = {pk for ledger in linked for pk in ancestry(ledger.parent_group, scoped_groups)}
        groups = [{"guid": row.external_id, "name": row.name,
                   "parent_guid": scoped_groups[row.parent_id].external_id if row.parent_id else None}
                  for row in scoped_groups.values() if row.pk in used_groups]
        ledgers = [{"guid": row.external_id, "name": row.name, "group_guid": row.parent_group.external_id,
                    "is_customer": True} for row in linked]
        old_ledger = customer.tally_ledger_id
        old_customers = {entry.pk for entry in Customer.objects.filter(dataset_id=source.dataset_id)}
        permanent = self.lifecycle_permanent()
        opening_stock = self.lifecycle_stock()
        protected = self.lifecycle_preserved(sale, source)
        old_event = SyncChange.objects.filter(company_id=self.brand.pk, entity="financial").latest("pk")
        self.assertIn("OUTSTANDING_BALANCE_RECORD", {row["code"] for row in switching_readiness(
            actor_id=self.admin.pk, brand_id=self.brand.pk,
        )["informational"]})
        original_stock = size.stock
        incremental_finance = os.environ.get("STOCKFLOW_PHASE12D2_RESTORATION") == "1"
        incremental = incremental_finance or os.environ.get("STOCKFLOW_PHASE12D1_RESTORATION") == "1"
        old_owners = None
        old_checkpoint = None
        old_financial = None
        if incremental:
            from .models import TallyMasterCheckpoint

            old_owners = getattr(self, "incremental_owners", None) or self.fleet_initialize(3)
            with self.settings(TALLY_SYNTHETIC_MASTER_ENABLED=True, TALLY_SYNTHETIC_ACCOUNTING_ENABLED=incremental_finance):
                if incremental_finance:
                    frozen = TallyOutstandingSnapshot.objects.get(connection=source, status="COMPLETE",
                        reconciliation__financial_capture__capture_type="VOUCHER_HISTORY")
                    rows = list(TallyVoucherVersion.objects.filter(run=frozen.sync_run).values_list("evidence", flat=True))
                    old_financial = getattr(self, "incremental_commercial_history", None)
                    if old_financial:
                        rows = self.incremental_commercial_entries
                        old_checkpoint = TallyMasterCheckpoint.objects.get(connection=source, component="ledgers")
                        types = {row["voucher_type"]: row["voucher_type_guid"] for row in rows}
                    else:
                        types = {name: str(uuid4()) for name in {row["voucher_type"] for row in rows}}
                        old_checkpoint = self.lifecycle_financial_masters(source, old_owners[0], [*linked, self.counter], types)
                    entries = [{**{key: val for key, val in row.items() if key != "protected_job_id"},
                                "voucher_type_guid": types[row["voucher_type"]]} for row in rows]
                    bills = list(frozen.bills.values_list("source_evidence", flat=True))
                    if old_financial:
                        bills = self.incremental_commercial_bills
                    if not old_financial:
                        old_financial = self.lifecycle_verified_financial(source, old_owners[0], None, entries, bills, "FULL", 3)
                    job = sale["regular_job"]
                    job.refresh_from_db()
                    protected_voucher = next(row for row in entries if row["voucher_guid"] == job.tally_voucher_identifier)
                    baseline = TallyVoucherVersion.objects.get(run=old_financial.baseline,
                                                                external_id=protected_voucher["voucher_guid"])
                    self.assertEqual(baseline.evidence["protected_job_id"], job.pk)
                    original_job = canonical_hash(job.reconciliation_details)
                    if hasattr(self, "incremental_empty_financial"):
                        from .accounting_incremental import current_versions, fingerprint, passport

                        self.master = 490
                        receipt_marker = old_financial.cursor + 1
                        additional = self.make_voucher("Additional synthetic receipt", "RECEIPT", "-39.50",
                            [self.allocation("-39.50", bills[0])], voucher_date=self.accounting_date.isoformat(),
                            change_marker=receipt_marker, voucher_type_guid=types["Configured label"])
                        del self.master
                        entries.append(additional)
                        old_financial = self.lifecycle_verified_financial(source, old_owners[0], old_financial, [additional],
                            [{**bills[0], "amount": "600.00"}], "NATIVE", receipt_marker, coverage=entries, fail_once=True)
                        self.assertEqual({row.external_id: passport(row) for row in current_versions(old_financial)},
                            {row["voucher_guid"]: [fingerprint(row), row["alter_id"]] for row in entries})
                        report = self.get(f"customers/{sale['customer'].pk}/outstanding/",
                            params={"from": self.accounting_date.isoformat(), "to": self.accounting_date.isoformat()})
                        self.assertEqual(report.status_code, 200, report.data)
                        current = report.data["currencies"][0]
                        self.assertEqual((current["receipt"], current["pending_bills"], current["receivable"]),
                                         ("514.50", "600.00", "680.00"))
                        print("PHASE12D3_COMMERCIAL_RECEIPT " + json.dumps({"order": sale["order"].pk,
                            "invoice": job.invoice_id, "protected_job": job.pk, "receipt": additional["voucher_guid"],
                            "cursor": old_financial.cursor, "exact_complete_reference": True, "rollback_and_exact_replay": True,
                            "receipt_total": current["receipt"], "bills": current["pending_bills"], "official": current["receivable"]}),
                            flush=True)
                    marker = old_financial.cursor + 1
                    change = {**protected_voucher, "alter_id": protected_voucher["alter_id"] + 1, "change_marker": marker,
                              "voucher_number": protected_voucher["voucher_number"] + "-DIFFERENT"}
                    old_financial = self.lifecycle_verified_financial(source, old_owners[0], old_financial, [change], [],
                        "NATIVE", marker, coverage=entries)
                    observed = TallyVoucherVersion.objects.get(run=old_financial.publication,
                                                               external_id=protected_voucher["voucher_guid"])
                    self.assertEqual((observed.disposition, observed.evidence["protected_job_id"]), ("HELD", job.pk))
                    job.refresh_from_db()
                    self.assertEqual(canonical_hash(job.reconciliation_details), original_job)
                    self.assertTrue(DiagnosticWork.objects.filter(brand=self.brand, lane="invoice",
                                                                   entity_key=str(job.invoice_id)).exists())
                    first_finding, settlement = self.lifecycle_settle_incremental_finding(job, sale["installation"], "0.03")
                    corrected = {**protected_voucher, "alter_id": change["alter_id"] + 1, "change_marker": marker + 1}
                    old_financial = self.lifecycle_verified_financial(source, old_owners[0], old_financial, [corrected], [],
                        "NATIVE", marker + 1, coverage=entries)
                    publication = TallyVoucherVersion.objects.get(run=old_financial.publication, external_id=corrected["voucher_guid"])
                    self.assertEqual((publication.disposition, publication.evidence["protected_job_id"]), ("VERIFIED", job.pk))
                    reopened = {**change, "alter_id": corrected["alter_id"] + 1, "change_marker": marker + 2}
                    old_financial = self.lifecycle_verified_financial(source, old_owners[0], old_financial, [reopened], [],
                        "NATIVE", marker + 2, coverage=entries)
                    self.assertEqual(TallyVoucherVersion.objects.get(run=old_financial.publication,
                        external_id=reopened["voucher_guid"]).disposition, "HELD")
                    second_finding, second_settlement = self.lifecycle_settle_incremental_finding(job, sale["installation"], "0.04")
                    self.assertNotEqual(first_finding, second_finding)
                    corrected.update(alter_id=reopened["alter_id"] + 1, change_marker=marker + 3)
                    old_financial = self.lifecycle_verified_financial(source, old_owners[0], old_financial, [corrected], [],
                        "NATIVE", marker + 3, coverage=entries)
                    self.assertEqual(TallyVoucherVersion.objects.get(run=old_financial.publication,
                        external_id=corrected["voucher_guid"]).disposition, "VERIFIED")
                    print("PHASE12D2_PROTECTED " + json.dumps({"prior_invoice_verified": True, "incremental_hold": True,
                        "authorized_observation_required": True, "read_only_discrepancy": True,
                        "separately_authorized_settlement": settlement, "fresh_financial_reverification": True,
                        "reopened_finding": second_finding, "second_authorized_settlement": second_settlement,
                        "original_claim_and_receipt_sha256": original_job}), flush=True)
                    protected = self.lifecycle_preserved(sale, source)
                else:
                    self.lifecycle_publish_verified_masters(source, old_owners[0], str(uuid4()), {},
                        self.lifecycle_verified_master_rows(source, linked), "FULL", 3)
                    old_checkpoint = TallyMasterCheckpoint.objects.get(connection=source, component="ledgers")
        retired_a, a_drain = self.lifecycle_retire(owners=old_owners, observed_ledgers=linked, unrelated=unrelated)
        self.assertEqual(self.lifecycle_permanent(), permanent)
        self.assertEqual(self.lifecycle_stock(), opening_stock)
        size.refresh_from_db()
        self.assertEqual(size.stock, original_stock)
        self.assertIsNone(resolve_ticket(ticket))
        cannot_reuse = {
            "draft": self.admin_api().post(f"/api/orders/{self.draft.pk}/place-order/", {}, format="json", **original_headers).status_code,
            "workspace": self.connector_api(original_token).get("/api/tally/connector/workspace/").status_code,
            "invoice_report": self.connector_api(original_token).post(
                f"/api/tally/connector/invoice-sync/{sale['regular_job'].pk}/report/", {}, format="json",
            ).status_code,
            "ledger_report": self.connector_api(original_token).post(
                f"/api/tally/connector/ledger-sync/{sale['ledger_job'].pk}/report/", {}, format="json",
            ).status_code,
            "financial_finalize": self.connector_api(original_token).post(
                f"/api/tally/sync/{initial_outstanding}/finalize/", {}, format="json",
            ).status_code,
            "master_batch": self.connector_api(original_token).post(
                a_drain["drained_master_path"] + "ledgers/", {"batch_index": 0, "ledgers": []}, format="json",
            ).status_code,
        }
        self.assertEqual(cannot_reuse, {"draft": 409, "workspace": 401, "invoice_report": 401,
                                        "ledger_report": 401, "financial_finalize": 401, "master_batch": 401})
        original_job = TallyInvoiceSyncJob.objects.get(pk=sale["regular_job"].pk)
        accounting = original_job.reconciliation_details
        exact_report = {"scope": accounting["synthetic_claim"], "status": "OPTIONAL_PENDING",
                        "receipt": accounting["creation_receipt"], "readback": accounting["creation_readback"]}
        self.assertEqual(canonical_hash(exact_report), sale["optional"]["report_sha256"])
        with self.assertRaisesMessage(APIValidationError, "current registered Tally workspace"):
            report_optional_invoice(job_id=original_job.pk, connector=original_connector, report=exact_report)
        self.assertFalse(visible_changes(SyncChange.objects.filter(pk=old_event.pk), self.admin, None).exists())

        activated_b, b_proof = self.lifecycle_activate(retired_a, uuid4(), source.name)
        b = operational_connections(self.brand.pk).get()
        self.assertEqual(b.name, source.name)
        self.assertNotEqual(b.external_id, source.external_id)
        self.assertNotEqual(b.dataset_id, source.dataset_id)
        self.assertEqual(self.admin_api().get(f"/api/customers/{customer.pk}/").status_code, 404)
        self.assertEqual(self.admin_api().get(f"/api/orders/{sale['order'].pk}/").status_code, 404)
        self.assertFalse(TallyAgentGroupAssignment.objects.filter(group__connection=b).exists())
        self.assertEqual(self.get("outstanding/summary/").data["availability"], "UNAVAILABLE")
        history = verify_archived_history(actor_id=self.admin.pk, brand_id=self.brand.pk, dataset_id=source.dataset_id)
        self.assertEqual(set(history["customer_ids"]), old_customers)
        self.assertTrue({invoice.pk for invoice in sale["invoices"]}.issubset({row["id"] for row in history["invoice_snapshots"]}))
        archived = self.lifecycle_archives(source, finance, initial_outstanding, opening_closing, sale, incident, unrelated)
        materialize_notice(notice.pk, notice.ready_at)
        notice.refresh_from_db()
        self.assertEqual(notice.state, "SUPERSEDED")
        self.assertFalse(notice.deliveries.exists())
        if late_work is not None:
            self.assertTrue(consume_work(late_work.pk))
            self.assertFalse(DiagnosticWork.objects.filter(pk=late_work.pk).exists())

        self.first = b
        self.token = self.register(b)
        b.refresh_from_db()
        b_owners = self.fleet_initialize(2)
        b_buyer = Customer.objects.get(dataset_id=b.dataset_id)
        b_sale = self.lifecycle_b_sale(b_buyer, variant, b_owners[0])
        size.refresh_from_db()
        self.assertEqual(size.stock, original_stock - 1)
        b_stock = {**opening_stock, size.pk: original_stock - 1}
        self.assertEqual(self.lifecycle_stock(), b_stock)
        b_buyer.refresh_from_db()
        b_capture = self.lifecycle_finance_set(b, b_buyer, b_owners[0], "220.00")
        self.assertEqual(self.get("outstanding/summary/").data["currencies"][0]["receivable"], "220.00")
        self.assertEqual(self.archive("balances", source=source, component="OUTSTANDING", capture=b_capture).status_code, 404)
        retired_b, b_drain = self.lifecycle_retire(owners=b_owners)

        restored, restore_proof = self.lifecycle_activate(retired_b, UUID(source.external_id), "Restored A",
                                                         restoration={"groups": groups, "ledgers": ledgers})
        a_new = operational_connections(self.brand.pk).get()
        self.assertEqual((a_new.dataset_id, a_new.external_id), (source.dataset_id, source.external_id))
        self.assertNotEqual(a_new.pk, source.pk)
        customer.refresh_from_db()
        self.assertNotEqual(customer.tally_ledger_id, old_ledger)
        self.assertEqual(customer.tally_ledger.connection_id, a_new.pk)
        self.assertEqual(customer.tally_ledger.external_id, sale["ledger_job"].ledger.external_id)
        fresh_empty = self.get("outstanding/summary/").data
        self.assertEqual((fresh_empty["availability"], fresh_empty["currencies"]), ("UNAVAILABLE", []))
        self.assertFalse(TallyInvoiceSyncJob.objects.filter(connection=a_new).exists())
        self.assertNotEqual(a_new.accounting_config_state, "VERIFIED")
        self.assertEqual(self.lifecycle_preserved(sale, source), protected)
        self.assertEqual(self.lifecycle_permanent(), permanent)
        self.assertEqual(self.connector_api(original_token).get("/api/tally/connector/workspace/").status_code, 401)
        self.first = a_new
        self.token = self.register(a_new)
        a_new.refresh_from_db()
        new_owners = self.fleet_initialize(2)
        self.lifecycle_verify_current_company(a_new)
        self.assertEqual(customer.import_status, "ACTIVE")
        before_master = self.lifecycle_finance_set(a_new, customer, new_owners[0], "540.00", require_fresh_master=True)
        self.assertEqual(self.get("outstanding/summary/").data["availability"], "UNAVAILABLE")
        with self.settings(TALLY_SYNTHETIC_MASTER_ENABLED=True,
                           TALLY_SYNTHETIC_ACCOUNTING_ENABLED=incremental_finance) if incremental else nullcontext():
            if incremental:
                master_restored = self.lifecycle_incremental_restored_master(
                    a_new, new_owners[0], linked, old_checkpoint, customer,
                )
            else:
                master_restored = self.lifecycle_restored_master(a_new, new_owners[0], linked)
            customer.refresh_from_db()
            self.assertEqual((customer.source, customer.import_status), ("LEGACY", "ACTIVE"))
            latest = self.lifecycle_finance_set(a_new, customer, new_owners[0], "540.00")
            summary = self.get("outstanding/summary/")
            self.assertEqual(summary.status_code, 200, summary.data)
            self.assertEqual([group["receivable"] for group in summary.data["currencies"]], ["540.00"], summary.data)
            current_history = self.lifecycle_restored_history(customer, new_owners[0], archived=old_financial)
        previous_capture = self.post(f"/api/tally/sync/{initial_outstanding}/finalize/", {}, new_owners[0])
        self.assertEqual(previous_capture.status_code, 404, previous_capture.data)
        self.assertEqual(self.read_archive("balances", source=source, component="OUTSTANDING", capture=(initial_outstanding,))["results"],
                         archived["outstanding"]["results"])
        size.refresh_from_db()
        self.assertEqual(size.stock, original_stock - 1)
        self.assertEqual(self.lifecycle_stock(), b_stock)
        closed_a, restored_drain = self.lifecycle_retire(owners=new_owners)
        standalone, _ = self.lifecycle_activate(closed_a, None, "Explicit standalone transition")
        self.assertEqual(operating_context(self.brand.pk).mode, "STANDALONE")
        self.assertFalse(operational_connections(self.brand.pk).exists())
        buyer, order, remainder, standalone_invoices = modes.OperatingModeTests.local_sale(
            self, self.brand, self.admin, self.agent, variant,
        )
        size.refresh_from_db()
        self.assertEqual(size.stock, original_stock - 3)
        self.assertEqual(self.lifecycle_stock(), {**opening_stock, size.pk: original_stock - 3})
        self.assertEqual(self.lifecycle_preserved(sale, source), protected)
        self.assertEqual(self.lifecycle_permanent(), permanent)
        self.assertIn(b_sale["order"], verify_archived_history(
            actor_id=self.admin.pk, brand_id=self.brand.pk, dataset_id=b.dataset_id,
        )["order_ids"])
        self.assertEqual(self.read_archive("balances", source=a_new, component="OUTSTANDING", capture=latest)["results"][0]["signed_amount"],
                         "540.00")
        print("PHASE12C_COMPOUND " + json.dumps({
            "A": {"dataset": source.dataset_id, "generation": source.pk, "guid": source.external_id, "customer": customer.pk,
                  "order": sale["order"].pk, "fleet": a_drain, "optional": sale["optional"],
                  "settlement": settled, "archives_while_B_active": archived, "historical": history,
                  "original_available_sets": original_stock, "archive_notice": notice.state},
            "B": {"dataset": b.dataset_id, "generation": b.pk, "guid": b.external_id, "same_display_name": b.name == source.name,
                  "revision": activated_b["workspace_revision"], "activation": b_proof, "sale": b_sale,
                  "outstanding": "220.00", "fleet": b_drain},
            "A_restored": {"dataset": a_new.dataset_id, "generation": a_new.pk, "guid": a_new.external_id,
                           "revision": restored["workspace_revision"], "customer": customer.pk,
                           "old_ledger": old_ledger, "fresh_ledger": customer.tally_ledger_id,
                           "master_refresh": master_restored,
                           "financial_rejected_before_fresh_master": before_master,
                           "fresh_capture": latest[0], "availability_before_capture": fresh_empty["availability"],
                           "fresh_outstanding": "540.00", "activation": restore_proof, "fleet": restored_drain},
            "restored_current_history": current_history,
            "standalone": {"dataset": standalone["dataset_id"], "revision": standalone["workspace_revision"],
                           "customer": buyer, "order": order, "remainder": remainder,
                           "invoices": [invoice.pk for invoice in standalone_invoices]},
            "stock_sets": {"A_before_retire": original_stock, "B_after_sale": original_stock - 1,
                           "restored_A": original_stock - 1, "standalone_after_sale": size.stock},
            "stale_operations": {**cannot_reuse, "old_capture_by_current_installation": previous_capture.status_code},
            "protected": protected,
            "protected_before_and_after_sha256": canonical_hash(protected),
            "permanent": permanent, "available_stock_before_and_after": [opening_stock, self.lifecycle_stock()],
            "permanent_before_and_after_sha256": canonical_hash(permanent),
            "old_realtime_ticket_rejected": True, "old_notification_superseded": True,
            "old_exact_accounting_replay_rejected": True,
            "unauthorized_external_accounting_operations": 0, "real_pushes": 0,
        }, default=str), flush=True)

    def lifecycle_archives(self, source, finance, outstanding, closing, sale, incident, unrelated):
        report = self.read_archive("balances", source=source, component="OUTSTANDING", capture=(outstanding,))
        self.assertEqual({row["currency"]: row["signed_amount"] for row in report["results"]}, {"INR": "680.00", "USD": "0.00"})
        balances = self.read_archive("balances", source=source, component="LEDGER_BALANCE", capture=(closing,))
        self.assertEqual(balances["results"][0]["signed_amount"], "700.00")
        bills = self.read_archive("bills", source=source, component="VOUCHER_HISTORY", capture=(finance["history_run"],))
        self.assertEqual(bills["results"][0]["pending_amount"], "639.50")
        voucher = self.read_archive("vouchers", source=source, component="VOUCHER_HISTORY", capture=(finance["history_run"],),
                                    params={"version": finance["voucher_version"]})
        self.assertEqual(voucher["results"][0]["voucher_guid"], finance["voucher_guid"])
        job = historical_job_evidence(brand_id=self.brand.pk, actor_id=self.admin.pk, connection_id=source.pk,
                                     kind="INVOICE", job_id=sale["regular_job"].pk, reason="Synthetic exact archive")
        self.assertEqual(job["external_identifier"], finance["voucher_guid"])
        historical = incidents.IncidentTests.read(self, incident, params={"history": "true"})
        self.assertEqual(historical.status_code, 200, historical.data)
        self.assertFalse(historical.data["can_acknowledge"])
        self.assertIsNone(historical.data["finding"]["destination"])
        self.assertEqual(incident.revisions.get(number=1).acknowledgments.count(), 2)
        denied = {}
        for actor, key in ((self.agent.user, "agent"), (unrelated, "foreign")):
            response = self.archive("balances", source=source, component="OUTSTANDING", capture=(outstanding,),
                                    actor=actor, scope=headers(actor.brand))
            self.assertIn(response.status_code, (403, 404))
            denied[key] = response.status_code
        self.assertEqual(incidents.IncidentTests.acknowledge_incident(self, incident, 1, history=True).status_code, 403)
        return {"outstanding": report, "closing": balances, "bills": bills, "voucher": voucher,
                "execution": job, "incident": str(incident.pk), "retained_acknowledgments": 2, "denied": denied}
