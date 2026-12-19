import json
from unittest import skipUnless
from uuid import UUID

from django.contrib.auth import get_user_model
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from . import test_dataset_migration as phase_one_a


PREVIOUS = {
    "business": phase_one_a.DATASETS,
    "customers": ("customers", "0012_alter_customer_gst_registration_type"),
    "orders": ("orders", "0023_dispatchinvoice_approved_tally_snapshot"),
    "tally": ("tally", "0039_gst_integrity_schema"),
}
ROOTS = {
    "customers": ("Customer",),
    "orders": ("Order", "DispatchInvoice"),
    "tally": ("TallyCompanyConnection",),
}


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL and actual migration replay")
class CommercialRelationshipMigrationTests(TransactionTestCase):
    migrate_and_state = phase_one_a.CommercialDatasetMigrationTests.migrate_and_state
    preserved_rows = phase_one_a.CommercialDatasetMigrationTests.preserved_rows
    preservation_manifest = phase_one_a.CommercialDatasetMigrationTests.preservation_manifest

    def snapshot(self, apps):
        rows = self.preserved_rows(apps)
        for app, model in (("business", "CommercialDataset"), ("orders", "OrderLog")):
            historical = apps.get_model(app, model)
            rows[f"{app}.{model}"] = phase_one_a.legacy_rows(self, historical,
                (field.attname for field in historical._meta.concrete_fields))
        return rows

    def test_phase_one_b_adds_empty_relationships_and_reverses_without_business_changes(self):
        targets = MigrationExecutor(connection).loader.graph.leaf_nodes()
        previous = [PREVIOUS.get(app, (app, name)) for app, name in targets]
        try:
            old_apps = self.migrate_and_state(previous)
            admin_id, customer_id, order_id, ambiguous_id = (
                phase_one_a.CommercialDatasetMigrationTests.seed_previous_schema(old_apps)
            )
            old_connection = old_apps.get_model("tally", "TallyCompanyConnection").objects.get()
            now = timezone.now()
            old_datasets = old_apps.get_model("business", "CommercialDataset")
            primary_guid = UUID("8c4aa99d-a1d6-4e5c-bd0b-34373033c905")
            secondary_guid = UUID("93842caf-c8aa-47d2-8632-426744b50546")
            old_connection.external_id = str(primary_guid)
            old_connection.save(update_fields=["external_id"])
            old_connection._meta.model.objects.create(
                company_id=old_connection.company_id, external_id=str(secondary_guid), status="DISABLED",
            )
            for guid in (primary_guid, secondary_guid):
                old_datasets.objects.create(
                    brand_id=old_connection.company_id, name="Accounting company", mode="TALLY",
                    verified_tally_company_guid=guid, tally_identity_verified_at=now,
                )
            original = old_apps.get_model("orders", "Order").objects.get(pk=order_id)
            old_datasets.objects.create(brand_id=original.customer.company_id, name="Standalone", mode="STANDALONE")
            remainder = original._meta.model.objects.create(
                customer_id=customer_id, agent_id=original.agent_id, created_by_id=admin_id, split_from=original,
                status="PENDING",
            )
            item = original.items.get()
            item._meta.model.objects.create(
                order=remainder, item_id=item.item_id, variant_id=item.variant_id, item_name=item.item_name,
                item_price=item.item_price, quantity=1, packed_quantity=0, stock_reserved=True,
            )
            old_apps.get_model("orders", "OrderLog").objects.create(
                order=original, performed_by_id=admin_id, action="PARTIAL_DISPATCH",
                details={"remaining_order_id": remainder.pk},
            )
            before = self.snapshot(old_apps)
            new_apps = self.migrate_and_state(targets)
            for app, models in ROOTS.items():
                for name in models:
                    model = new_apps.get_model(app, name)
                    for field in model._meta.concrete_fields:
                        if field.name.startswith("dataset"):
                            self.assertFalse(model.objects.filter(**{f"{field.name}__isnull": False}).exists())
            after = self.snapshot(new_apps)
            self.assertEqual(after, before)
            client = APIClient()
            client.force_authenticate(get_user_model().objects.get(pk=admin_id))
            for url in (f"/api/customers/{customer_id}/", f"/api/orders/{order_id}/", f"/api/orders/{remainder.pk}/"):
                self.assertEqual(client.get(url).status_code, 200)
            self.assertEqual(client.get(f"/api/customers/{ambiguous_id}/").status_code, 404)

            rolled_back_apps = self.migrate_and_state(previous)
            rollback = self.snapshot(rolled_back_apps)
            self.assertEqual(rollback, before)
            with connection.cursor() as cursor:
                for app, models in ROOTS.items():
                    for name in models:
                        model = rolled_back_apps.get_model(app, name)
                        columns = connection.introspection.get_table_description(cursor, model._meta.db_table)
                        self.assertFalse(any(column.name.startswith("dataset") for column in columns))

            def manifest(rows):
                return {
                    **self.preservation_manifest(rows),
                    "connection_ids": [row["id"] for row in rows["tally.TallyCompanyConnection"]],
                    "job_states": {
                        table: {row["id"]: row["status"] for row in rows[table]}
                        for table in ("tally.TallySyncRun", "tally.TallyInvoiceSyncJob", "tally.TallyLedgerSyncJob")
                    },
                    "dataset_states": {row["id"]: row["status"] for row in rows["business.CommercialDataset"]},
                    "order_pairs": {row["id"]: row["split_from_id"] for row in rows["orders.Order"]},
                }

            print("PHASE1B_REHEARSAL " + json.dumps({
                "before": manifest(before), "after": manifest(after), "rollback": manifest(rollback),
            }, sort_keys=True))
        finally:
            self.migrate_and_state(targets)
