import secrets
import uuid
from decimal import Decimal

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import models
from django.db.models import Q
from django.db.models.deletion import ProtectedError
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from django.utils import timezone


class TallyCompanyConnection(models.Model):
    STATUS_CHOICES = (
        ("PENDING", "Pending"),
        ("CONNECTED", "Connected"),
        ("SYNCING", "Syncing"),
        ("FAILED", "Failed"),
        ("DISABLED", "Disabled"),
    )
    ACCOUNTING_STATE_CHOICES = (
        ("", "Manual"),
        ("AUTO_CONFIGURED", "Auto-configured"),
        ("NEEDS_REVIEW", "Needs review"),
        ("INCOMPLETE", "Incomplete"),
        ("VERIFIED", "Verified"),
        ("STALE", "Stale"),
    )

    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.CASCADE,
        related_name="tally_connections",
    )
    external_id = models.CharField(max_length=200, blank=True, default="")
    successor_review = models.OneToOneField(
        "TallyManagementAudit", on_delete=models.PROTECT, null=True, editable=False, related_name="+",
    )
    dataset = models.ForeignKey(
        "business.CommercialDataset", on_delete=models.PROTECT, null=True, blank=True, editable=False,
    )
    dataset_observed_guid = models.UUIDField(null=True, editable=False)
    dataset_verified_at = models.DateTimeField(null=True, editable=False)
    dataset_verification_connector = models.UUIDField(null=True, editable=False)
    dataset_verification_source = models.CharField(max_length=24, null=True, editable=False)
    name = models.CharField(max_length=255, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    is_enabled = models.BooleanField(default=True)
    retired_at = models.DateTimeField(null=True, editable=False)
    auto_invoice_sync_enabled = models.BooleanField(default=False)
    accounting_config = models.JSONField(default=dict, blank=True)
    sales_rules = models.JSONField(null=True, blank=True, editable=False)
    accounting_config_state = models.CharField(
        max_length=20, choices=ACCOUNTING_STATE_CHOICES, blank=True, default=""
    )
    is_test_company = models.BooleanField(default=False)
    verified_company_identifier = models.CharField(max_length=255, blank=True, default="")
    test_connector_identifier = models.CharField(max_length=255, blank=True, default="")
    last_sync_at = models.DateTimeField(null=True, blank=True)
    connector_last_seen_at = models.DateTimeField(null=True, blank=True)
    last_successful_sync_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["company_id", "name", "external_id"]
        constraints = [
            models.CheckConstraint(
                condition=Q(retired_at__isnull=True) | Q(is_enabled=False),
                name="tally_retired_connection_disabled",
            ),
            models.UniqueConstraint(
                fields=["company", "external_id"],
                condition=Q(retired_at__isnull=True, successor_review__isnull=True),
                name="uniq_tally_unretired_company_external",
            )
        ]
        indexes = [
            models.Index(fields=["company", "is_enabled"]),
            models.Index(fields=["status"]),
        ]

    def __str__(self):
        return self.name or self.external_id

    def has_history(self, using=None):
        return any(
            relation.related_model._base_manager.using(using).filter(
                **{relation.field.attname: self.pk}
            ).exists()
            for relation in self._meta.related_objects
        )


@receiver(pre_delete, sender=TallyCompanyConnection)
def retain_tally_connection(sender, instance, using, **kwargs):
    if instance.dataset_id or instance.retired_at or instance.status == "SYNCING" or instance.has_history(using):
        raise ProtectedError("Technical connection history must be retained.", [instance])


class TallyAgent(models.Model):
    connection = models.OneToOneField(
        TallyCompanyConnection,
        on_delete=models.CASCADE,
        related_name="agent",
    )
    identifier = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    name = models.CharField(max_length=200, blank=True, default="")
    machine_name = models.CharField(max_length=255, blank=True, default="")
    app_version = models.CharField(max_length=50, blank=True, default="")
    token_prefix = models.CharField(max_length=32, blank=True, default="", db_index=True)
    token_hash = models.CharField(max_length=128, blank=True, default="")
    registration_key_hash = models.CharField(max_length=128, blank=True, default="")
    is_active = models.BooleanField(default=True)
    is_preparation_only = models.BooleanField(default=False, editable=False)
    registered_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return self.name or str(self.identifier)

    @property
    def company(self):
        return self.connection.company

    def set_registration_key(self, raw_key):
        self.registration_key_hash = make_password(str(raw_key))

    def check_registration_key(self, raw_key):
        return bool(self.registration_key_hash) and check_password(
            str(raw_key), self.registration_key_hash
        )

    def issue_token(self):
        prefix = secrets.token_hex(8)
        secret = secrets.token_urlsafe(32)
        raw_token = f"sfat_{prefix}_{secret}"
        self.token_prefix = prefix
        self.token_hash = make_password(raw_token)
        self.registration_key_hash = ""
        self.registered_at = timezone.now()
        self.revoked_at = None
        return raw_token

    def check_token(self, raw_token):
        if self.revoked_at is not None or not self.is_active:
            return False
        return bool(self.token_hash) and check_password(
            str(raw_token), self.token_hash
        )

    def revoke(self):
        self.revoked_at = timezone.now()
        self.is_active = False
        self.token_hash = ""
        self.token_prefix = ""


class CompanyIdentityChallenge(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    brand = models.ForeignKey("business.Brand", on_delete=models.PROTECT, editable=False)
    connection = models.ForeignKey(TallyCompanyConnection, on_delete=models.PROTECT, editable=False)
    connector = models.ForeignKey(TallyAgent, on_delete=models.PROTECT, editable=False)
    connector_identifier = models.UUIDField(editable=False)
    credential_fingerprint = models.CharField(max_length=64, editable=False)
    company_selector = models.CharField(max_length=255, editable=False)
    expected_guid = models.UUIDField(null=True, editable=False)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, on_delete=models.PROTECT, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(editable=False)
    consumed_at = models.DateTimeField(null=True, editable=False)
    workspace_revision = models.PositiveBigIntegerField(null=True, editable=False)


class CompanyIdentityEvidence(models.Model):
    class Decision(models.TextChoices):
        VERIFIED = "VERIFIED", "Verified"
        MISMATCH = "MISMATCH", "Company identity mismatch"
        REVIEW = "REVIEW", "Expected GUID requires review"

    challenge = models.OneToOneField(CompanyIdentityChallenge, on_delete=models.PROTECT, editable=False)
    observed_guid = models.UUIDField(editable=False)
    observed_company = models.CharField(max_length=255, editable=False)
    payload_sha256 = models.CharField(max_length=64, editable=False)
    decision = models.CharField(max_length=10, choices=Decision.choices, editable=False)
    source = models.CharField(max_length=24, default="COMPANY_XML_EXPORT", editable=False)
    observed_at = models.DateTimeField(editable=False)


class TallyConnectorApiKey(models.Model):
    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.CASCADE,
        related_name="tally_connector_keys",
    )
    name = models.CharField(max_length=100, blank=True, default="")
    key_prefix = models.CharField(max_length=16, db_index=True)
    key_hash = models.CharField(max_length=128)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_tally_connector_keys",
    )
    expires_at = models.DateTimeField(null=True, blank=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "revoked_at"]),
            models.Index(fields=["key_prefix"]),
        ]

    def __str__(self):
        return f"{self.company_id}:{self.key_prefix}"

    @property
    def is_active(self):
        return self.revoked_at is None and (
            self.expires_at is None or timezone.now() < self.expires_at
        )

    def issue_key(self):
        prefix = secrets.token_hex(6)
        raw_key = f"sfk_{prefix}_{secrets.token_urlsafe(24)}"
        self.key_prefix = prefix
        self.key_hash = make_password(raw_key)
        return raw_key

    def check_key(self, raw_key):
        if not self.is_active:
            return False
        return bool(self.key_hash) and check_password(str(raw_key), self.key_hash)


