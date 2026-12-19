from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("sync", "0003_workspace_provenance")]

    operations = [
        migrations.CreateModel(
            name="PendingPublicationChanges",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("company_id", models.PositiveBigIntegerField(db_index=True)),
                ("entries", models.JSONField()),
            ],
        ),
    ]
