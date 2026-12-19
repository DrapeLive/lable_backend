import django.db.models.deletion
from django.db import migrations, models
from django.db.migrations.exceptions import IrreversibleError


def preserve_fleet_evidence(apps, schema_editor):
    if apps.get_model("tally", "TallyFleetState").objects.using(schema_editor.connection.alias).exists():
        raise IrreversibleError("A downgrade would discard fleet enrollment and drain evidence.")


class Migration(migrations.Migration):
    dependencies = [("tally", "0048_sync_request_scheduling")]
    operations = [
        migrations.CreateModel(
            name="TallyFleetState",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("workspace_revision", models.PositiveBigIntegerField()),
                ("scope", models.JSONField(editable=False)),
                ("installations", models.JSONField(default=dict, editable=False)),
                ("pause", models.JSONField(default=dict, editable=False)),
                ("connection", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                                 related_name="fleet_states", to="tally.tallycompanyconnection")),
            ],
            options={"constraints": [models.UniqueConstraint(fields=("connection", "workspace_revision"),
                                                               name="unique_fleet_generation")]},
        ),
        migrations.RunPython(migrations.RunPython.noop, preserve_fleet_evidence),
    ]