class TallyRegistrationKey(models.Model):
    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.CASCADE,
        related_name="tally_registration_keys",
    )
    key_prefix = models.CharField(max_length=12, db_index=True)
    key_hash = models.CharField(max_length=128)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_tally_registration_keys",
    )
    expires_at = models.DateTimeField()
    used_at = models.DateTimeField(null=True, blank=True)
    used_by_agent_identifier = models.UUIDField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "expires_at"]),
            models.Index(fields=["key_prefix"]),
        ]

    def __str__(self):
        return f"{self.company_id}:{self.key_prefix}"

    @property
    def is_valid(self):
        if self.revoked_at is not None or self.used_at is not None:
            return False
        return timezone.now() < self.expires_at

    @staticmethod
    def generate_raw():
        return secrets.token_urlsafe(16).replace("-", "").replace("_", "")[:16].upper()

    def set_key(self, raw_key):
        self.key_prefix = raw_key[:6]
        self.key_hash = make_password(raw_key)


class TallyLedgerGroup(models.Model):
    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.CASCADE,
        related_name="tally_ledger_groups",
    )
    connection = models.ForeignKey(
        TallyCompanyConnection,
        on_delete=models.CASCADE,
        related_name="ledger_groups",
    )
    external_id = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    parent_external_id = models.CharField(max_length=255, blank=True, default="")
    parent = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="children",
    )
    path = models.CharField(max_length=1000, db_index=True)
    depth = models.PositiveIntegerField(default=0)
    last_seen_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["path", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_id"],
                name="uniq_tally_group_connection_external",
            )
        ]
        indexes = [
            models.Index(fields=["company", "path"]),
            models.Index(fields=["connection", "parent_external_id"]),
        ]

    def __str__(self):
        return self.path or self.name


class TallyLedger(models.Model):
    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.CASCADE,
        related_name="tally_ledgers",
    )
    connection = models.ForeignKey(
        TallyCompanyConnection,
        on_delete=models.CASCADE,
        related_name="ledgers",
    )
    external_id = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    parent_group = models.ForeignKey(
        TallyLedgerGroup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="ledgers",
    )
    group_path = models.CharField(max_length=1000, blank=True, default="", db_index=True)
    party_type = models.CharField(
        max_length=10,
        choices=[("CUSTOMER", "Customer"), ("SUPPLIER", "Supplier"), ("OTHER", "Other")],
        default="OTHER",
        db_index=True,
    )
    is_customer = models.BooleanField(default=False)
    alias = models.CharField(max_length=255, blank=True, default="")
    mailing_name = models.CharField(max_length=255, blank=True, default="")
    address = models.TextField(blank=True, default="")
    state = models.CharField(max_length=100, blank=True, default="")
    country = models.CharField(max_length=100, blank=True, default="")
    pincode = models.CharField(max_length=20, blank=True, default="")
    phone = models.CharField(max_length=50, blank=True, default="")
    mobile = models.CharField(max_length=50, blank=True, default="")
    email = models.CharField(max_length=255, blank=True, default="")
    pan = models.CharField(max_length=20, blank=True, default="")
    gstin = models.CharField(max_length=20, blank=True, default="")
    gst_registration_type = models.CharField(max_length=50, blank=True, default="")
    opening_balance = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    closing_balance = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    signed_closing_balance = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    bill_credit_period = models.CharField(max_length=50, blank=True, default="")
    bank_name = models.CharField(max_length=255, blank=True, default="")
    bank_branch = models.CharField(max_length=255, blank=True, default="")
    bank_account_number = models.CharField(max_length=100, blank=True, default="")
    ifsc_code = models.CharField(max_length=20, blank=True, default="")
    swift_code = models.CharField(max_length=20, blank=True, default="")
    bank_account_holder = models.CharField(max_length=255, blank=True, default="")
    source_transport = models.CharField(max_length=10, blank=True, default="")
    raw_xml = models.TextField(blank=True, default="")
    raw_json = models.JSONField(blank=True, null=True)
    customer = models.ForeignKey(
        "customers.Customer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tally_ledgers",
    )
    link_source = models.CharField(
        max_length=10,
        choices=[("AUTO", "Auto"), ("MANUAL", "Manual")],
        default="AUTO",
    )
    mapping_method = models.CharField(
        max_length=12,
        choices=[("GSTIN_AUTO", "GSTIN auto"), ("MANUAL", "Manual")],
        blank=True,
        default="",
    )
    mapping_status = models.CharField(
        max_length=20,
        choices=[
            ("UNMATCHED", "Unmatched"),
            ("AUTO_LINKED", "Auto linked"),
            ("MANUAL_LINKED", "Manual linked"),
            ("AMBIGUOUS", "Ambiguous"),
            ("CONFLICT", "Conflict"),
        ],
        default="UNMATCHED",
    )
    matched_gstin = models.CharField(max_length=20, blank=True, default="")
    linked_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="linked_tally_ledgers",
    )
    linked_at = models.DateTimeField(null=True, blank=True)
    is_stockflow_owned = models.BooleanField(default=False)
    last_seen_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_id"],
                name="uniq_tally_ledger_connection_external",
            ),
            models.UniqueConstraint(
                fields=["connection", "customer"],
                name="uniq_tally_ledger_connection_customer",
                condition=~Q(customer__isnull=True),
            ),
        ]
        indexes = [
            models.Index(fields=["company", "is_customer"]),
            models.Index(fields=["customer"]),
            models.Index(fields=["name"]),
        ]

    def __str__(self):
        return self.name


class TallyStockGroup(models.Model):
    company = models.ForeignKey(
        "business.Brand", on_delete=models.CASCADE, related_name="tally_stock_groups"
    )
    connection = models.ForeignKey(
        TallyCompanyConnection, on_delete=models.CASCADE, related_name="stock_groups"
    )
    external_id = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    parent_external_id = models.CharField(max_length=255, blank=True, default="")
    path = models.CharField(max_length=1000, blank=True, default="")
    depth = models.PositiveIntegerField(default=0)
    guid = models.CharField(max_length=255, blank=True, default="")
    hsn = models.CharField(max_length=32, blank=True, default="")
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["path", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_id"],
                name="uniq_tally_stock_group_connection_external",
            )
        ]
        indexes = [
            models.Index(fields=["company", "name"]),
            models.Index(fields=["connection", "name"]),
        ]

    def __str__(self):
        return self.name


