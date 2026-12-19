"""Source invalidations for administrator configuration writes."""

from django.db.models.signals import post_save
from django.dispatch import receiver

from .incidents import enqueue_work
from .models import TallyManagementAudit, TallyStockMasterConfiguration


@receiver(post_save, sender=TallyStockMasterConfiguration)
def queue_stock_mapping(sender, instance, **kwargs):
    if not kwargs.get("raw"):
        if instance.item_id:
            enqueue_work(instance.company_id, "item", instance.item_id)
        else:
            enqueue_work(instance.company_id, "sweep")


@receiver(post_save, sender=TallyManagementAudit)
def queue_accounting_setup(sender, instance, **kwargs):
    if not kwargs.get("raw") and instance.action == "ACCOUNTING_CONFIG_UPDATED":
        enqueue_work(instance.company_id, "accounting")
