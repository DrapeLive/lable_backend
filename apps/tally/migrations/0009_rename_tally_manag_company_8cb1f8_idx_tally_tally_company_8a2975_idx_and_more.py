from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("tally", "0008_tallymanagementaudit"),
    ]

    operations = [
        migrations.RenameIndex(
            model_name="tallymanagementaudit",
            new_name="tally_tally_company_8a2975_idx",
            old_name="tally_manag_company_8cb1f8_idx",
        ),
        migrations.RenameIndex(
            model_name="tallymanagementaudit",
            new_name="tally_tally_connect_10114d_idx",
            old_name="tally_manag_connecti_1b6d6c_idx",
        ),
    ]
