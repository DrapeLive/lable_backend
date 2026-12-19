from decimal import Decimal
from unittest import skipUnless

from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL financial schema rehearsal")
class FinancialCaptureMigrationTests(TransactionTestCase):
    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def test_populated_upgrade_preserves_legacy_amounts_and_reverse_requires_known_amounts(self):
        leaves = MigrationExecutor(connection).loader.graph.leaf_nodes()
        shared = [(app, name) for app, name in leaves if app not in {"business", "tally"}]
        # The successor dataset migration depends on a later Tally migration.
        shared.append(("business", "0009_brand_commercial_pause"))
        targets = [*shared, ("tally", "0046_financial_capture_provenance")]
        previous = [*shared, ("tally", "0045_lifecycle_authority")]
        try:
            old = self.migrate(previous)
            model = lambda name: old.get_model("tally", name)
            brand = old.get_model("business", "Brand").objects.create(name="Synthetic finance migration")
            technical = model("TallyCompanyConnection").objects.create(company=brand, external_id="migration-fixture")
            now = timezone.now()
            run = model("TallySyncRun").objects.create(company=brand, connection=technical, source_snapshot_at=now, status="COMPLETED")
            snapshot = model("TallyOutstandingSnapshot").objects.create(company=brand, connection=technical,
                sync_run=run, snapshot_at=now, status="COMPLETE", currency="INR", total_receivable=Decimal("75000.00"))
            ledger = model("TallyLedger").objects.create(company=brand, connection=technical,
                external_id="historical-ledger", name="Historical ledger", opening_balance=Decimal("125.50"))
            legacy = model("TallyCustomerOutstanding").objects.create(company=brand, ledger=ledger, snapshot=snapshot,
                signed_balance=Decimal("-15.60"), currency="USD", last_synced_at=now)
            new = self.migrate(targets)
            balance_model = new.get_model("tally", "TallyCustomerOutstanding")
            row = balance_model.objects.get(pk=legacy.pk)
            self.assertEqual((row.currency, row.signed_balance), ("USD", Decimal("-15.60")))
            self.assertEqual(row.ledger.opening_balance, Decimal("125.50"))
            self.assertEqual(row.snapshot.total_receivable, Decimal("75000.00"))
            self.assertIsNone(row.customer_id)
            self.assertFalse(row.snapshot.reconciliation.get("verified"))

            newer_ledger = new.get_model("tally", "TallyLedger").objects.create(
                company_id=brand.pk, connection_id=technical.pk, external_id="new-ledger", name="Incomplete ledger")
            unavailable = balance_model.objects.create(company_id=brand.pk, ledger=newer_ledger, snapshot_id=snapshot.pk,
                last_synced_at=now)
            self.assertIsNone(unavailable.signed_balance)
            self.assertEqual(unavailable.currency, "")
            with self.assertRaisesMessage(IrreversibleError, "unavailable financial amounts"):
                self.migrate(previous)
            self.assertTrue(balance_model.objects.filter(pk=unavailable.pk, signed_balance__isnull=True).exists())
            unavailable.delete()
            newer_ledger.delete()
            balance_model.objects.filter(pk=legacy.pk).update(source_evidence={"balance_type": "CREDIT"})
            with self.assertRaisesMessage(IrreversibleError, "capture provenance"):
                self.migrate(previous)
            self.assertEqual(balance_model.objects.get(pk=legacy.pk).source_evidence, {"balance_type": "CREDIT"})
            balance_model.objects.filter(pk=legacy.pk).update(source_evidence={})
            rollback = self.migrate(previous)
            restored = rollback.get_model("tally", "TallyCustomerOutstanding").objects.get(pk=legacy.pk)
            self.assertEqual((restored.currency, restored.signed_balance), ("USD", Decimal("-15.60")))
        finally:
            self.migrate(leaves)
