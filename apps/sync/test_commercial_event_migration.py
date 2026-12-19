from unittest import skipUnless

from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL migration rehearsal")
class CommercialEventMigrationTests(TransactionTestCase):
    def test_legacy_event_is_unchanged_and_has_no_inferred_scope(self):
        executor = MigrationExecutor(connection)
        latest = executor.loader.graph.leaf_nodes()
        previous = [("sync", "0001_initial") if app == "sync" else (app, name) for app, name in latest]

        def event_model(targets):
            migration = MigrationExecutor(connection)
            migration.migrate(targets)
            return migration.loader.project_state(targets).apps.get_model("sync", "SyncChange")

        try:
            old = event_model(previous)
            old.objects.create(company_id=10, seq=1, entity="order", entity_id="100", action="updated", version=1)
            before = list(old.objects.values())
            current = event_model(latest)
            forward = list(current.objects.values())
            self.assertIsNone(forward[0].pop("commercial_scope"))
            self.assertEqual(forward, before)
            current.objects.filter(seq=1).update(commercial_scope="legacy")
            rollback = event_model(previous)
            self.assertEqual(list(rollback.objects.values()), before)
        finally:
            event_model(latest)
