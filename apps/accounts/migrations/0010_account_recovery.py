from hashlib import sha256

import django.db.models.deletion
from django.db import migrations, models
from django.utils import timezone


def digest_existing_tokens(apps, schema_editor):
    tokens = apps.get_model("accounts", "PasswordResetToken").objects.using(schema_editor.connection.alias)
    tokens.filter(expires_at__lte=timezone.now()).delete()
    for row in tokens.select_related("user").iterator(chunk_size=500):
        row.token = sha256(row.token.encode()).hexdigest()
        row.email_snapshot = row.user.email
        row.save(update_fields=["token", "email_snapshot"])


class Migration(migrations.Migration):
    dependencies = [("accounts", "0009_platform_admin_roles")]

    operations = [
        migrations.AddField("user", "auth_generation", models.PositiveBigIntegerField(default=0, editable=False)),
        migrations.AddField("user", "firebase_uid", models.CharField(blank=True, editable=False, max_length=128, null=True, unique=True)),
        migrations.AddField("user", "firebase_sync_pending", models.BooleanField(default=False, editable=False)),
        migrations.AddField("passwordresettoken", "email_snapshot", models.EmailField(blank=True, default="", max_length=254)),
        migrations.AddField("passwordresettoken", "auth_generation", models.PositiveBigIntegerField(default=0)),
        migrations.CreateModel(
            name="RecoveryDelivery",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("email", models.EmailField(blank=True, max_length=254)),
                ("client", models.CharField(max_length=12)),
                ("client_ip", models.GenericIPAddressField(null=True)),
                ("target_user_id", models.PositiveBigIntegerField(null=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("claimed_at", models.DateTimeField(db_index=True, null=True)),
                ("result", models.CharField(blank=True, max_length=12)),
            ],
        ),
        migrations.CreateModel(
            name="FirebaseEnrollment",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("uid", models.CharField(max_length=128, unique=True)),
                ("email", models.EmailField(max_length=254)),
                ("proof_digest", models.CharField(max_length=64, unique=True)),
                ("auth_generation", models.PositiveBigIntegerField()),
                ("expires_at", models.DateTimeField()),
                ("completed_at", models.DateTimeField(null=True)),
                ("user", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, to="accounts.user")),
            ],
        ),
        migrations.CreateModel(
            name="FirebaseEmailChange",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("email", models.EmailField(max_length=254)),
                ("proof_digest", models.CharField(max_length=64, unique=True)),
                ("auth_generation", models.PositiveBigIntegerField()),
                ("expires_at", models.DateTimeField()),
                ("verified_at", models.DateTimeField(null=True)),
                ("user", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, to="accounts.user")),
            ],
        ),
        # Restoring legacy plaintext codes is intentionally unsupported.
        migrations.RunPython(digest_existing_tokens),
    ]
