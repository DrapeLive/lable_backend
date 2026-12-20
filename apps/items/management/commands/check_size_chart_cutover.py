from importlib import import_module

from django.core.management.base import BaseCommand, CommandError
from django.db import connections
from django.db.migrations.loader import MigrationLoader


class Command(BaseCommand):
    help = "Check whether legacy Tally mappings can be converted to Size Charts. Makes no changes."

    def add_arguments(self, parser):
        parser.add_argument("--database", default="default")

    def handle(self, *args, **options):
        connection = connections[options["database"]]
        loader = MigrationLoader(connection)
        if ("items", "0015_size_charts_replace_categories") in loader.applied_migrations:
            self.stdout.write("The Tally Size Chart mapping migration has already run.")
            return
        if ("items", "0014_prepare_category_retirement") not in loader.applied_migrations:
            raise CommandError("Apply items migration 0014 before running the cutover check.")
        migration = import_module("apps.items.migrations.0015_size_charts_replace_categories")
        historical = loader.project_state(migration.Migration.dependencies).apps
        try:
            configs, rules = migration.tally_chart_updates(historical, connection.alias)
        except RuntimeError as error:
            raise CommandError(str(error).replace("before dropping product categories", "before switching Tally to Size Charts")) from error
        self.stdout.write(f"{len(configs)} stock mappings and {len(rules)} rules can be converted.")
