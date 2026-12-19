from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("tally", "0028_voucher_inventory_capability_nullable"),
    ]

    operations = [
        migrations.AddField(
            model_name="tallystockmaster",
            name="opening_balance",
            field=models.DecimalField(blank=True, decimal_places=6, max_digits=18, null=True),
        ),
        migrations.AddField(
            model_name="tallystockmaster",
            name="opening_unit",
            field=models.CharField(blank=True, default="", max_length=50),
        ),
        migrations.AddField(
            model_name="tallystockmaster",
            name="closing_balance",
            field=models.DecimalField(blank=True, decimal_places=6, max_digits=18, null=True),
        ),
        migrations.AddField(
            model_name="tallystockmaster",
            name="closing_unit",
            field=models.CharField(blank=True, default="", max_length=50),
        ),
    ]
