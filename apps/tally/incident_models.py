"""Persistence for diagnostic occurrences and their notification outbox."""

from uuid import uuid4

from django.db import models
from django.db.models import Q
from django.utils import timezone


class DiagnosticIncident(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid4, editable=False)
    brand = models.ForeignKey("business.Brand", on_delete=models.PROTECT)
    dataset = models.ForeignKey("business.CommercialDataset", on_delete=models.PROTECT)
    connection = models.ForeignKey("tally.TallyCompanyConnection", on_delete=models.PROTECT)
    workspace_revision = models.PositiveBigIntegerField()
    identity = models.CharField(max_length=64)
    occurrence = models.PositiveIntegerField()
    feature = models.CharField(max_length=32)
    entity_type = models.CharField(max_length=32)
    entity_key = models.CharField(max_length=64)
    reason = models.CharField(max_length=64)
    severity = models.CharField(max_length=16)
    state = models.CharField(max_length=16, default="OPEN")
    revision = models.PositiveIntegerField(default=1)
    first_detected_at = models.DateTimeField()
    last_observed_at = models.DateTimeField()
    evidence_fingerprint = models.CharField(max_length=64)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["identity", "occurrence"], name="tally_inc_identity_occurrence"),
            models.UniqueConstraint(fields=["identity"], condition=Q(state="OPEN"), name="tally_inc_one_open"),
        ]
        indexes = [
            models.Index(fields=["brand", "workspace_revision", "state", "-first_detected_at"], name="tally_inc_scope_state_idx"),
            models.Index(fields=["brand", "feature", "entity_type", "entity_key"], name="tally_inc_subject_idx"),
        ]


class DiagnosticRevision(models.Model):
    incident = models.ForeignKey(DiagnosticIncident, on_delete=models.PROTECT, related_name="revisions")
    number = models.PositiveIntegerField()
    transition = models.CharField(max_length=16)
    fingerprint = models.CharField(max_length=64)
    observed_at = models.DateTimeField()
    finding = models.JSONField(default=dict)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["incident", "number"], name="tally_inc_revision_number")]


class DiagnosticAcknowledgment(models.Model):
    revision = models.ForeignKey(DiagnosticRevision, on_delete=models.PROTECT, related_name="acknowledgments")
    actor_id = models.PositiveBigIntegerField()
    operation = models.UUIDField(unique=True, editable=False)
    acknowledged_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["revision", "actor_id"], name="tally_inc_ack_actor")]


class DiagnosticNotice(models.Model):
    revision = models.ForeignKey(DiagnosticRevision, on_delete=models.PROTECT, related_name="notices")
    policy_digest = models.CharField(max_length=64)
    policy_version = models.CharField(max_length=40)
    stage = models.CharField(max_length=12)
    sequence = models.PositiveSmallIntegerField()
    ready_at = models.DateTimeField()
    state = models.CharField(max_length=16, default="PENDING")

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["revision", "policy_digest", "stage", "sequence"], name="tally_inc_notice_stage",
        )]
        indexes = [models.Index(fields=["state", "ready_at", "id"], name="tally_inc_notice_due_idx")]


class DiagnosticDelivery(models.Model):
    revision = models.ForeignKey(DiagnosticRevision, on_delete=models.PROTECT, related_name="deliveries")
    notice = models.ForeignKey(DiagnosticNotice, on_delete=models.PROTECT, null=True, related_name="deliveries")
    recipient_id = models.PositiveBigIntegerField()
    channel = models.CharField(max_length=8)
    endpoint_id = models.PositiveBigIntegerField()
    endpoint_version = models.DateTimeField(null=True)
    state = models.CharField(max_length=16, default="PENDING")
    attempts = models.PositiveSmallIntegerField(default=0)
    ready_at = models.DateTimeField(default=timezone.now)
    claim = models.UUIDField(null=True)
    send_started = models.BooleanField(default=False)
    ambiguous = models.BooleanField(default=False)
    failure = models.CharField(max_length=40, blank=True)
    finished_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["revision", "recipient_id", "channel", "endpoint_id"], condition=Q(notice__isnull=True),
                name="tally_inc_initial_endpoint",
            ),
            models.UniqueConstraint(fields=["notice", "recipient_id", "channel", "endpoint_id"],
                                    name="tally_inc_notice_endpoint"),
        ]
        indexes = [models.Index(fields=["state", "ready_at", "id"], name="tally_inc_delivery_due_idx")]


class DiagnosticWork(models.Model):
    brand = models.ForeignKey("business.Brand", on_delete=models.CASCADE)
    workspace_revision = models.PositiveBigIntegerField()
    lane = models.CharField(max_length=32)
    entity_key = models.CharField(max_length=64, blank=True)
    available_at = models.DateTimeField(default=timezone.now)
    cursor = models.JSONField(default=dict)
    version = models.PositiveBigIntegerField(default=1)
    last_failure_at = models.DateTimeField(null=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["brand", "workspace_revision", "lane", "entity_key"], name="tally_inc_work_source",
        )]
        indexes = [models.Index(fields=["available_at", "id"], name="tally_inc_work_due_idx")]
