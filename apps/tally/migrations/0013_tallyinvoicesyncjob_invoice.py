from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("tally", "0012_rename_tally_invoi_company_64d31c_idx_tally_tally_company_8fb5aa_idx_and_more"),
        ("orders", "0019_dispatchinvoice"),
    ]

    operations = [
        migrations.AddField(
            model_name="tallyinvoicesyncjob",
            name="invoice",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.PROTECT,
                related_name="tally_sync_jobs",
                to="orders.dispatchinvoice",
            ),
        ),
    ]
