from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [("items", "0016_restore_product_category_schema")]

    operations = [
        migrations.AddField(
            model_name="itemcategory",
            name="size_chart",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name="categories", to="items.itemtype",
            ),
        ),
    ]
