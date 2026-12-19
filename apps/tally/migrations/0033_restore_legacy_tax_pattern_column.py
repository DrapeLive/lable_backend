from django.db import migrations


def restore_legacy_column_if_missing(apps, schema_editor):
    model = apps.get_model("tally", "TallyTaxLedgerRule")
    field = model._meta.get_field("ledger_match_pattern")
    with schema_editor.connection.cursor() as cursor:
        columns = {
            column.name
            for column in schema_editor.connection.introspection.get_table_description(
                cursor, model._meta.db_table
            )
        }
    if field.column not in columns:
        schema_editor.add_field(model, field)


class Migration(migrations.Migration):
    dependencies = [("tally", "0032_tallyinvoicesyncjob_invoice_representation_and_more")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[migrations.RunPython(restore_legacy_column_if_missing)],
            state_operations=[],
        ),
    ]
