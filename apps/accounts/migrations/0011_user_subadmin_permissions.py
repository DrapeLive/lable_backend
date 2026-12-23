from django.db import migrations, models

from apps.accounts.staff_access import empty_permissions


def backfill_existing_sub_admins(apps, schema_editor):
    """Existing staff keep the broad access they had before restrictions."""

    User = apps.get_model("accounts", "User")
    permissions = {
        "customers": {"view": True, "create": True, "edit": True, "delete": True},
        "agents": {"view": True, "create": True, "edit": True, "delete": True},
        "stock": {"view": True, "create": True, "edit": True, "delete": True},
        "orders": {"view": True, "create": True, "edit": True, "delete": True},
    }
    User.objects.using(schema_editor.connection.alias).filter(
        role="SUB_ADMIN"
    ).update(subadmin_permissions=permissions)


class Migration(migrations.Migration):
    dependencies = [("accounts", "0010_account_recovery")]

    operations = [
        migrations.AddField(
            model_name="user",
            name="subadmin_permissions",
            field=models.JSONField(blank=True, default=empty_permissions),
        ),
        migrations.RunPython(backfill_existing_sub_admins, migrations.RunPython.noop),
    ]