class TallyUnitOfMeasure(models.Model):
    company = models.ForeignKey(
        "business.Brand", on_delete=models.CASCADE, related_name="tally_units_of_measure"
    )
    connection = models.ForeignKey(
        TallyCompanyConnection, on_delete=models.CASCADE, related_name="units_of_measure"
    )
    external_id = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    formal_name = models.CharField(max_length=255, blank=True, default="")
    decimal_places = models.PositiveIntegerField(default=0)
    guid = models.CharField(max_length=255, blank=True, default="")
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_id"],
                name="uniq_tally_unit_connection_external",
            )
        ]
        indexes = [
            models.Index(fields=["company", "name"]),
            models.Index(fields=["connection", "name"]),
        ]

    def __str__(self):
        return self.name


class TallyCustomerSalesLedger(models.Model):
    customer = models.OneToOneField("customers.Customer", on_delete=models.CASCADE)
    ledger = models.ForeignKey(TallyLedger, on_delete=models.CASCADE)
    voucher_type = models.ForeignKey("TallyVoucherType", null=True, blank=True, on_delete=models.SET_NULL)


class TallyVoucherType(models.Model):
    company = models.ForeignKey(
        "business.Brand", on_delete=models.CASCADE, related_name="tally_voucher_types"
    )
    connection = models.ForeignKey(
        TallyCompanyConnection, on_delete=models.CASCADE, related_name="voucher_types"
    )
    external_id = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    numbering_method = models.CharField(max_length=100, blank=True, default="")
    prefix = models.CharField(max_length=100, blank=True, default="")
    suffix = models.CharField(max_length=100, blank=True, default="")
    starting_number = models.IntegerField(default=0)
    width_of_number = models.IntegerField(default=0)
    prevent_duplicates = models.BooleanField(default=False)
    is_inventory_voucher = models.BooleanField(null=True, blank=True, default=None)
    guid = models.CharField(max_length=255, blank=True, default="")
    last_seen_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_id"],
                name="uniq_tally_voucher_type_connection_external",
            )
        ]
        indexes = [
            models.Index(fields=["company", "name"]),
            models.Index(fields=["connection", "name"]),
        ]

    def __str__(self):
        return self.name


class TallyGstRegistration(models.Model):
    company = models.ForeignKey(
        "business.Brand", on_delete=models.CASCADE, related_name="tally_gst_registrations"
    )
    connection = models.ForeignKey(
        TallyCompanyConnection, on_delete=models.CASCADE, related_name="gst_registrations"
    )
    external_id = models.CharField(max_length=255)
    name = models.CharField(max_length=255, blank=True, default="")
    gstin = models.CharField(max_length=15, blank=True, default="")
    state = models.CharField(max_length=100, blank=True, default="")
    registration_type = models.CharField(max_length=50, blank=True, default="")
    effective_from = models.DateField(null=True, blank=True)
    is_active = models.BooleanField(default=True)
    gstr1_periodicity = models.CharField(max_length=50, blank=True, default="")
    last_seen_at = models.DateTimeField(default=timezone.now)
    verified_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["effective_from", "name"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_id"],
                name="uniq_tally_gst_registration_connection_external",
            )
        ]

    def __str__(self):
        return f"{self.name or self.gstin} ({self.gstin})"


class TallyStockMaster(models.Model):
    HSN_SOURCE_CHOICES = (
        ("UNKNOWN", "Legacy/unattributed"),
        ("NONE", "Not reported by Tally"),
        ("STOCK_ITEM", "Stock item"),
        ("GST_DETAILS", "GST details"),
        ("STOCK_GROUP", "Stock group"),
    )

    company = models.ForeignKey(
        "business.Brand", on_delete=models.CASCADE, related_name="tally_stock_masters"
    )
    connection = models.ForeignKey(
        TallyCompanyConnection, on_delete=models.CASCADE, related_name="stock_masters"
    )
    external_id = models.CharField(max_length=255)
    name = models.CharField(max_length=255)
    hsn = models.CharField(max_length=32, blank=True, default="")
    hsn_source = models.CharField(max_length=20, choices=HSN_SOURCE_CHOICES, default="UNKNOWN")
    unit = models.CharField(max_length=50, blank=True, default="")
    gst_classification = models.CharField(max_length=100, blank=True, default="")
    parent_group = models.CharField(max_length=255, blank=True, default="")
    guid = models.CharField(max_length=255, blank=True, default="")
    alter_id = models.CharField(max_length=64, blank=True, default="")
    # None means Tally did not report the balance; 0 means a real zero balance.
    opening_balance = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    opening_unit = models.CharField(max_length=50, blank=True, default="")
    closing_balance = models.DecimalField(max_digits=18, decimal_places=6, null=True, blank=True)
    closing_unit = models.CharField(max_length=50, blank=True, default="")
    verified_at = models.DateTimeField(null=True, blank=True)
    last_seen_at = models.DateTimeField(default=timezone.now)
    raw_xml = models.TextField(blank=True, default="")
    raw_json = models.JSONField(null=True, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_id"],
                name="uniq_tally_stock_master_connection_external",
            )
        ]
        indexes = [
            models.Index(fields=["company", "name"]),
            models.Index(fields=["connection", "name"]),
        ]

    def __str__(self):
        return self.name

    @property
    def is_stale(self):
        from django.conf import settings
        hours = getattr(settings, "TALLY_STALE_AFTER_HOURS", 24)
        if not self.last_seen_at:
            return True
        return self.last_seen_at < timezone.now() - timezone.timedelta(hours=hours)


class TallyStockMasterConfiguration(models.Model):
    STATUS_CHOICES = (
        ("MAPPING_REQUIRED", "Mapping required"),
        ("UNVERIFIED", "Unverified"),
        ("VERIFIED", "Verified"),
        ("DISABLED", "Disabled"),
    )

    company = models.ForeignKey(
        "business.Brand", on_delete=models.CASCADE, related_name="tally_stock_configurations"
    )
    connection = models.ForeignKey(
        TallyCompanyConnection, on_delete=models.CASCADE, related_name="stock_configurations"
    )
    item = models.ForeignKey(
        "items.Item", on_delete=models.PROTECT, null=True, blank=True,
        related_name="tally_stock_configurations",
    )
    category = models.CharField(max_length=100, blank=True, default="")
    description = models.CharField(max_length=255)
    hsn = models.CharField(max_length=32)
    unit = models.CharField(max_length=50)
    gst_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    cess_rate = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    verified_stock_master = models.ForeignKey(
        TallyStockMaster, on_delete=models.PROTECT, null=True, blank=True,
        related_name="configurations",
    )
    verified_tally_identity = models.CharField(max_length=255, blank=True, default="")
    mapping_status = models.CharField(
        max_length=24, choices=STATUS_CHOICES, default="MAPPING_REQUIRED"
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["connection_id", "category", "description"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "item"],
                condition=models.Q(item__isnull=False, is_active=True),
                name="uniq_active_stock_config_connection_item",
            ),
            models.UniqueConstraint(
                fields=["connection", "category"],
                condition=models.Q(item__isnull=True, category__gt="", is_active=True),
                name="uniq_active_stock_config_connection_category",
            ),
            models.UniqueConstraint(
                fields=["connection"],
                condition=models.Q(item__isnull=True, category="", is_active=True),
                name="uniq_active_stock_config_connection_default",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "connection", "mapping_status"]),
            models.Index(fields=["connection", "category", "is_active"]),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.connection_id and self.company_id != self.connection.company_id:
            raise ValidationError("The Tally connection must belong to the same company.")
        if self.item_id and self.item.brand_id != self.company_id:
            raise ValidationError("The StockFlow item must belong to the same company.")
        if self.gst_rate is not None and (self.gst_rate < 0 or self.gst_rate > 100):
            raise ValidationError({"gst_rate": "GST rate must be between 0 and 100."})
        if self.cess_rate is not None and (self.cess_rate < 0 or self.cess_rate > 100):
            raise ValidationError({"cess_rate": "Cess rate must be between 0 and 100."})
        if not self.item_id and not self.category:
            return
        if self.mapping_status == "VERIFIED" and not self.verified_stock_master_id:
            raise ValidationError("Verified mappings require an imported Tally stock master.")


