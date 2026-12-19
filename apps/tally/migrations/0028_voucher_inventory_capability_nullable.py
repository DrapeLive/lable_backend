from django.db import migrations, models


def clear_unknown_inventory_flag(apps, schema_editor):
    TallyVoucherType = apps.get_model("tally", "TallyVoucherType")
    TallyVoucherType.objects.filter(is_inventory_voucher=False).update(
        is_inventory_voucher=None
    )


def restore_unknown_inventory_flag(apps, schema_editor):
    TallyVoucherType = apps.get_model("tally", "TallyVoucherType")
    TallyVoucherType.objects.filter(is_inventory_voucher__isnull=True).update(
        is_inventory_voucher=False
    )


class Migration(migrations.Migration):
    dependencies = [("tally", "0027_tallyinvoicesyncjob_reconciliation_only")]
    operations = [
        migrations.AlterField(
            model_name="tallyvouchertype",
            name="is_inventory_voucher",
            field=models.BooleanField(null=True, blank=True, default=None),
        ),
        migrations.RunPython(
            clear_unknown_inventory_flag, restore_unknown_inventory_flag
        ),
    ]
