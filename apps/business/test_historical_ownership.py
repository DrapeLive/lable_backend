import json
import os
from concurrent.futures import ThreadPoolExecutor
from time import perf_counter
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID

from django.core.exceptions import PermissionDenied
from django.db import close_old_connections, connection
from django.test import TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import DispatchInvoice, Order, OrderItem
from apps.tally.company_observations import consume_challenge, issue_challenge
from apps.tally.models import (
    TallyAgent, TallyCompanyConnection, TallyCustomerOutstanding, TallyInvoiceSyncJob,
    TallyLedger, TallyOutstandingSnapshot, TallySyncRun, TallyVoucher,
)

from .datasets import advance_workspace_revision
from .historical_ownership import analyze_historical_ownership, canonical_digest, validate_historical_manifest
from .historical_sources import CONNECTION, CUSTOMER, INVOICE, INVOICE_JOB, LEDGER, ORDER, RUN, read_sources
from .models import Brand, CommercialDataset
from .test_dataset_operating_context import user


GUID = UUID("abcdef01-2345-4678-9abc-def012345678")
OTHER_GUID = UUID("23456789-1234-4678-9abc-def012345678")


class HistoricalOwnershipTests(TransactionTestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Synthetic Brand")
        self.admin = user(self.brand, "phase2a-admin")

    def analyze(self):
        return analyze_historical_ownership(actor_id=self.admin.pk, brand_id=self.brand.pk)

    def validate(self, manifest):
        return validate_historical_manifest(actor_id=self.admin.pk, brand_id=self.brand.pk, previous=manifest)

    @staticmethod
    def records(manifest):
        return {(row["model"], row["id"]): row for row in manifest["records"]}

    def observe(self, accounting, observed=GUID):
        agent, _ = TallyAgent.objects.get_or_create(connection=accounting)
        if not agent.token_hash:
            agent.issue_token()
            agent.save()
        challenge = issue_challenge(company=self.brand, connection_id=accounting.pk, actor=self.admin)
        return consume_challenge(agent, challenge.pk, observed_guid=observed,
                                 observed_company=accounting.name, payload_sha256="e" * 64)

    def history(self):
        accounting = TallyCompanyConnection.objects.create(
            company=self.brand, name="Synthetic Books", external_id=str(GUID),
        )
        evidence = self.observe(accounting)
        ledger = TallyLedger.objects.create(company=self.brand, connection=accounting, external_id="fixture-ledger",
                                          name="SYNTHETIC_PRIVATE_CUSTOMER")
        customer = Customer.objects.create(company=self.brand, tally_ledger=ledger, tally_synced_at=timezone.now(),
                                           name="SYNTHETIC_PRIVATE_CUSTOMER", gst="PRIVATE_GST", source="TALLY")
        original = Order.objects.create(customer=customer, status="DISPATCHED")
        remainder = Order.objects.create(customer=customer, status="DISPATCHED", split_from=original)
        approved = {
            "invoice_id": 0, "customer_id": customer.pk, "original_order_id": original.pk,
            "dispatch_order_id": remainder.pk, "ledger_id": ledger.pk, "connection_id": accounting.pk,
            "tally_company_guid": str(GUID), "customer_name": customer.name,
        }
        # Populate the generated invoice ID before the approval snapshot freezes.
        invoice = DispatchInvoice(
            original_order=original, dispatch_order=remainder, customer=customer, invoice_number="SYNTHETIC-INVOICE",
            sequence=1, dispatched_at=timezone.now(), item_snapshot=[{"name": customer.name}],
        )
        invoice.save()
        approved["invoice_id"] = invoice.pk
        invoice.review_status = "APPROVED"
        invoice.approved_at = timezone.now()
        invoice.approved_tally_snapshot = approved
        invoice.save()
        return accounting, evidence, ledger, customer, original, remainder, invoice

    def test_verified_tally_existing_and_proposed_destinations_without_writes(self):
        accounting, evidence, ledger, customer, original, remainder, invoice = self.history()
        before = [list(model.objects.order_by("pk").values()) for model in (
            Customer, Order, DispatchInvoice, TallyCompanyConnection, TallyLedger, CommercialDataset,
        )]
        proposed = self.analyze()
        for label, obj in ((CONNECTION, accounting), (CUSTOMER, customer), (ORDER, original), (ORDER, remainder), (INVOICE, invoice)):
            result = self.records(proposed)[label, obj.pk]
            self.assertEqual(result["classification"], "DETERMINISTIC", result)
            self.assertEqual(result["destination"], {"kind": "PROPOSED_TALLY_DATASET", "company_guid": str(GUID)})
        self.assertEqual(proposed["connection_histories"][0]["trusted_evidence_ids"], [evidence.pk])
        self.assertEqual(proposed, self.analyze())
        self.assertEqual(before, [list(model.objects.order_by("pk").values()) for model in (
            Customer, Order, DispatchInvoice, TallyCompanyConnection, TallyLedger, CommercialDataset,
        )])
        self.assertFalse(CommercialDataset.objects.exists())
        dataset = CommercialDataset.objects.create(
            brand=self.brand, name="Synthetic verified", mode="TALLY",
            verified_tally_company_guid=GUID, tally_identity_verified_at=timezone.now(),
        )
        self.assertEqual(self.records(self.analyze())[CUSTOMER, customer.pk]["destination"],
                         {"kind": "EXISTING_DATASET", "dataset_id": dataset.pk})
        self.assertIsNone(TallyCompanyConnection.objects.get(pk=accounting.pk).dataset_id)
        self.assertNotIn("SYNTHETIC_PRIVATE", json.dumps(proposed))
        self.assertNotIn("token_hash", json.dumps(proposed))
        self.assertNotIn("raw_xml", json.dumps(proposed))
        if os.environ.get("STOCKFLOW_PHASE2A_EXPORT_EXAMPLE") == "1":
            print("PHASE2A_EXAMPLE " + json.dumps(proposed, sort_keys=True, separators=(",", ":")))

    def test_positive_standalone_and_insufficient_legacy(self):
        standalone = CommercialDataset.objects.create(brand=self.brand, name="Standalone", mode="STANDALONE")
        known = Customer.objects.create(company=self.brand, dataset=standalone, name="Fixture")
        order = Order.objects.create(customer=known, dataset=standalone)
        unknown = Customer.objects.create(company=self.brand, name="Fixture")
        agent = Agent.objects.create(user=user(self.brand, "legacy-agent", "AGENT"))
        ambiguous = Customer.objects.create(agent=agent, name="Fixture")
        result = self.records(self.analyze())
        self.assertEqual(result[CUSTOMER, known.pk]["classification"], "ALREADY_ATTRIBUTED")
        self.assertEqual(result[ORDER, order.pk]["destination"]["dataset_id"], standalone.pk)
        self.assertEqual(result[CUSTOMER, unknown.pk]["classification"], "INSUFFICIENT_EVIDENCE")
        self.assertIn("UNRESOLVED_TENANT_OWNERSHIP", result[CUSTOMER, ambiguous.pk]["reason_codes"])
        self.assertEqual(CommercialDataset.objects.count(), 1)

    def test_unverified_alias_current_guid_and_uncovered_order(self):
        accounting = TallyCompanyConnection.objects.create(company=self.brand, name="Alias", external_id="alias")
        self.assertIn("UNVERIFIED_LEGACY_ALIAS", self.analyze()["connection_histories"][0]["reasons"])
        current = TallyCompanyConnection.objects.create(company=self.brand, name="Verified", external_id=str(GUID))
        self.observe(current)
        state = {row["connection_id"]: row for row in self.analyze()["connection_histories"]}
        self.assertIn("HISTORICAL_COMPANY_COVERAGE_MISSING", state[current.pk]["reasons"])

    def test_ambiguous_old_orders_are_not_assigned_using_current_ledger(self):
        _, _, _, customer, _, _, invoice = self.history()
        new = Order.objects.create(customer=customer, status="DISPATCHED")
        records = self.records(self.analyze())
        self.assertIn("ORDER_WITHOUT_HISTORICAL_ACCOUNTING_EVIDENCE", records[ORDER, new.pk]["reason_codes"])
        self.assertEqual(records[INVOICE, invoice.pk]["classification"], "INSUFFICIENT_EVIDENCE")

    def test_analysis_redacts_cross_tenant_edges_and_denies_foreign_actor(self):
        foreign = Brand.objects.create(name="Foreign Brand")
        other = user(foreign, "phase2a-foreign")
        own_agent = Agent.objects.create(user=user(self.brand, "phase2a-agent", "AGENT"))
        customer = Customer.objects.create(company=self.brand, agent=own_agent, name="Owner fixture")
        hidden = Customer.objects.create(company=foreign, name="FOREIGN_SECRET")
        with self.assertRaises(PermissionDenied):
            analyze_historical_ownership(actor_id=other.pk, brand_id=self.brand.pk)
        with self.assertRaises(PermissionDenied):
            analyze_historical_ownership(actor_id=own_agent.user_id, brand_id=self.brand.pk)

        def old_sources(brand_id):
            records, edges = read_sources(brand_id)
            records[CUSTOMER][hidden.pk] = dict(records[CUSTOMER][customer.pk], pk=hidden.pk, company_id=foreign.pk)
            records[CUSTOMER][customer.pk]["agent_id"] = 999999
            return records, edges

        with patch("apps.business.historical_ownership.read_sources", side_effect=old_sources):
            result = self.analyze()
        self.assertNotIn((CUSTOMER, hidden.pk), self.records(result))
        self.assertEqual(result["counts"]["redacted_foreign_records"], 1)
        self.assertEqual(self.records(result)[CUSTOMER, customer.pk]["related_parents"]["agent_id"], ["agents.Agent", None])
        self.assertEqual(self.records(result)[CUSTOMER, customer.pk]["classification"], "CONFLICT")

    def test_pre_guard_conflicts_are_reported_without_disabling_integrity(self):
        owner, _, ledger, customer, original, remainder, invoice = self.history()
        other = TallyCompanyConnection.objects.create(company=self.brand, name="Other Books", external_id=str(OTHER_GUID))
        other_ledger = TallyLedger.objects.create(company=self.brand, connection=other, external_id="other-ledger",
                                                 name="Other fixture ledger")
        independent = Customer.objects.create(company=self.brand, name="Independent")
        run = TallySyncRun.objects.create(company=self.brand, connection=owner, source_snapshot_at=timezone.now())
        snapshot = TallyOutstandingSnapshot.objects.create(company=self.brand, connection=owner, sync_run=run,
                                                          snapshot_at=timezone.now())
        first = CommercialDataset.objects.create(brand=self.brand, name="First", mode="STANDALONE")
        second = CommercialDataset.objects.create(brand=self.brand, name="Second", mode="STANDALONE")

        def old_sources(brand_id):
            rows, edges = read_sources(brand_id)
            rows[LEDGER][other_ledger.pk]["customer_id"] = customer.pk
            rows[INVOICE][invoice.pk]["approved_tally_snapshot"]["tally_company_guid"] = str(OTHER_GUID)
            rows[ORDER][original.pk].update(split_from_id=remainder.pk, dataset_id=first.pk)
            rows[ORDER][remainder.pk]["dataset_id"] = second.pk
            rows[RUN][run.pk]["connection_id"] = other.pk
            return rows, edges

        with patch("apps.business.historical_ownership.read_sources", side_effect=old_sources):
            manifest = self.analyze()
        records = self.records(manifest)
        component_id = records[CUSTOMER, customer.pk]["component_id"]
        component = next(row for row in manifest["components"] if row["id"] == component_id)
        for code in ("SPLIT_CYCLE", "CONFLICTING_ACCOUNTING_IDENTITY", "CONFLICTING_EXISTING_DATASETS"):
            self.assertIn(code, component["reason_codes"])
        self.assertEqual(records["tally.TallyOutstandingSnapshot", snapshot.pk]["classification"], "CONFLICT")
        self.assertNotEqual(component_id, records[CUSTOMER, independent.pk]["component_id"])
        self.assertEqual(Order.objects.get(pk=original.pk).split_from_id, None)

    def test_preservation_and_stale_manifest_dimensions(self):
        accounting, _, _, customer, original, remainder, invoice = self.history()
        item = Item.objects.create(brand=self.brand, name="Inventory fixture", price=10, type="gents")
        variant = ItemVariant.objects.create(item=item)
        size = ItemVariantSize.objects.create(item_variant=variant, size="S", stock=13)
        before = self.analyze()
        self.assertFalse(self.validate(before)["stale"])
        ItemVariantSize.objects.filter(pk=size.pk).update(stock=12)
        changed = self.validate(before)
        self.assertFalse(changed["stale"])
        self.assertTrue(changed["preservation_changed"])
        Order.objects.filter(pk=remainder.pk).update(split_from=None)
        self.assertIn([ORDER, remainder.pk], self.validate(before)["changed"])
        extra = Customer.objects.create(company=self.brand, name="Added synthetic record")
        self.assertIn([CUSTOMER, extra.pk], self.validate(before)["added"])
        self.observe(accounting, OTHER_GUID)
        self.assertIn("CONNECTION_HISTORY_CHANGED", self.validate(before)["reason_codes"])
        advance_workspace_revision(tenant=self.brand, expected_revision=0)
        self.assertIn("WORKSPACE_REVISION_CHANGED", self.validate(before)["reason_codes"])
        self.assertEqual(DispatchInvoice.objects.get(pk=invoice.pk).approved_tally_snapshot, invoice.approved_tally_snapshot)

    def test_stale_manifest_reports_missing_record_and_changed_frozen_payload(self):
        _, _, _, customer, _, _, invoice = self.history()
        removable = Customer.objects.create(company=self.brand, name="Synthetic missing-record fixture")
        before = self.analyze()

        def changed_sources(brand_id):
            rows, edges = read_sources(brand_id)
            del rows[CUSTOMER][removable.pk]
            rows[INVOICE][invoice.pk]["approved_tally_snapshot"]["historical_check"] = "changed fixture"
            return rows, edges

        with patch("apps.business.historical_ownership.read_sources", side_effect=changed_sources):
            stale = self.validate(before)
        self.assertTrue(stale["stale"])
        self.assertTrue(stale["preservation_changed"])
        self.assertIn([CUSTOMER, removable.pk], stale["removed"])
        self.assertIn([INVOICE, invoice.pk], stale["changed"])
        self.assertTrue(Customer.objects.filter(pk=removable.pk).exists())
        self.assertEqual(DispatchInvoice.objects.get(pk=invoice.pk).approved_tally_snapshot, invoice.approved_tally_snapshot)

    def test_invoice_financial_drift_invalidates_preservation_only(self):
        _, _, _, _, _, _, invoice = self.history()
        before = self.analyze()
        DispatchInvoice.objects.filter(pk=invoice.pk).update(total=19)
        comparison = self.validate(before)
        self.assertFalse(comparison["stale"])
        self.assertTrue(comparison["preservation_changed"])
        self.assertIn("PRESERVATION_CHECKPOINT_CHANGED", comparison["reason_codes"])

    def test_readiness_distinguishes_financial_history_and_open_work(self):
        accounting, _, ledger, customer, original, remainder, invoice = self.history()
        Order.objects.filter(pk=remainder.pk).update(status="PENDING")
        item = Item.objects.create(brand=self.brand, name="Fixture", price=4, type="gents")
        OrderItem.objects.create(order=remainder, item=item, quantity=4, packed_quantity=2)
        draft = Order.objects.create(customer=customer)
        DispatchInvoice.objects.create(
            original_order=draft, dispatch_order=draft, customer=customer, invoice_number="UNAPPROVED-SYNTHETIC",
            dispatched_at=timezone.now(), sequence=1,
        )
        TallyInvoiceSyncJob.objects.create(company=self.brand, connection=accounting, customer=customer,
                                          order=original, invoice=invoice, ledger=ledger, invoice_number="SYNTHETIC",
                                          idempotency_key="new-fixture", status="NEEDS_REVIEW", voucher_state="OPTIONAL_PENDING")
        run = TallySyncRun.objects.create(company=self.brand, connection=accounting, source_snapshot_at=timezone.now())
        snapshot = TallyOutstandingSnapshot.objects.create(company=self.brand, connection=accounting, sync_run=run,
                                                          snapshot_at=timezone.now())
        balance = TallyCustomerOutstanding.objects.create(
            snapshot=snapshot, ledger=ledger, company=self.brand, signed_balance=12, last_synced_at=timezone.now(),
        )
        TallyVoucher.objects.create(company=self.brand, connection=accounting, external_id="fixture-voucher", raw_xml="PRIVATE_XML")
        report = self.analyze()
        switch = {row["code"] for row in report["readiness"]["company_switch"]}
        for code in ("DRAFT_ORDER", "PARTIALLY_DISPATCHED_ORDER", "PARTIALLY_PACKED_ORDER", "UNAPPROVED_INVOICE",
                     "UNKNOWN_VOUCHER_OUTCOME", "OPTIONAL_VOUCHER_REVIEW", "ACTIVE_MASTER_SYNC"):
            self.assertIn(code, switch)
        self.assertIn({"code": "OUTSTANDING_BALANCE_RECORD", "record": ["tally.TallyCustomerOutstanding", balance.pk]},
                      report["readiness"]["informational"])
        self.assertNotIn("OUTSTANDING_BALANCE_RECORD", switch)
        self.assertNotIn("PRIVATE_XML", json.dumps(report))

    @skipUnless(connection.vendor == "postgresql", "requires PostgreSQL read-only isolation")
    def test_postgresql_snapshot_is_read_only_and_consistent(self):
        def concurrent_insert():
            close_old_connections()
            try:
                return Customer.objects.create(company=self.brand, name="Concurrent synthetic customer").pk
            finally:
                close_old_connections()

        def inspect_snapshot(brand_id):
            with connection.cursor() as cursor:
                cursor.execute("SELECT current_setting('transaction_read_only'), current_setting('transaction_isolation')")
                self.assertEqual(cursor.fetchone(), ("on", "repeatable read"))
            with ThreadPoolExecutor(max_workers=1) as pool:
                self.new_customer_id = pool.submit(concurrent_insert).result(timeout=10)
            return read_sources(brand_id)

        with CaptureQueriesContext(connection) as trace:
            with patch("apps.business.historical_ownership.read_sources", side_effect=inspect_snapshot):
                before = self.analyze()
        unexpected = [q["sql"].split()[0] for q in trace if not (
            q["sql"].split()[0].upper() in {"BEGIN", "SET", "SELECT", "COMMIT"}
            or (q["sql"].startswith("DECLARE ") and " FOR SELECT " in q["sql"])
        )]
        self.assertEqual(unexpected, [])
        self.assertNotIn((CUSTOMER, self.new_customer_id), self.records(before))
        self.assertIn([CUSTOMER, self.new_customer_id], self.validate(before)["added"])

    @skipUnless(connection.vendor == "postgresql", "requires PostgreSQL performance sampling")
    def test_large_fixture_uses_bounded_queries(self):
        with CaptureQueriesContext(connection) as small_trace:
            self.analyze()
        customers = Customer.objects.bulk_create(
            [Customer(company=self.brand, name=f"Synthetic {index}") for index in range(1000)], batch_size=250,
        )
        Order.objects.bulk_create(
            [Order(customer=customer, status="DISPATCHED") for customer in customers for _ in range(2)], batch_size=250,
        )
        started = perf_counter()
        with CaptureQueriesContext(connection) as trace:
            manifest = self.analyze()
        elapsed = perf_counter() - started
        self.assertEqual(manifest["counts"]["by_model"], {CUSTOMER: 1000, ORDER: 2000})
        self.assertEqual(len(small_trace), len(trace))
        self.assertLess(len(trace), 65)
        print(f"PHASE2A_SCALE records=3000 queries={len(trace)} elapsed_seconds={elapsed:.3f}")