class TallyMappingRule(models.Model):
    MODE_CHOICES = (
        ("REQUIRED", "Required"),
        ("OPTIONAL", "Optional"),
        ("PROHIBITED", "Prohibited"),
    )

    company = models.ForeignKey(
        "business.Brand", on_delete=models.CASCADE, related_name="tally_mapping_rules"
    )
    connection = models.ForeignKey(
        TallyCompanyConnection, on_delete=models.CASCADE, related_name="mapping_rules"
    )
    rule_name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    match_condition = models.JSONField(default=dict, blank=True)
    action = models.JSONField(default=dict, blank=True)
    priority = models.PositiveIntegerField(default=0)
    mode = models.CharField(max_length=20, choices=MODE_CHOICES, default="OPTIONAL")
    ledger = models.ForeignKey(
        TallyLedger,
        db_column="ledger_id",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="mapping_rules",
    )
    inventory_group = models.ForeignKey(
        TallyStockGroup,
        db_column="inventory_group_id",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="mapping_rules",
    )
    stock_master = models.ForeignKey(
        TallyStockMaster,
        db_column="stock_master_id",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="mapping_rules",
    )
    category_filter = models.CharField(max_length=255, blank=True, default="")
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-priority", "rule_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "connection", "rule_name"],
                name="uniq_tally_mapping_rule_company_connection_name",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "connection", "is_active"], name="idx_mapping_rule_active"),
        ]

    def __str__(self):
        return f"{self.rule_name} ({self.mode})"

    def clean(self):
        from django.core.exceptions import ValidationError

        for field in ("ledger", "inventory_group", "stock_master"):
            master = getattr(self, field, None)
            if master and (master.connection_id != self.connection_id or master.company_id != self.company_id):
                raise ValidationError({field: "Master must belong to the same company and Tally connection."})


class TallyTaxLedgerRule(models.Model):
    KIND_CHOICES = (
        ("CGST", "CGST"),
        ("SGST", "SGST"),
        ("IGST", "IGST"),
        ("UTGST", "UTGST"),
        ("UGST", "UGST"),
        ("CESS", "Cess"),
    )

    company = models.ForeignKey(
        "business.Brand", on_delete=models.CASCADE, related_name="tally_tax_ledger_rules"
    )
    connection = models.ForeignKey(
        TallyCompanyConnection, on_delete=models.CASCADE, related_name="tax_ledger_rules"
    )
    rule_name = models.CharField(max_length=255)
    description = models.TextField(blank=True, default="")
    tax_kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    rate_thresholds = models.JSONField(default=list, blank=True)
    place_of_supply_codes = models.JSONField(default=list, blank=True)
    # Retained for additive migration compatibility; rule resolution ignores it.
    ledger_match_pattern = models.CharField(max_length=255, blank=True, default="")
    ledger = models.ForeignKey(
        "TallyLedger",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tax_rules",
    )
    is_active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["tax_kind", "rule_name"]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "connection", "rule_name"],
                name="uniq_tally_tax_ledger_rule_company_connection_name",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "connection", "tax_kind", "is_active"], name="idx_tax_ledger_rule_active"),
        ]

    def __str__(self):
        return f"{self.rule_name} ({self.tax_kind})"


class TallyGstRate(models.Model):
    """Structured GST rate extracted from Tally GSTDETAILS.LIST.

    Each rate carries its effective-from date, tax component, rate,
    source (stock item/group/classification), source priority, and
    supply context. Rates are effective-dated: a rate applies only on
    or after its effective_from date. Conflicting rates for the same
    effective date and tax component are flagged, never silently
    averaged or overridden.
    """

    COMPONENT_CHOICES = (
        ("CGST", "CGST"),
        ("SGST", "SGST"),
        ("IGST", "IGST"),
        ("UTGST", "UTGST"),
        ("UGST", "UGST"),
        ("CESS", "Cess"),
    )

    SOURCE_CHOICES = (
        ("STOCK_ITEM", "Stock item"),
        ("STOCK_GROUP", "Stock group"),
        ("GST_CLASSIFICATION", "GST classification"),
        ("CONFIG", "Accounting configuration"),
    )

    company = models.ForeignKey(
        "business.Brand", on_delete=models.CASCADE, related_name="tally_gst_rates"
    )
    connection = models.ForeignKey(
        TallyCompanyConnection, on_delete=models.CASCADE, related_name="gst_rates"
    )
    stock_master = models.ForeignKey(
        TallyStockMaster, on_delete=models.CASCADE, null=True, blank=True,
        related_name="gst_rates",
    )
    stock_group = models.ForeignKey(
        "TallyStockGroup", on_delete=models.CASCADE, null=True, blank=True,
        related_name="gst_rates",
    )
    component = models.CharField(max_length=20, choices=COMPONENT_CHOICES)
    rate = models.DecimalField(max_digits=5, decimal_places=2)
    effective_from = models.DateField(
        help_text="Rate applies on or after this date."
    )
    effective_to = models.DateField(
        null=True, blank=True,
        help_text="Rate applies up to this date (inclusive). Null means open-ended.",
    )
    source = models.CharField(max_length=30, choices=SOURCE_CHOICES)
    source_priority = models.PositiveIntegerField(
        default=100,
        help_text="Lower priority number wins when sources conflict.",
    )
    supply_classification = models.CharField(
        max_length=20, blank=True, default="",
        help_text="DOMESTIC, INTER_STATE, etc. Empty means any supply context.",
    )
    place_of_supply_code = models.CharField(
        max_length=10, blank=True, default="",
        help_text="State code for supply context. Empty means any place of supply.",
    )
    is_active = models.BooleanField(default=True)
    last_seen_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-effective_from", "source_priority", "component"]
        # Preserve conflicting source rows for readiness validation; uploads replace
        # each master's complete rate set atomically rather than silently upserting it.
        indexes = [
            models.Index(fields=["company", "connection", "effective_from"]),
            models.Index(fields=["connection", "component", "effective_from"]),
        ]

    def clean(self):
        from django.core.exceptions import ValidationError

        if self.connection_id and self.company_id != self.connection.company_id:
            raise ValidationError("The Tally connection must belong to the same company.")
        if self.rate < 0 or self.rate > 100:
            raise ValidationError({"rate": "GST rate must be between 0 and 100."})
        if self.effective_to and self.effective_to < self.effective_from:
            raise ValidationError({"effective_to": "Effective-to cannot precede effective-from."})
        if self.stock_master_id and self.stock_master.company_id != self.company_id:
            raise ValidationError("The stock master must belong to the same company.")
        if self.stock_group_id and self.stock_group.company_id != self.company_id:
            raise ValidationError("The stock group must belong to the same company.")

    def __str__(self):
        return f"{self.component} {self.rate}% from {self.effective_from}"


