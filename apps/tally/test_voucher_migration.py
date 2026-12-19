from decimal import Decimal
from unittest import skipUnless

from django.db import connection
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL schema rehearsal")
class VoucherCaptureMigrationTests(TransactionTestCase):
    def migrate(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    def test_legacy_voucher_and_allocation_ids_survive_and_evidence_blocks_reverse(self):
        latest = MigrationExecutor(connection).loader.graph.leaf_nodes()
        earlier = {"business": "0009_brand_commercial_pause", "tally": "0046_financial_capture_provenance"}
        prior = [(app, earlier.get(app, name)) for app, name in latest]
        try:
            old = self.migrate(prior)
            brand = old.get_model("business", "Brand").objects.create(name="Voucher version migration fixture")
            technical = old.get_model("tally", "TallyCompanyConnection").objects.create(company=brand, external_id="Synthetic")
            voucher = old.get_model("tally", "TallyVoucher").objects.create(company=brand, connection=technical, external_id="Retained")
            entry = old.get_model("tally", "TallyVoucherEntry").objects.create(voucher=voucher, amount=Decimal("-31.75"))
            allocation = old.get_model("tally", "TallyVoucherBillAllocation").objects.create(
                entry=entry, amount=Decimal("-31.75"), bill_name="Display only")
            new = self.migrate(latest)
            record = new.get_model("tally", "TallyVoucherBillAllocation").objects.get(pk=allocation.pk)
            self.assertEqual((record.entry_id, record.entry.voucher_id, record.amount), (entry.pk, voucher.pk, Decimal("-31.75")))
            self.assertFalse(new.get_model("tally", "TallyVoucherVersion").objects.exists())
            run = new.get_model("tally", "TallySyncRun").objects.create(company_id=brand.pk, connection_id=technical.pk,
                source_snapshot_at=timezone.now())
            version = new.get_model("tally", "TallyVoucherVersion").objects.create(
                run=run, voucher_id=voucher.pk, external_id="Retained", disposition="LEGACY", evidence={"amount": "-31.75"})
            with self.assertRaisesMessage(IrreversibleError, "retained voucher or bill evidence"):
                self.migrate(prior)
            self.assertEqual(type(version).objects.get(pk=version.pk).evidence, {"amount": "-31.75"})
            version.delete()
            restored = self.migrate(prior)
            self.assertEqual(restored.get_model("tally", "TallyVoucherBillAllocation").objects.get(pk=allocation.pk).entry_id, entry.pk)
        finally:
            self.migrate(latest)
