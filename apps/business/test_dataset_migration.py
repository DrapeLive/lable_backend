import hashlib
import json
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient


PRE_DATASETS = ("business", "0003_brand_deactivated_at_brand_is_active")
DATASETS = ("business", "0004_commercialdataset")
PRESERVED = {
    "business": ("Brand",),
    "accounts": ("User",),
    "agents": ("Agent", "AgentItem"),
    "customers": ("Customer",),
    "items": ("Item", "ItemVariant", "ItemVariantSize", "ItemCategory"),
    "orders": ("Order", "OrderItem", "DispatchInvoice", "DispatchInvoiceAudit"),
    "tally": (
        "TallyCompanyConnection", "TallyLedgerGroup", "TallyLedger",
        "TallySyncRun", "TallyInvoiceSyncJob", "TallyLedgerSyncJob",
    ),
}


def _digest(value):
    data = json.dumps(value, cls=DjangoJSONEncoder, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def legacy_rows(test, model, fields):
    columns = list(fields)
    for review in ("successor_review_id", "tally_successor_review_id"):
        if review in columns:
            # The migration adds an empty link to existing records.
            test.assertFalse(model.objects.filter(**{f"{review}__isnull": False}).exists())
            columns.remove(review)
    return list(model.objects.order_by("pk").values(*columns))


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL and actual migration replay")
class CommercialDatasetMigrationTests(TransactionTestCase):
    def migrate_and_state(self, targets):
        executor = MigrationExecutor(connection)
        executor.migrate(targets)
        return executor.loader.project_state(targets).apps

    @staticmethod
    def seed_previous_schema(apps):
        def create(app, model, **fields):
            return apps.get_model(app, model).objects.create(**fields)

        now = timezone.now()
        standalone = create("business", "Brand", name="Synthetic standalone")
        integrated = create("business", "Brand", name="Synthetic accounting")
        tally = create("tally", "TallyCompanyConnection", company=integrated, external_id="Legacy alias",
                       status="CONNECTED", accounting_config={"fixture": "configuration"})
        group = create("tally", "TallyLedgerGroup", company=integrated, connection=tally,
                       external_id="fixture-group", name="Synthetic debtors")
        ledger = create("tally", "TallyLedger", company=integrated, connection=tally, parent_group=group,
                        external_id="fixture-ledger", name="Synthetic ledger", is_customer=True)
        create("tally", "TallySyncRun", company=integrated, connection=tally,
               status="COMPLETED", source_snapshot_at=now, completed_at=now)
        category = create("items", "ItemCategory", name="Synthetic textiles")
        creates = {}
        for number, tenant in enumerate((standalone, integrated), 1):
            admin = create("accounts", "User", brand=tenant, username=f"fixture-admin-{number}", role="ADMIN",
                           email=f"admin-{number}@example.test")
            agent_user = create("accounts", "User", brand=tenant, username=f"fixture-agent-{number}", role="AGENT",
                                email=f"agent-{number}@example.test")
            agent = create("agents", "Agent", user=agent_user, contact="1234567890")
            customer = create(
                "customers", "Customer", name=f"Synthetic customer {number}", company=tenant, agent=agent,
                source="TALLY" if number == 2 else "LEGACY", tally_ledger=ledger if number == 2 else None,
            )
            item = create("items", "Item", brand=tenant, name=f"Synthetic item {number}",
                          category=category.name, fabric="Cotton", type="gents", price="25.00")
            variant = create("items", "ItemVariant", item=item, image=f"items/{item.pk}/fixture.png")
            create("items", "ItemVariantSize", item_variant=variant, size="S", stock=number * 13)
            create("agents", "AgentItem", agent=agent, variant=variant)
            order = create("orders", "Order", customer=customer, agent=agent, created_by=admin,
                           status="DISPATCHED", dispatched_at=now, reservation_snapshot=[{"quantity": number}])
            create("orders", "OrderItem", order=order, item=item, variant=variant, quantity=number,
                   packed_quantity=number, item_name=item.name, item_price="25.00")
            invoice = create(
                "orders", "DispatchInvoice", customer=customer, original_order=order, dispatch_order=order,
                invoice_number=f"FIXTURE-PHASE1A-{number}", sequence=1,
                subtotal=25 * number, total=25 * number, dispatched_at=now, approved_at=now, approved_by=admin,
                review_status="APPROVED",
                item_snapshot=[{"quantity": number, "price": "25.00"}],
                approved_tally_snapshot={"fixture": number, "sync_intent": "REGULAR"} if number == 2 else {},
            )
            create("orders", "DispatchInvoiceAudit", invoice=invoice, actor=admin,
                   action="APPROVED", new_status="APPROVED", details={"fixture": number})
            creates[number] = (admin, agent, customer, order, invoice)

        create("customers", "Customer", agent=creates[1][1], name="Owned legacy without direct Brand")
        ambiguous = create("customers", "Customer", name="Unattributed legacy")
        create("orders", "Order", customer=ambiguous, status="PENDING")
        _, _, customer, order, invoice = creates[2]
        create("tally", "TallyInvoiceSyncJob", company=integrated, connection=tally, customer=customer,
               ledger=ledger, order=order, invoice=invoice, invoice_number=invoice.invoice_number,
               idempotency_key="fixture-invoice", status="NEEDS_REVIEW",
               invoice_snapshot=invoice.approved_tally_snapshot)
        create("tally", "TallyLedgerSyncJob", company=integrated, connection=tally, customer=customer,
               ledger=ledger, idempotency_key="fixture-ledger", status="VALIDATION_ONLY")
        return creates[1][0].pk, creates[1][2].pk, creates[1][3].pk, ambiguous.pk

    def preserved_rows(self, apps):
        return {
            f"{app}.{model}": legacy_rows(self, apps.get_model(app, model), [
                field.attname for field in apps.get_model(app, model)._meta.concrete_fields
                if not field.name.startswith("dataset") and field.name not in (
                    "first_managed_at", "workspace_revision", "draft_workspace_revision", "commercial_pause_id", "retired_at",
                )
            ])
            for app, models in PRESERVED.items() for model in models
        }

    def preservation_manifest(self, rows):
        return {
            "counts": {table: len(records) for table, records in rows.items()},
            "customer_ids": [row["id"] for row in rows["customers.Customer"]],
            "order_ids": [row["id"] for row in rows["orders.Order"]],
            "invoice_snapshot_hashes": {
                row["id"]: {
                    field: _digest(row[field]) for field in ("item_snapshot", "approved_tally_snapshot")
                } for row in rows["orders.DispatchInvoice"]
            },
            "stock_by_id": {row["id"]: row["stock"] for row in rows["items.ItemVariantSize"]},
            "row_set_hash": _digest(rows),
        }

    def test_forward_and_reverse_are_additive_to_existing_business_records(self):
        targets = MigrationExecutor(connection).loader.graph.leaf_nodes()
        prior_leaves = {
            "business": PRE_DATASETS,
            "customers": ("customers", "0012_alter_customer_gst_registration_type"),
            "orders": ("orders", "0023_dispatchinvoice_approved_tally_snapshot"),
            "tally": ("tally", "0039_gst_integrity_schema"),
        }
        before_targets = [prior_leaves.get(target[0], target) for target in targets]
        try:
            before_state = self.migrate_and_state(before_targets)
            self.assertNotIn("business_commercialdataset", connection.introspection.table_names())
            admin, customer, order, ambiguous = self.seed_previous_schema(before_state)
            before = self.preserved_rows(before_state)

            after_state = self.migrate_and_state(targets)
            self.assertEqual(after_state.get_model("business", "CommercialDataset").objects.count(), 0)
            after = self.preserved_rows(after_state)
            self.assertEqual(after, before)

            client = APIClient()
            client.force_authenticate(get_user_model().objects.get(pk=admin))
            self.assertEqual(client.get(f"/api/customers/{customer}/").status_code, 200)
            self.assertEqual(client.get(f"/api/orders/{order}/").status_code, 200)
            self.assertEqual(client.get(f"/api/customers/{ambiguous}/").status_code, 404)

            rolled_back_state = self.migrate_and_state(before_targets)
            self.assertNotIn("business_commercialdataset", connection.introspection.table_names())
            rolled_back = self.preserved_rows(rolled_back_state)
            self.assertEqual(rolled_back, before)
            print("PHASE1A_REHEARSAL " + json.dumps({
                "before": self.preservation_manifest(before),
                "after": self.preservation_manifest(after),
                "rollback": self.preservation_manifest(rolled_back),
            }, sort_keys=True))
        finally:
            self.migrate_and_state(targets)