class TallyStockDeductionAuthorization(models.Model):
    """Explicit tenant-admin authorization for Tally inventory deduction.

    When invoice_representation is INVENTORY, importing into Tally may
    decrease Tally stock (including negative stock). This setting records
    explicit tenant-admin authorization, who authorized it, when, and
    why. It is connection-scoped and defaults to disabled. StockFlow
    stock is never modified by Tally synchronization.
    """

    company = models.ForeignKey(
        "business.Brand", on_delete=models.CASCADE, related_name="tally_stock_deduction_authorizations"
    )
    connection = models.ForeignKey(
        TallyCompanyConnection, on_delete=models.CASCADE, related_name="stock_deduction_authorizations"
    )
    is_authorized = models.BooleanField(default=False)
    authorized_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tally_stock_deduction_authorizations",
    )
    authorized_at = models.DateTimeField(null=True, blank=True)
    authorization_reason = models.TextField(
        blank=True, default="",
        help_text="Business justification for allowing Tally stock deduction.",
    )
    risk_acknowledged = models.BooleanField(
        default=False,
        help_text="Admin acknowledged that Tally stock may decrease, including negative stock.",
    )
    last_reviewed_at = models.DateTimeField(null=True, blank=True)
    last_reviewed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="tally_stock_deduction_reviews",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["company", "connection"],
                name="uniq_tally_stock_deduction_auth_company_connection",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "connection", "is_authorized"]),
        ]

    def __str__(self):
        return f"{self.connection.name or self.connection.external_id}: authorized={self.is_authorized}"


class TallyAgentGroupAssignment(models.Model):
    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.CASCADE,
        related_name="tally_group_assignments",
    )
    agent = models.ForeignKey(
        "agents.Agent",
        on_delete=models.CASCADE,
        related_name="tally_group_assignments",
    )
    group = models.ForeignKey(
        TallyLedgerGroup,
        on_delete=models.CASCADE,
        related_name="agent_assignments",
    )
    include_nested = models.BooleanField(default=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_tally_group_assignments",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["agent_id", "group__path"]
        constraints = [
            models.UniqueConstraint(fields=["group"], name="uniq_tally_group_owner"),
            models.UniqueConstraint(
                fields=["company", "agent", "group"],
                name="uniq_tally_assignment_company_agent_group",
            )
        ]
        indexes = [
            models.Index(fields=["company", "agent"]),
            models.Index(fields=["company", "group"]),
        ]

    def __str__(self):
        return f"{self.agent_id}:{self.group_id}"


class TallyManagementAudit(models.Model):
    ACTION_CHOICES = (
        ("CUSTOMER_MIGRATED", "Customer migration"),
        ("CUSTOMER_ROLLED_BACK", "Customer migration rollback"),
        ("LEDGER_LINKED", "Ledger linked"),
        ("LEDGER_UNLINKED", "Ledger unlinked"),
        ("LEDGER_MAPPING_CHANGED", "Ledger mapping changed"),
        ("GROUP_AGENT_ASSIGNED", "Group agent assigned"),
        ("GROUP_AGENT_REMOVED", "Group agent removed"),
        ("ACCOUNTING_CONFIG_UPDATED", "Accounting configuration updated"),
        ("ACCOUNTING_AUTO_CONFIGURED", "Accounting configuration auto-discovered"),
        ("ACCOUNTING_VALIDATED", "Accounting configuration validated"),
        ("STOCK_MASTER_AUTO_MATCHED", "Stock master auto-matched"),
        ("INVOICE_VALIDATED", "Invoice readiness validated"),
        ("MAPPING_RULE_CREATED", "Mapping rule created"),
        ("MAPPING_RULE_UPDATED", "Mapping rule updated"),
        ("MAPPING_RULE_DELETED", "Mapping rule deleted"),
        ("TAX_LEDGER_RULE_CREATED", "Tax ledger rule created"),
        ("TAX_LEDGER_RULE_UPDATED", "Tax ledger rule updated"),
        ("TAX_LEDGER_RULE_DELETED", "Tax ledger rule deleted"),
        ("TEST_COMPANY_CONFIGURED", "Test company authorization configured"),
    )

    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.CASCADE,
        related_name="tally_management_audits",
    )
    connection = models.ForeignKey(
        TallyCompanyConnection,
        on_delete=models.CASCADE,
        related_name="management_audits",
        null=True,
        blank=True,
    )
    action = models.CharField(max_length=32, choices=ACTION_CHOICES)
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="tally_management_audits",
    )
    ledger = models.ForeignKey(
        "TallyLedger",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="management_audits",
    )
    group = models.ForeignKey(
        TallyLedgerGroup,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="management_audits",
    )
    old_customer = models.ForeignKey(
        "customers.Customer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    new_customer = models.ForeignKey(
        "customers.Customer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    agent = models.ForeignKey(
        "agents.Agent",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="+",
    )
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["company", "-created_at"]),
            models.Index(fields=["connection", "-created_at"]),
        ]


class TallyOutstandingSnapshot(models.Model):
    STATUS_CHOICES = (
        ("PENDING", "Pending"),
        ("COMPLETE", "Complete"),
        ("FAILED", "Failed"),
        ("SUPERSEDED", "Superseded"),
    )

    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.CASCADE,
        related_name="tally_snapshots",
    )
    connection = models.ForeignKey(
        TallyCompanyConnection,
        on_delete=models.CASCADE,
        related_name="snapshots",
    )
    sync_run = models.OneToOneField(
        "TallySyncRun",
        on_delete=models.CASCADE,
        related_name="snapshot",
    )
    snapshot_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    reconciliation = models.JSONField(blank=True, default=dict)
    total_receivable = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    total_credit = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    currency = models.CharField(max_length=8, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["-snapshot_at"]
        indexes = [
            models.Index(fields=["company", "status", "-snapshot_at"]),
            models.Index(fields=["connection", "status", "-snapshot_at"]),
        ]

    def __str__(self):
        return f"{self.connection_id}:{self.snapshot_at}"


class TallyCustomerOutstanding(models.Model):
    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.CASCADE,
        related_name="tally_customer_outstandings",
    )
    snapshot = models.ForeignKey(
        TallyOutstandingSnapshot,
        on_delete=models.CASCADE,
        related_name="customer_outstandings",
    )
    ledger = models.ForeignKey(
        TallyLedger,
        on_delete=models.CASCADE,
        related_name="outstanding_lines",
    )
    customer = models.ForeignKey("customers.Customer", null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name="+")
    source_evidence = models.JSONField(default=dict, blank=True)
    signed_balance = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    receivable_amount = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    credit_amount = models.DecimalField(
        max_digits=18, decimal_places=2, null=True, blank=True
    )
    currency = models.CharField(max_length=8, blank=True, default="")
    last_synced_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["ledger__name"]
        constraints = [
            models.UniqueConstraint(
                fields=["snapshot", "ledger"],
                name="uniq_tally_outstanding_snapshot_ledger",
            ),
            models.CheckConstraint(
                condition=models.Q(receivable_amount__gte=0),
                name="tally_outstanding_receivable_non_negative",
            ),
            models.CheckConstraint(
                condition=models.Q(credit_amount__gte=0),
                name="tally_outstanding_credit_non_negative",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "snapshot"]),
            models.Index(fields=["ledger", "-last_synced_at"]),
        ]

    def __str__(self):
        return f"{self.ledger_id}:{self.signed_balance}"


