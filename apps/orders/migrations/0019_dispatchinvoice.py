from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("orders", "0018_order_split_from"),
    ]

    operations = [
        migrations.CreateModel(
            name="DispatchInvoice",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("invoice_number", models.CharField(max_length=100, unique=True)),
                ("sequence", models.PositiveIntegerField()),
                ("item_snapshot", models.JSONField(default=list)),
                ("subtotal", models.DecimalField(decimal_places=2, default=0, max_digits=18)),
                ("discount", models.DecimalField(decimal_places=2, default=0, max_digits=18)),
                ("tax", models.DecimalField(decimal_places=2, default=0, max_digits=18)),
                ("total", models.DecimalField(decimal_places=2, default=0, max_digits=18)),
                ("dispatched_at", models.DateTimeField()),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("customer", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to="customers.customer")),
                ("dispatch_order", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="dispatch_invoice", to="orders.order")),
                ("original_order", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="dispatch_invoices", to="orders.order")),
            ],
            options={"ordering": ["original_order_id", "sequence"]},
        ),
        migrations.AddConstraint(
            model_name="dispatchinvoice",
            constraint=models.UniqueConstraint(fields=("original_order", "sequence"), name="uniq_dispatch_invoice_order_sequence"),
        ),
    ]
