from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("tally", "0007_tallyledger_address_tallyledger_alias_and_more"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name="TallyManagementAudit",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("action", models.CharField(choices=[("LEDGER_LINKED", "Ledger linked"), ("LEDGER_UNLINKED", "Ledger unlinked"), ("LEDGER_MAPPING_CHANGED", "Ledger mapping changed"), ("GROUP_AGENT_ASSIGNED", "Group agent assigned"), ("GROUP_AGENT_REMOVED", "Group agent removed")], max_length=32)),
                ("details", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("actor", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="tally_management_audits", to=settings.AUTH_USER_MODEL)),
                ("agent", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to="agents.agent")),
                ("company", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="tally_management_audits", to="business.brand")),
                ("connection", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name="management_audits", to="tally.tallycompanyconnection")),
                ("group", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="management_audits", to="tally.tallyledgergroup")),
                ("ledger", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="management_audits", to="tally.tallyledger")),
                ("new_customer", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to="customers.customer")),
                ("old_customer", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="+", to="customers.customer")),
            ],
            options={
                "ordering": ["-created_at"],
                "indexes": [
                    models.Index(fields=["company", "-created_at"], name="tally_manag_company_8cb1f8_idx"),
                    models.Index(fields=["connection", "-created_at"], name="tally_manag_connecti_1b6d6c_idx"),
                ],
            },
        ),
    ]