class TallyBillOutstanding(models.Model):
    BALANCE_TYPE_CHOICES = (
        ("DEBIT", "Debit"),
        ("CREDIT", "Credit"),
    )

    snapshot = models.ForeignKey(
        TallyOutstandingSnapshot,
        on_delete=models.CASCADE,
        related_name="bills",
    )
    ledger = models.ForeignKey(
        TallyLedger,
        on_delete=models.CASCADE,
        related_name="outstanding_bills",
    )
    customer = models.ForeignKey("customers.Customer", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    source_evidence = models.JSONField(default=dict, blank=True)
    bill_reference = models.CharField(max_length=255)
    source_identity = models.CharField(max_length=255)
    bill_date = models.DateField(null=True, blank=True)
    due_date = models.DateField(null=True, blank=True)
    pending_amount = models.DecimalField(max_digits=18, decimal_places=2)
    balance_type = models.CharField(
        max_length=10, choices=BALANCE_TYPE_CHOICES, default="DEBIT"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["due_date", "bill_reference"]
        constraints = [
            models.UniqueConstraint(
                fields=["snapshot", "source_identity"],
                name="uniq_tally_bill_snapshot_source",
            )
        ]
        indexes = [
            models.Index(fields=["ledger", "due_date"]),
            models.Index(fields=["bill_date"]),
        ]

    def __str__(self):
        return self.bill_reference


class TallyVoucher(models.Model):
    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.CASCADE,
        related_name="tally_vouchers",
    )
    connection = models.ForeignKey(
        TallyCompanyConnection,
        on_delete=models.CASCADE,
        related_name="vouchers",
    )
    sync_run = models.ForeignKey(
        "TallySyncRun",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="vouchers",
    )
    external_id = models.CharField(max_length=255)
    alter_id = models.BigIntegerField(default=0)
    voucher_number = models.CharField(max_length=100, blank=True, default="")
    voucher_date = models.DateField(null=True, blank=True)
    voucher_type = models.CharField(max_length=100, blank=True, default="")
    narration = models.TextField(blank=True, default="")
    party_ledger_name = models.CharField(max_length=255, blank=True, default="")
    reference_number = models.CharField(max_length=255, blank=True, default="")
    is_cancelled = models.BooleanField(default=False)
    is_optional = models.BooleanField(null=True, blank=True, default=None)
    source_transport = models.CharField(max_length=10, blank=True, default="")
    raw_xml = models.TextField(blank=True, default="")
    last_seen_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-voucher_date", "voucher_number"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "external_id"],
                name="uniq_tally_voucher_connection_external",
            )
        ]
        indexes = [
            models.Index(fields=["company", "voucher_date"]),
            models.Index(fields=["connection", "voucher_date"]),
            models.Index(fields=["voucher_type"]),
        ]

    def __str__(self):
        return self.voucher_number or self.external_id


class TallyVoucherEntry(models.Model):
    voucher = models.ForeignKey(
        TallyVoucher,
        on_delete=models.CASCADE,
        related_name="entries",
    )
    line_index = models.PositiveIntegerField(default=0)
    ledger = models.ForeignKey(
        TallyLedger,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="voucher_entries",
    )
    ledger_name = models.CharField(max_length=255, blank=True, default="")
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)
    is_deemed_positive = models.BooleanField(default=False)
    bill_name = models.CharField(max_length=255, blank=True, default="")
    bill_credit_period = models.CharField(max_length=50, blank=True, default="")
    due_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ["voucher", "line_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["voucher", "line_index"],
                name="uniq_tally_voucher_entry_line",
            )
        ]
        indexes = [models.Index(fields=["ledger", "voucher"])]

    def __str__(self):
        return f"{self.voucher_id}:{self.line_index}"


class TallyVoucherBillAllocation(models.Model):
    entry = models.ForeignKey(
        TallyVoucherEntry,
        on_delete=models.CASCADE,
        related_name="bill_allocations",
    )
    line_index = models.PositiveIntegerField(default=0)
    bill_name = models.CharField(max_length=255, blank=True, default="")
    bill_type = models.CharField(max_length=50, blank=True, default="")
    amount = models.DecimalField(max_digits=18, decimal_places=2, null=True, blank=True)

    class Meta:
        ordering = ["entry", "line_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["entry", "line_index"],
                name="uniq_tally_voucher_allocation_line",
            )
        ]

    def __str__(self):
        return self.bill_name


class TallyVoucherBatch(models.Model):
    run = models.ForeignKey(
        "TallySyncRun",
        on_delete=models.CASCADE,
        related_name="voucher_batches",
    )
    batch_index = models.PositiveIntegerField()
    record_count = models.PositiveIntegerField()
    payload_hash = models.CharField(max_length=64)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["batch_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["run", "batch_index"],
                name="uniq_tally_voucher_batch_run_index",
            )
        ]

    def __str__(self):
        return f"{self.run_id}:{self.batch_index}"


class TallyVoucherVersion(models.Model):
    run = models.ForeignKey("TallySyncRun", null=True, on_delete=models.PROTECT, related_name="voucher_versions")
    voucher = models.ForeignKey(TallyVoucher, null=True, on_delete=models.PROTECT, related_name="versions")
    external_id = models.CharField(max_length=255)
    party_ledger = models.ForeignKey(TallyLedger, null=True, on_delete=models.SET_NULL, related_name="+")
    customer = models.ForeignKey("customers.Customer", null=True, on_delete=models.SET_NULL, related_name="+")
    disposition = models.CharField(max_length=12)
    evidence = models.JSONField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["run", "external_id"], name="uniq_tally_voucher_version_capture"),
            models.UniqueConstraint(fields=["voucher"], condition=models.Q(run__isnull=True),
                                    name="uniq_tally_voucher_retained_baseline"),
        ]


