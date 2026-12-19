from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tally", "0013_tallyinvoicesyncjob_invoice"),
    ]

    operations = [
        migrations.AddField(
            model_name="tallycompanyconnection",
            name="auto_invoice_sync_enabled",
            field=models.BooleanField(default=False),
        ),
    ]
