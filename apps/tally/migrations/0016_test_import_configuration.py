from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tally", "0015_tallycompanyconnection_accounting_config"),
    ]

    operations = [
        migrations.AddField(
            model_name="tallycompanyconnection",
            name="is_test_company",
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name="tallycompanyconnection",
            name="verified_company_identifier",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="tallycompanyconnection",
            name="test_connector_identifier",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="tallyinvoicesyncjob",
            name="job_type",
            field=models.CharField(
                choices=[("STANDARD", "Standard outbound invoice"), ("TEST_IMPORT", "Controlled test import")],
                default="STANDARD",
                max_length=16,
            ),
        ),
        migrations.AddField(
            model_name="tallyinvoicesyncjob",
            name="test_import_confirmed_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="tallyinvoicesyncjob",
            name="reconciliation_status",
            field=models.CharField(blank=True, default="", max_length=24),
        ),
    ]