class TallySyncRun(models.Model):
    workspace_revision = models.PositiveBigIntegerField(null=True, editable=False)

    STATUS_CHOICES = (
        ("RUNNING", "Running"),
        ("COMPLETED", "Completed"),
        ("FAILED", "Failed"),
        ("SUPERSEDED", "Superseded"),
    )

    sync_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    company = models.ForeignKey(
        "business.Brand",
        on_delete=models.PROTECT,
        related_name="tally_sync_runs",
    )
    connection = models.ForeignKey(
        TallyCompanyConnection,
        on_delete=models.PROTECT,
        related_name="sync_runs",
    )
    agent = models.ForeignKey(
        TallyAgent,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="sync_runs",
    )
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="RUNNING")
    previous_connection_status = models.CharField(
        max_length=20,
        choices=STATUS_CHOICES,
        null=True,
        blank=True,
    )
    started_at = models.DateTimeField(default=timezone.now)
    completed_at = models.DateTimeField(null=True, blank=True)
    source_snapshot_at = models.DateTimeField()
    expected_batches = models.PositiveIntegerField(default=1)
    received_batches = models.PositiveIntegerField(default=0)
    total_ledger_count = models.PositiveIntegerField(default=0)
    received_ledger_count = models.PositiveIntegerField(default=0)
    expected_voucher_batches = models.PositiveIntegerField(default=0)
    received_voucher_batches = models.PositiveIntegerField(default=0)
    total_voucher_count = models.PositiveIntegerField(default=0)
    received_voucher_count = models.PositiveIntegerField(default=0)
    errors = models.JSONField(blank=True, default=list)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-source_snapshot_at", "-started_at"]
        indexes = [
            models.Index(fields=["company", "status", "-source_snapshot_at"]),
            models.Index(fields=["connection", "status", "-source_snapshot_at"]),
        ]

    def __str__(self):
        return str(self.sync_id)


class TallySyncRequest(models.Model):
    workspace_revision = models.PositiveBigIntegerField(null=True, editable=False)
    scheduling = models.JSONField(default=dict, blank=True, editable=False)

    STATUS_CHOICES = (
        ("QUEUED", "Queued"),
        ("CLAIMED", "Claimed"),
        ("COMPLETED", "Completed"),
        ("FAILED", "Failed"),
    )

    company = models.ForeignKey("business.Brand", on_delete=models.CASCADE, related_name="tally_sync_requests")
    connection = models.ForeignKey(TallyCompanyConnection, on_delete=models.CASCADE, related_name="sync_requests")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    status = models.CharField(max_length=16, choices=STATUS_CHOICES, default="QUEUED")
    requested_at = models.DateTimeField(auto_now_add=True)
    claimed_at = models.DateTimeField(null=True, blank=True)
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    claimed_by = models.CharField(max_length=255, blank=True, default="")
    completed_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True, default="")
    sync_run = models.ForeignKey("TallySyncRun", on_delete=models.SET_NULL, null=True, blank=True, related_name="requests")

    class Meta:
        ordering = ["requested_at"]
        indexes = [
            models.Index(fields=["connection", "status", "requested_at"]),
            models.Index(fields=["claim_expires_at"]),
        ]


class TallyFleetState(models.Model):
    connection = models.ForeignKey(TallyCompanyConnection, on_delete=models.PROTECT, related_name="fleet_states")
    workspace_revision = models.PositiveBigIntegerField()
    scope = models.JSONField(editable=False)
    installations = models.JSONField(default=dict, editable=False)
    pause = models.JSONField(default=dict, editable=False)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["connection", "workspace_revision"], name="unique_fleet_generation")]


class TallyInvoiceSyncJob(models.Model):
    workspace_revision = models.PositiveBigIntegerField(null=True, editable=False)

    JOB_TYPE_CHOICES = (
        ("STANDARD", "Standard outbound invoice"),
        ("TEST_IMPORT", "Controlled test import"),
    )
    STATUS_CHOICES = (
        ("MAPPING_REQUIRED", "Mapping required"),
        ("READY", "Ready"),
        ("QUEUED", "Queued"),
        ("CLAIMED", "Claimed"),
        ("PROCESSING", "Processing"),
        ("VALIDATION_ONLY", "Validation only"),
        ("SYNCED", "Synced"),
        ("OPTIONAL_PENDING", "Optional voucher pending finalization"),
        ("FAILED", "Failed"),
        ("NEEDS_REVIEW", "Needs review"),
    )
    OPTIONAL_VOUCHER_STATUS_CHOICES = (
        ("UNVERIFIED", "Unverified capability"),
        ("READBACK_VERIFIED", "Readback verified"),
        ("FINALIZED", "Finalized in ERP"),
        ("DISCARDED", "Discarded — no-write confirmed"),
    )
    INVOICE_MODE_CHOICES = (
        ("ACCOUNTING", "Accounting voucher"),
        ("INVENTORY", "Inventory voucher"),
    )
    EXPECTED_STATE_CHOICES = (
        ("REGULAR", "Regular sync"),
        ("OPTIONAL_PENDING", "Optional pending write"),
    )

    company = models.ForeignKey("business.Brand", on_delete=models.CASCADE, related_name="tally_invoice_jobs")
    connection = models.ForeignKey(TallyCompanyConnection, on_delete=models.CASCADE, related_name="invoice_jobs")
    order = models.ForeignKey("orders.Order", on_delete=models.PROTECT, related_name="tally_invoice_jobs")
    invoice = models.ForeignKey(
        "orders.DispatchInvoice",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="tally_sync_jobs",
    )
    customer = models.ForeignKey("customers.Customer", on_delete=models.PROTECT, related_name="tally_invoice_jobs")
    ledger = models.ForeignKey(TallyLedger, on_delete=models.PROTECT, null=True, blank=True, related_name="invoice_jobs")
    invoice_number = models.CharField(max_length=100)
    idempotency_key = models.CharField(max_length=160)
    invoice_snapshot = models.JSONField(default=dict)
    reconciliation_only = models.BooleanField(default=False)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default="MAPPING_REQUIRED")
    request_source = models.CharField(max_length=10, choices=[("MANUAL", "Manual"), ("AUTO", "Auto")], default="MANUAL")
    job_type = models.CharField(max_length=16, choices=JOB_TYPE_CHOICES, default="STANDARD")
    test_import_confirmed_at = models.DateTimeField(null=True, blank=True)
    reconciliation_status = models.CharField(max_length=24, blank=True, default="")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    claimed_by = models.CharField(max_length=255, blank=True, default="")
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    tally_voucher_identifier = models.CharField(max_length=255, blank=True, default="")
    tally_voucher_number = models.CharField(max_length=100, blank=True, default="")
    tally_voucher_date = models.DateField(null=True, blank=True)
    tally_response_status = models.CharField(max_length=255, blank=True, default="")
    reconciliation_details = models.JSONField(default=dict, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=64, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    rule_snapshot = models.JSONField(default=dict, blank=True)
    optional_voucher = models.CharField(
        max_length=255,
        blank=True,
        default="",
    )
    invoice_mode = models.CharField(
        max_length=20,
        blank=True,
        default="",
        choices=(
            ("STANDARD", "Standard"),
            ("OPTIONAL_VOUCHER", "Optional Voucher"),
            ("TEST_IMPORT", "Test Import"),
        ),
    )
    invoice_representation = models.CharField(max_length=12, blank=True, default="", choices=INVOICE_MODE_CHOICES)
    sync_intent = models.CharField(max_length=10, blank=True, default="REGULAR", choices=(("REGULAR", "Regular"), ("OPTIONAL", "Optional")))
    voucher_state = models.CharField(max_length=24, blank=True, default="UNKNOWN", choices=(("UNKNOWN", "Unknown"), ("OPTIONAL_PENDING", "Optional pending"), ("REGULAR_VERIFIED", "Regular verified")))
    # Retained for compatibility with the first R1.1 schema; use sync_intent instead.
    tally_is_optional = models.BooleanField(default=False)
    # Retained for compatibility with the first R1.1 schema; use voucher_state instead.
    expected_state = models.CharField(
        max_length=20,
        blank=True,
        default="",
        choices=EXPECTED_STATE_CHOICES,
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["connection", "idempotency_key"], name="uniq_tally_invoice_job_idempotency"),
        ]
        indexes = [
            models.Index(fields=["company", "status", "-created_at"]),
            models.Index(fields=["connection", "status", "-created_at"]),
        ]


