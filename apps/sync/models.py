import uuid

from django.db import models


class SyncSequence(models.Model):
    company_id = models.PositiveBigIntegerField(unique=True)
    next_seq = models.PositiveBigIntegerField(default=1)
    pruned_through_seq = models.PositiveBigIntegerField(default=0)

    class Meta:
        db_table = "sync_sequence"


class PendingPublicationChanges(models.Model):
    company_id = models.PositiveBigIntegerField(db_index=True)
    entries = models.JSONField()


class SyncChange(models.Model):
    company_id = models.PositiveBigIntegerField(db_index=True)
    seq = models.PositiveBigIntegerField()
    event_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    entity = models.CharField(max_length=64, db_index=True)
    entity_id = models.CharField(max_length=64)
    action = models.CharField(max_length=16)
    version = models.PositiveBigIntegerField()
    scope = models.CharField(max_length=64, default="company", db_index=True)
    commercial_scope = models.CharField(max_length=64, null=True, editable=False)
    occurred_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "sync_change"
        ordering = ["company_id", "seq"]
        constraints = [
            models.UniqueConstraint(
                fields=["company_id", "seq"], name="uniq_sync_change_company_seq"
            )
        ]
        indexes = [
            models.Index(
                fields=["company_id", "seq"], name="sync_change_company_seq_idx"
            )
        ]
