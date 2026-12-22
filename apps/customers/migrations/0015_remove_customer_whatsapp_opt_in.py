from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("customers", "0014_customer_whatsapp_opt_in"),
        ("notification", "0007_remove_whatsapp_models"),
    ]

    operations = [
        migrations.RemoveField(model_name="customer", name="whatsapp_opt_in"),
    ]
