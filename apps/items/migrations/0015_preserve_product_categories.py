from importlib import import_module

from django.db import migrations


def convert_tally_mappings(apps, schema_editor):
    # An earlier release switched Tally to chart keys. Apply that part of the
    # cutover to older installations while retaining their catalogue labels.
    original = import_module(".0015_size_charts_replace_categories", __package__)
    try:
        original.migrate_tally_references(apps, schema_editor)
    except RuntimeError as error:
        message = str(error).replace("before dropping product categories", "before switching Tally to Size Charts")
        raise RuntimeError(message) from None


class Migration(migrations.Migration):
    replaces = [("items", "0015_size_charts_replace_categories")]
    dependencies = [("items", "0014_prepare_category_retirement")]

    operations = [migrations.RunPython(convert_tally_mappings, migrations.RunPython.noop)]
