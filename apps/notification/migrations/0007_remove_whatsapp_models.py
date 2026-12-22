from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("notification", "0006_whatsappconfiguration_whatsappdelivery"),
    ]

    operations = [
        migrations.DeleteModel(name="WhatsAppDelivery"),
        migrations.DeleteModel(name="WhatsAppConfiguration"),
    ]
