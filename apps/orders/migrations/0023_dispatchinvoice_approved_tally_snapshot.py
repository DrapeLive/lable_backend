from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0022_dispatchinvoice_gst_fields")]
    operations = [
        migrations.AddField(
            model_name="dispatchinvoice",
            name="approved_tally_snapshot",
            field=models.JSONField(default=dict, blank=True, editable=False),
        ),
    ]
