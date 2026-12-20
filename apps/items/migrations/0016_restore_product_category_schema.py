from django.db import migrations
from django.db.migrations.state import ProjectState


def ensure_category_schema(apps, schema_editor):
    # The replacement migration keeps both objects in Django's state. The
    # original 0015 may already have removed them from the physical database.
    item = apps.get_model("items", "Item")
    category = apps.get_model("items", "ItemCategory")
    connection = schema_editor.connection
    with connection.cursor() as cursor:
        columns = connection.introspection.get_table_description(cursor, item._meta.db_table)
        tables = connection.introspection.table_names(cursor)

    field = item._meta.get_field("category")
    if field.column not in {column.name for column in columns}:
        without_category = ProjectState.from_apps(apps)
        without_category.remove_field("items", "item", "category")
        schema_editor.add_field(without_category.apps.get_model("items", "Item"), field)
    if category._meta.db_table not in tables:
        schema_editor.create_model(category)


class Migration(migrations.Migration):
    dependencies = [("items", "0015_preserve_product_categories")]

    operations = [migrations.RunPython(ensure_category_schema, migrations.RunPython.noop)]
