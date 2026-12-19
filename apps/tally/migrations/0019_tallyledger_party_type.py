from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("tally", "0018_remove_tallystockmasterconfiguration_uniq_active_stock_config_connection_item_and_more")]

    operations = [
        migrations.AddField(
            model_name="tallyledger",
            name="party_type",
            field=models.CharField(max_length=10, default="OTHER", db_index=True,
                choices=[("CUSTOMER", "Customer"), ("SUPPLIER", "Supplier"), ("OTHER", "Other")]),
        ),
    ]
