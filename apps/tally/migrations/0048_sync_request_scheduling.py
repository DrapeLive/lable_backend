from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def preserve_issued_leases(apps, schema_editor):
    request = apps.get_model("tally", "TallySyncRequest")
    if request.objects.using(schema_editor.connection.alias).exclude(scheduling={}).exists():
        raise IrreversibleError("A downgrade would discard scheduling authority and retained lease evidence.")


class Migration(migrations.Migration):
    dependencies = [("tally", "0047_voucher_capture_versions")]
    operations = [
        migrations.AddField("tallysyncrequest", "scheduling", models.JSONField(default=dict, blank=True, editable=False)),
        migrations.RunPython(migrations.RunPython.noop, preserve_issued_leases),
    ]
