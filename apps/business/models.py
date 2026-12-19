from uuid import UUID

from django.db import models
from django.db.models import Q


class Brand(models.Model):
    commercial_pause_id = models.UUIDField(null=True, editable=False)
    first_managed_at = models.DateTimeField(null=True, editable=False)
    workspace_revision = models.PositiveBigIntegerField(default=0, editable=False)
    name = models.CharField(max_length=200)
    phone = models.TextField()
    email = models.EmailField()
    address_line1 = models.TextField()
    address_line2 = models.TextField(blank=True, null=True)
    logo = models.ImageField(upload_to='brands/', blank=True, null=True)
    gst = models.CharField(max_length=20, blank=True, null=True)
    is_active = models.BooleanField(default=True)
    deactivated_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return self.name


class CommercialDataset(models.Model):
    class Mode(models.TextChoices):
        STANDALONE = "STANDALONE", "Standalone"
        TALLY = "TALLY", "Tally"

    class Status(models.TextChoices):
        PREPARING = "PREPARING", "Preparing"
        ACTIVE = "ACTIVE", "Active"
        ARCHIVED = "ARCHIVED", "Archived"

    brand = models.ForeignKey(Brand, on_delete=models.PROTECT, related_name="commercial_datasets")
    name = models.CharField(max_length=200)
    mode = models.CharField(max_length=10, choices=Mode.choices)
    status = models.CharField(max_length=10, choices=Status.choices, default=Status.PREPARING)
    verified_tally_company_guid = models.UUIDField(null=True, blank=True, editable=False)
    tally_successor_review = models.OneToOneField(
        "tally.TallyManagementAudit", on_delete=models.PROTECT, null=True, editable=False, related_name="+",
    )
    tally_identity_verified_at = models.DateTimeField(null=True, blank=True, editable=False)
    activated_at = models.DateTimeField(null=True, blank=True)
    archived_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        indexes = [models.Index(fields=["brand", "status"], name="dataset_brand_status_idx")]
        constraints = [
            models.UniqueConstraint(
                fields=["brand"], condition=Q(status="ACTIVE"), name="dataset_one_active_per_brand",
            ),
            models.UniqueConstraint(
                fields=["brand", "verified_tally_company_guid"],
                condition=Q(verified_tally_company_guid__isnull=False, tally_successor_review__isnull=True),
                name="dataset_unique_guid_per_brand",
            ),
            models.CheckConstraint(
                condition=Q(status__in=["PREPARING", "ACTIVE", "ARCHIVED"]),
                name="dataset_valid_status",
            ),
            models.CheckConstraint(
                condition=Q(mode="STANDALONE", verified_tally_company_guid__isnull=True,
                            tally_identity_verified_at__isnull=True)
                | (
                    Q(mode="TALLY", verified_tally_company_guid__isnull=False,
                      tally_identity_verified_at__isnull=False)
                    & ~Q(verified_tally_company_guid=UUID(int=0))
                ),
                name="dataset_valid_mode_identity",
            ),
        ]

    def __str__(self):
        return self.name
