from django.db import migrations


def update_platform_admins(apps, schema_editor):
    user = apps.get_model("accounts", "User")
    user.objects.using(schema_editor.connection.alias).filter(is_superuser=True).update(role="SUPER_ADMIN")


class Migration(migrations.Migration):
    dependencies = [("accounts", "0008_alter_user_role")]
    operations = [migrations.RunPython(update_platform_admins, migrations.RunPython.noop)]
