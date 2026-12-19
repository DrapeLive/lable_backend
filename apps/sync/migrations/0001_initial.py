import uuid

from django.db import migrations, models


class Migration(migrations.Migration):
    initial = True

    dependencies = []

    operations = [
        migrations.CreateModel(
            name="SyncSequence",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("company_id", models.PositiveBigIntegerField(unique=True)),
                ("next_seq", models.PositiveBigIntegerField(default=1)),
                ("pruned_through_seq", models.PositiveBigIntegerField(default=0)),
            ],
            options={"db_table": "sync_sequence"},
        ),
        migrations.CreateModel(
            name="SyncChange",
            fields=[
                (
                    "id",
                    models.BigAutoField(
                        auto_created=True,
                        primary_key=True,
                        serialize=False,
                        verbose_name="ID",
                    ),
                ),
                ("company_id", models.PositiveBigIntegerField(db_index=True)),
                ("seq", models.PositiveBigIntegerField()),
                (
                    "event_id",
                    models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
                ),
                ("entity", models.CharField(db_index=True, max_length=64)),
                ("entity_id", models.CharField(max_length=64)),
                ("action", models.CharField(max_length=16)),
                ("version", models.PositiveBigIntegerField()),
                (
                    "scope",
                    models.CharField(db_index=True, default="company", max_length=64),
                ),
                ("occurred_at", models.DateTimeField(auto_now_add=True, db_index=True)),
            ],
            options={
                "db_table": "sync_change",
                "ordering": ["company_id", "seq"],
                "indexes": [
                    models.Index(
                        fields=["company_id", "seq"],
                        name="sync_change_company_seq_idx",
                    )
                ],
                "constraints": [
                    models.UniqueConstraint(
                        fields=["company_id", "seq"],
                        name="uniq_sync_change_company_seq",
                    )
                ],
            },
        ),
    ]
