import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def assign_single_eligible_admins(apps, schema_editor):
    brand = apps.get_model("business", "Brand")
    user = apps.get_model("accounts", "User")
    using = schema_editor.connection.alias
    candidates = (
        user.objects.using(using)
        .filter(brand_id__isnull=False, role="ADMIN", is_active=True, is_superuser=False)
        .exclude(business__in=("gents", "kids"))
        .order_by()
        .values("brand_id")
        .annotate(count=models.Count("pk"), admin_id=models.Min("pk"))
        .filter(count=1)
    )
    for row in candidates.iterator():
        brand.objects.using(using).filter(pk=row["brand_id"], order_notification_admin__isnull=True).update(
            order_notification_admin_id=row["admin_id"],
        )


class Migration(migrations.Migration):
    dependencies = [
        ("business", "0014_subscriptionplan_reference_price_paise_and_more"),
        ("accounts", "0009_platform_admin_roles"),
    ]

    operations = [
        migrations.AddField(
            model_name="brand",
            name="order_notification_admin",
            field=models.ForeignKey(
                blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL,
                related_name="order_notification_companies", to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.RunPython(assign_single_eligible_admins, migrations.RunPython.noop),
    ]
