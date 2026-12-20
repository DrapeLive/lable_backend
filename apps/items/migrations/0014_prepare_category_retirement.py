from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("items", "0013_itemcategory_brand_alter_itemcategory_name_and_more"),
        ("tally", "0066_pin_workspace_activation"),
    ]

    operations = [
        migrations.AlterField(
            model_name="item", name="category",
            field=models.CharField(blank=True, max_length=100, db_default=""),
        ),
    ]
