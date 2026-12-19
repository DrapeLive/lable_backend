from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("orders", "0026_partial_shipment_invoices"),
    ]

    operations = [
        migrations.CreateModel(
            name="LocalOrderSubmission",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("operation", models.UUIDField()),
                ("workspace", models.CharField(max_length=64)),
                ("payload_digest", models.CharField(max_length=64)),
                ("order_id", models.PositiveBigIntegerField(null=True)),
                ("actor", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to=settings.AUTH_USER_MODEL)),
            ],
            options={"constraints": [
                models.UniqueConstraint(fields=("actor", "operation"), name="unique_local_order_submission"),
            ]},
        ),
    ]
