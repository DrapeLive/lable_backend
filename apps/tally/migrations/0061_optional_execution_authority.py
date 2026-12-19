from importlib import import_module

from django.db import migrations

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL
allocation = import_module("apps.tally.migrations.0060_invoice_stock_allocation_authority")

FORWARD = allocation.FORWARD.replace("invoice_allocation", "optional_execution").replace(
    "INVOICE_STOCK_ALLOCATION_REVIEW", "OPTIONAL_EXECUTION_REVIEW",
).replace("invoice stock allocation reviews", "Optional execution decisions")
REVERSE = allocation.REVERSE.replace("invoice_allocation", "optional_execution").replace(
    "INVOICE_STOCK_ALLOCATION_REVIEW", "OPTIONAL_EXECUTION_REVIEW",
).replace("invoice stock allocation reviews", "Optional execution decisions")


class Migration(migrations.Migration):
    dependencies = [("tally", "0060_invoice_stock_allocation_authority")]
    operations = [PostgresSQL(FORWARD, REVERSE)]
