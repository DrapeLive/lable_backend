from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tally", "0014_tallycompanyconnection_auto_invoice_sync"),
    ]

    operations = [
        migrations.AddField(
            model_name="tallycompanyconnection",
            name="accounting_config",
            field=models.JSONField(blank=True, default=dict),
        ),
    ]
