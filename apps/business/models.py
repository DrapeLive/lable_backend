from uuid import UUID

from django.db import models
from django.db.models import Q


class Brand(models.Model):
    commercial_pause_id = models.UUIDField(null=True, editable=False)
    first_managed_at = models.DateTimeField(null=True, editable=False)
    workspace_revision = models.PositiveBigIntegerField(default=0, editable=False)
    range_protocol_required = models.BooleanField(default=False, editable=False)
    name = models.CharField(max_length=200)
    phone = models.TextField()
    email = models.EmailField()
    address_line1 = models.TextField()
    address_line2 = models.TextField(blank=True, null=True)
    logo = models.ImageField(upload_to='brands/', blank=True, null=True)
    gst = models.CharField(max_length=20, blank=True, null=True)
    is_active = models.BooleanField(default=True)
    deactivated_at = models.DateTimeField(null=True, blank=True)
    order_notification_admin = models.ForeignKey(
        "accounts.User", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="order_notification_companies",
    )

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


class SubscriptionPlan(models.Model):
    class Code(models.TextChoices):
        FREE = "free", "Free"
        GOLD = "gold", "Gold"
        DIAMOND = "diamond", "Diamond"

    code = models.CharField(max_length=10, choices=Code.choices, primary_key=True)
    agents = models.PositiveIntegerField(null=True, blank=True)
    customers = models.PositiveIntegerField(null=True, blank=True)
    sub_admins = models.PositiveIntegerField(null=True, blank=True)
    items = models.PositiveIntegerField(null=True, blank=True)
    orders = models.PositiveIntegerField(null=True, blank=True)
    tally = models.BooleanField(default=False)
    whatsapp = models.BooleanField(default=False)
    reference_price_paise = models.PositiveBigIntegerField(null=True, blank=True)
    reference_term_days = models.PositiveSmallIntegerField(null=True, blank=True)


class CompanySubscription(models.Model):
    brand = models.OneToOneField(Brand, on_delete=models.PROTECT, related_name="subscription")
    plan = models.ForeignKey(SubscriptionPlan, on_delete=models.PROTECT)
    starts_at = models.DateTimeField()
    ends_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(
                condition=Q(ends_at__isnull=True) | Q(ends_at__gt=models.F("starts_at")),
                name="subscription_valid_dates",
            ),
        ]


class SubscriptionOrderUsage(models.Model):
    brand = models.ForeignKey(Brand, on_delete=models.PROTECT)
    order_id = models.PositiveBigIntegerField(unique=True)
    month = models.DateField()

    class Meta:
        indexes = [models.Index(fields=["brand", "month"], name="subscription_order_month_idx")]


class PlatformAudit(models.Model):
    actor = models.ForeignKey("accounts.User", null=True, on_delete=models.SET_NULL)
    brand = models.ForeignKey(Brand, null=True, on_delete=models.PROTECT)
    action = models.CharField(max_length=50)
    details = models.JSONField(default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-id"]


class PaymentEntry(models.Model):
    class Kind(models.TextChoices):
        PAYMENT = "payment", "Payment"
        REFUND = "refund", "Refund"
        CORRECTION = "correction", "Correction"

    class Method(models.TextChoices):
        UPI = "upi", "UPI"
        BANK = "bank", "Bank transfer"
        CASH = "cash", "Cash"
        OTHER = "other", "Other"

    brand = models.ForeignKey(Brand, on_delete=models.PROTECT, related_name="payment_entries")
    actor = models.ForeignKey("accounts.User", on_delete=models.PROTECT)
    kind = models.CharField(max_length=10, choices=Kind.choices)
    method = models.CharField(max_length=12, choices=Method.choices)
    amount_paise = models.PositiveBigIntegerField()
    received_on = models.DateField()
    reference = models.CharField(max_length=120, blank=True)
    notes = models.CharField(max_length=500, blank=True)
    original = models.ForeignKey("self", null=True, blank=True, on_delete=models.PROTECT, related_name="adjustments")
    plan = models.ForeignKey(SubscriptionPlan, null=True, blank=True, on_delete=models.PROTECT)
    paid_through = models.DateField(null=True, blank=True)
    request_id = models.UUIDField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-received_on", "-pk"]
        constraints = [
            models.UniqueConstraint(fields=["brand", "request_id"], name="payment_request_once_per_company"),
            models.CheckConstraint(condition=Q(amount_paise__gt=0), name="payment_entry_positive_amount"),
            models.CheckConstraint(
                condition=Q(kind="payment", original__isnull=True) | Q(kind__in=("refund", "correction"), original__isnull=False),
                name="payment_entry_valid_kind",
            ),
            models.CheckConstraint(
                condition=Q(plan__isnull=True, paid_through__isnull=True)
                | Q(kind="payment", plan__isnull=False, paid_through__isnull=False),
                name="payment_entry_valid_renewal",
            ),
        ]
        indexes = [models.Index(fields=["brand", "received_on"], name="payment_company_date_idx")]
