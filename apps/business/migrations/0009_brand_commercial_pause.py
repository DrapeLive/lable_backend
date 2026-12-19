from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("business", "0008_workspace_guards")]

    operations = [
        migrations.AddField(
            model_name="brand",
            name="commercial_pause_id",
            field=models.UUIDField(editable=False, null=True),
        ),
    ]
