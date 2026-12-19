from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tally", "0026_tallycompanyconnection_accounting_config_state_and_more")]
    operations = [
        migrations.AddField(
            model_name="tallyinvoicesyncjob",
            name="reconciliation_only",
            field=models.BooleanField(default=False),
        ),
    ]
