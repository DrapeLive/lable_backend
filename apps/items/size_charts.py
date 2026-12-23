from collections import Counter

from django.db import transaction
from django.db.models import F
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from .models import ItemVariant, ItemVariantSize, SizeRange, StockAdjustment


def ranges_for_type(item_type):
    return list(item_type.ranges.filter(is_active=True))


def range_data(size_range, quantity=None):
    data = {
        "id": size_range.pk,
        "size": size_range.label,
        "piece_count": len(size_range.members),
    }
    if quantity is not None:
        data["quantity"] = quantity
    return data


def variant_ranges(variant, *, ranges=None, boost=None):
    if ranges is None:
        ranges = ranges_for_type(variant.item.item_type) if variant.item.item_type_id else []
    stock_rows = list(variant.sizes.all())
    quantities = {
        row.size: row.stock + (boost or {}).get((variant.pk, row.size), 0)
        for row in stock_rows
    }
    result = {"item_creation_sizes": [], "order_creation_sizes": []}
    for size_range in ranges:
        if not size_range.members:
            continue
        if size_range.use == SizeRange.Use.ORDER:
            quantity = min(quantities.get(member, 0) for member in size_range.members)
            result[f"{size_range.use}_creation_sizes"].append(
                range_data(size_range, quantity)
            )
        elif all(member in quantities for member in size_range.members):
            result[f"{size_range.use}_creation_sizes"].append(
                range_data(size_range, min(quantities[member] for member in size_range.members))
            )
    return {
        **result, "total_stock": sum(row.stock for row in stock_rows),
        "out_of_stock": not any(row["quantity"] > 0 for row in result["order_creation_sizes"]),
    }


def item_ranges(variants):
    result = {"item_creation_sizes": {}, "order_creation_sizes": {}}
    for variant in variants:
        for key, by_id in result.items():
            for size in variant.get(key, ()):
                if size["id"] not in by_id:
                    by_id[size["id"]] = dict(size)
                else:
                    by_id[size["id"]]["quantity"] += size["quantity"]
    return {key: list(by_id.values()) for key, by_id in result.items()}


def resolve_range(item, range_id, use):
    if not range_id or not item or not item.item_type_id or not item.brand_id:
        raise ValidationError({"size_range_id": "Configure an item type for this item first."})
    size_range = SizeRange.objects.filter(
        pk=range_id, item_type_id=item.item_type_id, item_type__brand_id=item.brand_id,
        is_active=True, use=use,
    ).first()
    if size_range is None:
        raise ValidationError({"size_range_id": "This range is unavailable for this item and operation."})
    return size_range


def apply_stock_changes(variant_id, changes, *, allow_create=False):
    """Apply a combined adjustment to each member inside the caller's transaction."""
    from .services import update_stock_status
    from apps.sync.events import record_change

    variant = ItemVariant.objects.select_for_update().select_related("item").get(pk=variant_id)
    rows = {
        row.size: row for row in ItemVariantSize.objects.select_for_update()
        .filter(item_variant_id=variant.pk, size__in=changes).order_by("pk")
    }
    if any(
        (size not in rows and not allow_create)
        or not 0 <= (rows[size].stock if size in rows else 0) + delta <= 2_147_483_647
        for size, delta in changes.items()
    ):
        raise ValidationError({"quantity": "The adjustment would leave stock outside the supported range."})
    now = timezone.now()
    for size, delta in changes.items():
        if size not in rows:
            ItemVariantSize.objects.create(item_variant=variant, size=size, stock=delta)
        elif delta:
            ItemVariantSize.objects.filter(pk=rows[size].pk).update(
                stock=F("stock") + delta, stock_updated_at=now,
            )
    if not update_stock_status(variant.item):
        record_change(variant.item.brand_id or 0, "item_variant", variant.pk, "updated")


def stock_new_variant(variant, sizes):
    changes = Counter()
    for entry in sizes:
        size_range = resolve_range(variant.item, entry["size_range_id"], SizeRange.Use.ITEM)
        for member in size_range.members:
            changes[member] += entry["quantity"]
    if changes:
        apply_stock_changes(variant.pk, changes, allow_create=True)


@transaction.atomic
def adjust_range(variant, size_range, quantity, operation):
    ItemVariant.objects.select_for_update().get(pk=variant.pk)
    adjustment, created = StockAdjustment.objects.get_or_create(
        variant=variant, operation=operation, defaults={"size_range": size_range, "quantity": quantity},
    )
    if not created:
        if adjustment.size_range_id != size_range.pk or adjustment.quantity != quantity:
            raise ValidationError({"operation": "This operation ID was used for another adjustment."})
        return
    apply_stock_changes(variant.pk, dict.fromkeys(size_range.members, quantity), allow_create=quantity >= 0)
