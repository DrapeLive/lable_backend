from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("orders", "0025_draft_workspace_provenance")]

    operations = [
        migrations.AlterField(
            model_name="dispatchinvoice",
            name="dispatch_order",
            field=models.ForeignKey(on_delete=models.PROTECT, related_name="shipment_invoices", to="orders.order"),
        ),
    ]
