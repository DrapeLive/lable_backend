import os
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from .models import ItemVariant, ItemVariantSize
from .services import touch_catalog, update_stock_status


@receiver(post_delete, sender=ItemVariant)
def delete_variant_image(sender, instance, **kwargs):
    if instance.image:
        if hasattr(instance.image, 'path') and instance.image.path:
            file_path = instance.image.path
            if os.path.isfile(file_path):
                os.remove(file_path)
    update_stock_status(instance.item)
    touch_catalog(instance.item)


@receiver(post_save, sender=ItemVariantSize)
def update_item_stock_status(sender, instance, **kwargs):
    """Update item's out_of_stock_since when stock changes."""
    item = instance.item_variant.item
    if update_stock_status(item):
        touch_catalog(item)
