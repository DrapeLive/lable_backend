from django.db import migrations
from django.utils import timezone


def seed_plans(apps, schema_editor):
    database = schema_editor.connection.alias
    Brand = apps.get_model("business", "Brand")
    Plan = apps.get_model("business", "SubscriptionPlan")
    Subscription = apps.get_model("business", "CompanySubscription")
    limits = ("agents", "customers", "sub_admins", "items", "orders")
    for code, values in (
        ("free", (1, 25, 0, 50, 50)),
        ("gold", (10, 1000, 3, 1000, 1000)),
        ("diamond", (None, None, None, None, None)),
    ):
        Plan.objects.using(database).get_or_create(
            code=code, defaults={**dict(zip(limits, values)), "tally": code != "free", "whatsapp": code != "free"},
        )
    Subscription.objects.using(database).bulk_create([
        Subscription(brand_id=brand_id, plan_id="diamond", starts_at=timezone.now())
        for brand_id in Brand.objects.using(database).values_list("id", flat=True).iterator()
    ], ignore_conflicts=True)


class Migration(migrations.Migration):
    dependencies = [("business", "0011_subscriptionplan_platformaudit_and_more")]
    operations = [migrations.RunPython(seed_plans, migrations.RunPython.noop)]
