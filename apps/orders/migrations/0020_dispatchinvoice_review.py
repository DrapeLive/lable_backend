from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0019_dispatchinvoice"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="dispatchinvoice",
            name="review_status",
            field=models.CharField(
                choices=[
                    ("AWAITING_REVIEW", "Awaiting review"),
                    ("APPROVED", "Approved"),
                    ("REJECTED", "Rejected"),
                    ("NEEDS_CORRECTION", "Needs correction"),
                ],
                default="AWAITING_REVIEW",
                max_length=24,
            ),
        ),
        migrations.AddField(
            model_name="dispatchinvoice",
            name="approved_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="dispatchinvoice",
            name="approved_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="approved_dispatch_invoices",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
    ]
