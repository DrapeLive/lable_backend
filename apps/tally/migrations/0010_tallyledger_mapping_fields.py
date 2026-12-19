from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("tally", "0009_rename_tally_manag_company_8cb1f8_idx_tally_tally_company_8a2975_idx_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="tallyledger",
            name="mapping_method",
            field=models.CharField(
                blank=True,
                choices=[("GSTIN_AUTO", "GSTIN auto"), ("MANUAL", "Manual")],
                default="",
                max_length=12,
            ),
        ),
        migrations.AddField(
            model_name="tallyledger",
            name="mapping_status",
            field=models.CharField(
                choices=[
                    ("UNMATCHED", "Unmatched"),
                    ("AUTO_LINKED", "Auto linked"),
                    ("MANUAL_LINKED", "Manual linked"),
                    ("AMBIGUOUS", "Ambiguous"),
                    ("CONFLICT", "Conflict"),
                ],
                default="UNMATCHED",
                max_length=20,
            ),
        ),
        migrations.AddField(
            model_name="tallyledger",
            name="matched_gstin",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
    ]
