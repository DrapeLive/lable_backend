from django.contrib.auth import get_user_model
from django.db import models
from django.utils.functional import cached_property

from apps.agents.models import Agent
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant
from transports.models import Transport


class Order(models.Model):
    draft_workspace_revision = models.PositiveBigIntegerField(null=True, editable=False)
    STATUS_CHOICES = (
        ("DRAFT", "Draft"),
        ("PENDING", "Pending"),
        ("EDITING", "Editing"),
        ("PACKED", "Packed"),
        ("DISPATCHED", "Dispatched"),
    )

    customer = models.ForeignKey(Customer, on_delete=models.PROTECT)
    dataset = models.ForeignKey(
        "business.CommercialDataset", on_delete=models.PROTECT, null=True, blank=True, editable=False,
    )
    agent = models.ForeignKey(Agent, on_delete=models.PROTECT, null=True)
    created_by = models.ForeignKey(
        get_user_model(),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="created_orders",
    )
    split_from = models.ForeignKey(
        "self",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="split_orders",
    )

    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="DRAFT")

    expected_delivery_date = models.DateField(null=True, blank=True)
    preferred_transport = models.ForeignKey(
        Transport,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="orders",
    )
    transport_company = models.ForeignKey(
        Transport,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="dispatched_orders",
    )
    lr_number = models.CharField(max_length=50, blank=True, default="")

    reservation_snapshot = models.JSONField(default=list, blank=True)
    editing_started_at = models.DateTimeField(null=True, blank=True)
    previous_edit_status = models.CharField(
        max_length=20, blank=True, null=True
    )
    notes = models.CharField(max_length=200, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    dispatched_at = models.DateTimeField(null=True, blank=True)

    @cached_property
    def dispatch_invoice(self):
        return self.shipment_invoices.order_by("-sequence").first()

    def __str__(self):
        return f"Order #{self.id}"


class LocalOrderSubmission(models.Model):
    actor = models.ForeignKey(get_user_model(), on_delete=models.CASCADE)
    operation = models.UUIDField()
    workspace = models.CharField(max_length=64)
    payload_digest = models.CharField(max_length=64)
    order_id = models.PositiveBigIntegerField(null=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["actor", "operation"], name="unique_local_order_submission"),
        ]


class OrderLog(models.Model):
    ACTION_CHOICES = (
        ("ITEM_DELETED", "Item Deleted"),
        ("ORDER_DELETED", "Order Deleted"),
        ("ORDER_EDITED", "Order Edited"),
        ("DISPATCHED", "Dispatched"),
        ("PARTIAL_DISPATCH", "Partial Dispatch"),
        ("EDIT_STARTED", "Edit Started"),
        ("EDIT_SAVED", "Edit Saved"),
        ("EDIT_CANCELLED", "Edit Cancelled"),
    )

    order = models.ForeignKey(Order, on_delete=models.CASCADE, related_name="logs")
    action = models.CharField(max_length=20, choices=ACTION_CHOICES)
    details = models.JSONField(default=dict, blank=True)
    performed_by = models.ForeignKey(
        get_user_model(), on_delete=models.SET_NULL, null=True, blank=True
    )
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return f"Order #{self.order_id} - {self.action}"


class OrderItem(models.Model):
    order = models.ForeignKey(Order, related_name="items", on_delete=models.CASCADE)

    item = models.ForeignKey(Item, on_delete=models.SET_NULL, null=True, blank=True)

    variant = models.ForeignKey(
        ItemVariant, on_delete=models.SET_NULL, null=True, blank=True
    )

    size_group = models.CharField(max_length=80, default="NONE")
    item_type = models.CharField(max_length=60, default="gents")
    size_range = models.ForeignKey("items.SizeRange", null=True, blank=True, on_delete=models.PROTECT)
    size_members = models.JSONField(default=list, blank=True)
    pieces_per_set = models.PositiveIntegerField(null=True, blank=True)

    item_name = models.CharField(max_length=100, default="Unknown Item")
    item_price = models.DecimalField(max_digits=10, decimal_places=2, default=0)
    variant_image = models.URLField(null=True, blank=True)
    size = models.CharField(max_length=10, default="")

    quantity = models.PositiveIntegerField()

    # True when this line currently holds warehouse stock. Draft lines reserve
    # on creation; legacy drafts are backfilled at placement instead.
    stock_reserved = models.BooleanField(default=False)

    packed_quantity = models.PositiveIntegerField(default=0)

    def __str__(self):
        return f"{self.item_name} x {self.quantity}"


class UserViewedOrder(models.Model):
    user = models.ForeignKey(get_user_model(), on_delete=models.CASCADE)
    order = models.ForeignKey(Order, on_delete=models.CASCADE)
    viewed_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [["user", "order"]]
        ordering = ["-viewed_at"]

    def __str__(self):
        return f"User {self.user_id} viewed Order #{self.order_id}"


class DispatchInvoice(models.Model):
    REVIEW_STATUS_CHOICES = (
        ("AWAITING_REVIEW", "Awaiting review"),
        ("APPROVED", "Approved"),
        ("REJECTED", "Rejected"),
        ("NEEDS_CORRECTION", "Needs correction"),
    )

    original_order = models.ForeignKey(
        Order, on_delete=models.PROTECT, related_name="dispatch_invoices"
    )
    dispatch_order = models.ForeignKey(
        Order, on_delete=models.PROTECT, related_name="shipment_invoices"
    )
    customer = models.ForeignKey(Customer, on_delete=models.PROTECT)
    dataset = models.ForeignKey(
        "business.CommercialDataset", on_delete=models.PROTECT, null=True, blank=True, editable=False,
    )
    invoice_number = models.CharField(max_length=100, unique=True)
    sequence = models.PositiveIntegerField()
    item_snapshot = models.JSONField(default=list)
    subtotal = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    discount = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    tax = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    total = models.DecimalField(max_digits=18, decimal_places=2, default=0)
    dispatched_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    review_status = models.CharField(
        max_length=24, choices=REVIEW_STATUS_CHOICES, default="AWAITING_REVIEW"
    )
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_by = models.ForeignKey(
        get_user_model(),
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="approved_dispatch_invoices",
    )
    gst_registration_type = models.CharField(max_length=32, blank=True, default="")
    gst_treatment = models.CharField(max_length=24, blank=True, default="")
    intra_state = models.BooleanField(null=True, blank=True)
    place_of_supply = models.CharField(max_length=100, blank=True, default="")
    place_of_supply_code = models.CharField(max_length=8, blank=True, default="")
    supply_classification = models.CharField(max_length=24, blank=True, default="")
    approved_tally_snapshot = models.JSONField(
        default=dict, blank=True, editable=False
    )

    class Meta:
        ordering = ["original_order_id", "sequence"]
        constraints = [
            models.UniqueConstraint(
                fields=["original_order", "sequence"],
                name="uniq_dispatch_invoice_order_sequence",
            )
        ]

    def __str__(self):
        return f"DispatchInvoice #{self.pk} ({self.invoice_number})"


class DispatchInvoiceAudit(models.Model):
    invoice = models.ForeignKey(
        DispatchInvoice, on_delete=models.CASCADE, related_name="audit_events"
    )
    actor = models.ForeignKey(
        get_user_model(), on_delete=models.SET_NULL, null=True, blank=True
    )
    action = models.CharField(max_length=32)
    old_status = models.CharField(max_length=24, blank=True, default="")
    new_status = models.CharField(max_length=24, blank=True, default="")
    details = models.JSONField(blank=True, default=dict)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Audit({self.invoice_id}) {self.action} at {self.created_at}"
