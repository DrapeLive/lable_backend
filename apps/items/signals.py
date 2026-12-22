from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from .media import delete_storage_file
from .models import ItemVariant, ItemVariantSize
from .services import touch_catalog, update_stock_status


@receiver(post_delete, sender=ItemVariant)
def delete_variant_image(sender, instance, **kwargs):
    if instance.image:
        delete_storage_file(instance.image.storage, instance.image.name)
    update_stock_status(instance.item)
    touch_catalog(instance.item)


@receiver(post_save, sender=ItemVariantSize)
def update_item_stock_status(sender, instance, **kwargs):
    """Update item's out_of_stock_since when stock changes."""
    item = instance.item_variant.item
    if update_stock_status(item):
        touch_catalog(item)
