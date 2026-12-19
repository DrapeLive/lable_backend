import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tally", "0054_tallycustomersalesledger")]

    operations = [
        migrations.AddField(
            model_name="tallycustomersalesledger",
            name="voucher_type",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to="tally.tallyvouchertype",
            ),
        ),
    ]
