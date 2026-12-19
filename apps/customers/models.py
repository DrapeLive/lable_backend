from django.db import models

from apps.agents.models import Agent
from transports.models import Transport


class Customer(models.Model):
    company = models.ForeignKey("business.Brand", on_delete=models.PROTECT, null=True, blank=True)
    dataset = models.ForeignKey(
        "business.CommercialDataset", on_delete=models.PROTECT, null=True, blank=True, editable=False,
    )
    source = models.CharField(max_length=6, choices=[("LEGACY", "Legacy"), ("TALLY", "Tally")], default="LEGACY")
    deleted_reason = models.TextField(blank=True, default="")
    tally_ledger = models.OneToOneField("tally.TallyLedger", on_delete=models.PROTECT,
        null=True, blank=True, related_name="imported_customer")
    tally_ancestry = models.JSONField(default=list, blank=True)
    tally_synced_at = models.DateTimeField(null=True, blank=True)
    import_status = models.CharField(max_length=16, default="", blank=True,
        choices=[("ACTIVE", "Active"), ("REVIEW", "Review required"), ("MISSING", "Missing from complete sync")])
    email = models.EmailField(blank=True, default="")
    name = models.CharField(max_length=255)
    address = models.TextField(blank=True)
    contact = models.CharField(max_length=20, blank=True, default="")
    whatsapp_opt_in = models.BooleanField(default=False)
    gst = models.CharField(max_length=20, blank=True, default="")
    state = models.CharField(max_length=100, blank=True, default="")
    state_code = models.CharField(max_length=8, blank=True, default="")
    country = models.CharField(max_length=8, blank=True, default="IN")
    pincode = models.CharField(max_length=20, blank=True, default="")
    pan = models.CharField(max_length=20, blank=True, default="")
    gst_registration_type = models.CharField(
        max_length=32, blank=True, default="",
        choices=[
            ("REGULAR", "Regular"),
            ("COMPOSITION", "Composition"),
            ("UNREGISTERED", "Unregistered"),
            ("COMPOSITION_UNREGISTERED", "Composition (unregistered)"),
            ("CONSUMER", "Consumer"),
            ("OTHER", "Other"),
        ],
    )
    place_of_supply = models.CharField(max_length=100, blank=True, default="")
    place_of_supply_code = models.CharField(max_length=8, blank=True, default="")
    supply_classification = models.CharField(
        max_length=24, blank=True, default="",
        choices=[
            ("DOMESTIC", "Domestic"),
            ("EXPORT", "Export"),
            ("SEZ", "SEZ"),
            ("OTHER", "Other"),
        ],
    )
    gst_treatment = models.CharField(
        max_length=24, blank=True, default="",
        choices=[
            ("TAXABLE", "Taxable"),
            ("UNREGISTERED", "Unregistered"),
            ("EXEMPT", "Exempt"),
            ("NIL", "Nil-rated"),
            ("COMPOSITION", "Composition"),
        ],
    )
    agent = models.ForeignKey(Agent, on_delete=models.PROTECT, related_name="customers", null=True)
    preferred_transport = models.ForeignKey(Transport, on_delete=models.SET_NULL, null=True, blank=True, related_name="customers")
    is_active = models.BooleanField(default=True)
    deactivated_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return self.name
