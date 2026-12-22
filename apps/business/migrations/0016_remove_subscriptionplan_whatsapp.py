from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("business", "0015_order_notification_admin"),
        ("notification", "0007_remove_whatsapp_models"),
    ]

    operations = [
        migrations.RemoveField(model_name="subscriptionplan", name="whatsapp"),
    ]
