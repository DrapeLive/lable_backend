from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("customers", "0010_customer_company_customer_deleted_reason_and_more"),
    ]

    operations = [
        migrations.AddField(
            model_name="customer",
            name="state",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.AddField(
            model_name="customer",
            name="state_code",
            field=models.CharField(blank=True, default="", max_length=8),
        ),
        migrations.AddField(
            model_name="customer",
            name="country",
            field=models.CharField(blank=True, default="IN", max_length=8),
        ),
        migrations.AddField(
            model_name="customer",
            name="gst_registration_type",
            field=models.CharField(
                blank=True,
                default="",
                max_length=32,
                choices=[
                    ("REGULAR", "Regular"),
                    ("COMPOSITION", "Composition"),
                    ("UNREGISTERED", "Unregistered"),
                    ("COMPOSITION_UNREGISTERED", "Composition (unregistered)"),
                    ("OTHER", "Other"),
                ],
            ),
        ),
        migrations.AddField(
            model_name="customer",
            name="pan",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
        migrations.AddField(
            model_name="customer",
            name="pincode",
            field=models.CharField(blank=True, default="", max_length=20),
        ),
        migrations.AddField(
            model_name="customer",
            name="place_of_supply",
            field=models.CharField(blank=True, default="", max_length=100),
        ),
        migrations.AddField(
            model_name="customer",
            name="place_of_supply_code",
            field=models.CharField(blank=True, default="", max_length=8),
        ),
        migrations.AddField(
            model_name="customer",
            name="supply_classification",
            field=models.CharField(
                blank=True,
                default="",
                max_length=24,
                choices=[
                    ("DOMESTIC", "Domestic"),
                    ("EXPORT", "Export"),
                    ("SEZ", "SEZ"),
                    ("OTHER", "Other"),
                ],
            ),
        ),
        migrations.AddField(
            model_name="customer",
            name="gst_treatment",
            field=models.CharField(
                blank=True,
                default="",
                max_length=24,
                choices=[
                    ("TAXABLE", "Taxable"),
                    ("UNREGISTERED", "Unregistered"),
                    ("EXEMPT", "Exempt"),
                    ("NIL", "Nil-rated"),
                    ("COMPOSITION", "Composition"),
                ],
            ),
        ),
    ]