class TallyInvoiceSyncAction(models.Model):
    job = models.ForeignKey(TallyInvoiceSyncJob, on_delete=models.CASCADE, related_name="actions")
    company = models.ForeignKey("business.Brand", on_delete=models.CASCADE)
    connection = models.ForeignKey(TallyCompanyConnection, on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=40)
    previous_status = models.CharField(max_length=24, blank=True, default="")
    new_status = models.CharField(max_length=24, blank=True, default="")
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["company", "-created_at"])]


class TallyLedgerSyncJob(models.Model):
    workspace_revision = models.PositiveBigIntegerField(null=True, editable=False)

    OPERATION_CHOICES = (
        ("CREATE", "Create ledger"),
        ("UPDATE", "Update ledger"),
    )
    STATUS_CHOICES = (
        ("VALIDATION_REQUIRED", "Validation required"),
        ("AWAITING_APPROVAL", "Awaiting approval"),
        ("APPROVED", "Approved"),
        ("QUEUED", "Queued"),
        ("CLAIMED", "Claimed"),
        ("PROCESSING", "Processing"),
        ("AWAITING_RECONCILIATION", "Awaiting reconciliation"),
        ("SYNCED_VERIFIED", "Synced and verified"),
        ("VALIDATION_ONLY", "Validation only"),
        ("NEEDS_REVIEW", "Needs review"),
        ("FAILED", "Failed"),
        ("UNKNOWN_OUTCOME", "Unknown outcome"),
    )
    JOB_TYPE_CHOICES = (
        ("STANDARD", "Standard outbound ledger"),
        ("TEST_IMPORT", "Controlled test import"),
    )

    company = models.ForeignKey("business.Brand", on_delete=models.CASCADE, related_name="tally_ledger_jobs")
    connection = models.ForeignKey(TallyCompanyConnection, on_delete=models.CASCADE, related_name="ledger_jobs")
    customer = models.ForeignKey("customers.Customer", on_delete=models.PROTECT, related_name="tally_ledger_jobs")
    ledger = models.ForeignKey(
        TallyLedger, on_delete=models.PROTECT, null=True, blank=True, related_name="sync_jobs"
    )
    operation = models.CharField(max_length=10, choices=OPERATION_CHOICES, default="CREATE")
    customer_name = models.CharField(max_length=255)
    gstin = models.CharField(max_length=20, blank=True, default="")
    idempotency_key = models.CharField(max_length=160)
    ledger_snapshot = models.JSONField(default=dict)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default="VALIDATION_REQUIRED")
    job_type = models.CharField(max_length=16, choices=JOB_TYPE_CHOICES, default="STANDARD")
    test_import_confirmed_at = models.DateTimeField(null=True, blank=True)
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="requested_tally_ledger_jobs",
    )
    approved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="approved_tally_ledger_jobs",
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    attempt_count = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    next_retry_at = models.DateTimeField(null=True, blank=True)
    claimed_by = models.CharField(max_length=255, blank=True, default="")
    claim_expires_at = models.DateTimeField(null=True, blank=True)
    tally_ledger_identifier = models.CharField(max_length=255, blank=True, default="")
    tally_response_status = models.CharField(max_length=255, blank=True, default="")
    reconciliation_details = models.JSONField(default=dict, blank=True)
    verified_at = models.DateTimeField(null=True, blank=True)
    error_code = models.CharField(max_length=64, blank=True, default="")
    error_message = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["connection", "idempotency_key"],
                name="uniq_tally_ledger_job_idempotency",
            ),
        ]
        indexes = [
            models.Index(fields=["company", "status", "-created_at"]),
            models.Index(fields=["connection", "status", "-created_at"]),
        ]


class TallyLedgerSyncAction(models.Model):
    job = models.ForeignKey(TallyLedgerSyncJob, on_delete=models.CASCADE, related_name="actions")
    company = models.ForeignKey("business.Brand", on_delete=models.CASCADE)
    connection = models.ForeignKey(TallyCompanyConnection, on_delete=models.CASCADE)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=40)
    previous_status = models.CharField(max_length=24, blank=True, default="")
    new_status = models.CharField(max_length=24, blank=True, default="")
    details = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["company", "-created_at"])]


class TallySyncBatch(models.Model):
    run = models.ForeignKey(
        TallySyncRun,
        on_delete=models.CASCADE,
        related_name="batches",
    )
    batch_index = models.PositiveIntegerField()
    record_count = models.PositiveIntegerField()
    payload_hash = models.CharField(max_length=64)
    master_page = models.JSONField(null=True, editable=False)
    received_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["batch_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["run", "batch_index"],
                name="uniq_tally_sync_batch_run_index",
            )
        ]

    def __str__(self):
        return f"{self.run_id}:{self.batch_index}"


class TallyMasterCheckpoint(models.Model):
    # Brand, dataset and observed company GUID are bound by the connection.
    connection = models.ForeignKey(TallyCompanyConnection, on_delete=models.PROTECT)
    workspace_revision = models.PositiveBigIntegerField()
    component = models.CharField(max_length=32)
    baseline = models.ForeignKey(TallySyncRun, on_delete=models.PROTECT, related_name="master_baselines")
    publication = models.ForeignKey(TallySyncRun, on_delete=models.PROTECT, related_name="master_publications")
    source = models.JSONField()
    cursor = models.PositiveBigIntegerField()
    evidence = models.JSONField(default=dict)
    digest = models.CharField(max_length=64)
    recovery_reason = models.CharField(max_length=64, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["connection", "workspace_revision", "component"], name="uniq_tally_master_checkpoint_scope",
        )]


class TallyFinancialCheckpoint(models.Model):
    connection = models.ForeignKey(TallyCompanyConnection, on_delete=models.PROTECT)
    workspace_revision = models.PositiveBigIntegerField()
    baseline = models.ForeignKey(TallySyncRun, on_delete=models.PROTECT, related_name="financial_baselines")
    publication = models.ForeignKey(TallySyncRun, on_delete=models.PROTECT, related_name="financial_publications")
    source = models.JSONField()
    cursor = models.PositiveBigIntegerField()
    record_count = models.PositiveBigIntegerField()
    manifest_digest = models.CharField(max_length=64)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=["connection", "workspace_revision"], name="uniq_tally_financial_checkpoint_scope",
        )]


# Register the diagnostic models with this Django application.
from . import incident_models  # noqa: E402, F401
