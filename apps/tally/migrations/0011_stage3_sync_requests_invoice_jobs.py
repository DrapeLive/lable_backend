from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("tally", "0010_tallyledger_mapping_fields"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
        ("orders", "0018_order_split_from"),
    ]

    operations = [
        migrations.CreateModel(
            name="TallySyncRequest",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("status", models.CharField(choices=[("QUEUED", "Queued"), ("CLAIMED", "Claimed"), ("COMPLETED", "Completed"), ("FAILED", "Failed")], default="QUEUED", max_length=16)),
                ("requested_at", models.DateTimeField(auto_now_add=True)),
                ("claimed_at", models.DateTimeField(blank=True, null=True)),
                ("claim_expires_at", models.DateTimeField(blank=True, null=True)),
                ("claimed_by", models.CharField(blank=True, default="", max_length=255)),
                ("completed_at", models.DateTimeField(blank=True, null=True)),
                ("error_message", models.TextField(blank=True, default="")),
                ("company", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="tally_sync_requests", to="business.brand")),
                ("connection", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="sync_requests", to="tally.tallycompanyconnection")),
                ("requested_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
                ("sync_run", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, related_name="requests", to="tally.tallysyncrun")),
            ],
            options={"ordering": ["requested_at"], "indexes": [
                models.Index(fields=["connection", "status", "requested_at"], name="tally_sync__connecti_6e2b9e_idx"),
                models.Index(fields=["claim_expires_at"], name="tally_sync__claim_e5ab3f_idx"),
            ]},
        ),
        migrations.CreateModel(
            name="TallyInvoiceSyncJob",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("invoice_number", models.CharField(max_length=100)),
                ("idempotency_key", models.CharField(max_length=160)),
                ("invoice_snapshot", models.JSONField(default=dict)),
                ("status", models.CharField(choices=[("MAPPING_REQUIRED", "Mapping required"), ("READY", "Ready"), ("QUEUED", "Queued"), ("CLAIMED", "Claimed"), ("PROCESSING", "Processing"), ("VALIDATION_ONLY", "Validation only"), ("SYNCED", "Synced"), ("FAILED", "Failed"), ("NEEDS_REVIEW", "Needs review")], default="MAPPING_REQUIRED", max_length=24)),
                ("request_source", models.CharField(choices=[("MANUAL", "Manual"), ("AUTO", "Auto")], default="MANUAL", max_length=10)),
                ("attempt_count", models.PositiveIntegerField(default=0)),
                ("last_attempt_at", models.DateTimeField(blank=True, null=True)),
                ("next_retry_at", models.DateTimeField(blank=True, null=True)),
                ("claimed_by", models.CharField(blank=True, default="", max_length=255)),
                ("claim_expires_at", models.DateTimeField(blank=True, null=True)),
                ("tally_voucher_identifier", models.CharField(blank=True, default="", max_length=255)),
                ("tally_response_status", models.CharField(blank=True, default="", max_length=255)),
                ("error_code", models.CharField(blank=True, default="", max_length=64)),
                ("error_message", models.TextField(blank=True, default="")),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("company", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="tally_invoice_jobs", to="business.brand")),
                ("connection", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="invoice_jobs", to="tally.tallycompanyconnection")),
                ("customer", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="tally_invoice_jobs", to="customers.customer")),
                ("ledger", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name="invoice_jobs", to="tally.tallyledger")),
                ("order", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="tally_invoice_jobs", to="orders.order")),
                ("requested_by", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-created_at"], "indexes": [
                models.Index(fields=["company", "status", "-created_at"], name="tally_invoi_company_0c7fb2_idx"),
                models.Index(fields=["connection", "status", "-created_at"], name="tally_invoi_connecti_65f1e8_idx"),
            ]},
        ),
        migrations.CreateModel(
            name="TallyInvoiceSyncAction",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("action", models.CharField(max_length=40)),
                ("previous_status", models.CharField(blank=True, default="", max_length=24)),
                ("new_status", models.CharField(blank=True, default="", max_length=24)),
                ("details", models.JSONField(blank=True, default=dict)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("actor", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.SET_NULL, to=settings.AUTH_USER_MODEL)),
                ("company", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="business.brand")),
                ("connection", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, to="tally.tallycompanyconnection")),
                ("job", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="actions", to="tally.tallyinvoicesyncjob")),
            ],
            options={"ordering": ["-created_at"], "indexes": [
                models.Index(fields=["company", "-created_at"], name="tally_invoi_company_64d31c_idx"),
            ]},
        ),
        migrations.AddConstraint(
            model_name="tallyinvoicesyncjob",
            constraint=models.UniqueConstraint(fields=("connection", "idempotency_key"), name="uniq_tally_invoice_job_idempotency"),
        ),
    ]
