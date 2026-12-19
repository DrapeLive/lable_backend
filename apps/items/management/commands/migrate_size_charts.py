from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.db.models import Q

from apps.business.datasets import commercial_operation
from apps.business.models import Brand
from apps.items.models import Item, ItemType, ItemVariantSize, SizeRange
from apps.items.services import touch_catalog
from apps.items.views import ITEM_CREATION_SIZES_BY_TYPE, ORDER_CREATION_SIZES_BY_TYPE
from apps.orders.models import Order, OrderItem
from apps.orders.utils import SIZE_MAPPING, get_piece_count


LEGACY_MEMBERS = {
    "20-24": ["20", "22", "24"],
    "26-30": ["26", "28", "30"],
    "32-36": ["32", "34", "36"],
    "M,L,XL": ["M", "L", "XL"],
}


def expand_member(label):
    return LEGACY_MEMBERS.get(label, [label])


def expand_range(item_type, label):
    return list(dict.fromkeys(
        member for group in SIZE_MAPPING[item_type].get(label, [label]) for member in expand_member(group)
    ))


class Command(BaseCommand):
    help = "Rehearse or migrate legacy size charts for one company. Rehearsal is the default."

    def add_arguments(self, parser):
        parser.add_argument("--company", type=int, required=True)
        parser.add_argument("--apply", action="store_true")

    @transaction.atomic
    def handle(self, *args, **options):
        company = Brand.objects.filter(pk=options["company"]).first()
        if company is None:
            raise CommandError("Company does not exist.")
        with commercial_operation(company.pk, allow_paused=True):
            items = list(Item.objects.filter(brand=company, item_type__isnull=True).order_by("pk"))
            if not items:
                self.stdout.write("No legacy items to migrate.")
                return
            variants = ItemVariantSize.objects.filter(
                item_variant__item__in=items,
            ).select_related("item_variant__item").order_by("pk")
            quantities = defaultdict(dict)
            labels = defaultdict(set)
            snapshot_lines = {}
            errors = []
            for item in items:
                if item.type not in SIZE_MAPPING:
                    errors.append(f"Item {item.pk} has unknown legacy type {item.type!r}.")
            known_members = {
                code: {
                    size for groups in ranges.values() for label in groups
                    for size in [label, *expand_member(label)]
                }
                for code, ranges in SIZE_MAPPING.items()
            }
            for row in variants:
                item_type = row.item_variant.item.type
                if item_type not in SIZE_MAPPING:
                    continue
                if row.size not in known_members[item_type]:
                    errors.append(f"Variant {row.item_variant_id} has unknown legacy stock label {row.size!r}.")
                    continue
                labels[item_type].update(expand_member(row.size))
                stock = quantities[row.item_variant_id]
                for member in expand_member(row.size):
                    if member in stock and stock[member] != row.stock:
                        errors.append(f"Variant {row.item_variant_id} has conflicting stock for {member!r}.")
                    stock[member] = row.stock
            lines = OrderItem.objects.filter(item__in=items).select_related("order", "item")
            for line in lines:
                if line.item_type not in SIZE_MAPPING or (
                    line.size_group not in SIZE_MAPPING[line.item_type]
                    and line.order.status != "DISPATCHED"
                ):
                    errors.append(f"Order line {line.pk} has an unresolved range {line.size_group!r}.")
                    continue
                members = expand_range(line.item_type, line.size_group)
                if line.stock_reserved and line.order.status != "DISPATCHED" and (
                    line.variant_id is None or not set(members).issubset(quantities[line.variant_id])
                ):
                    errors.append(f"Order line {line.pk} has reserved stock without matching inventory rows.")
                snapshot_lines[line.pk] = members
            editing = list(Order.objects.filter(
                status="EDITING", reservation_snapshot__isnull=False,
            ).filter(
                Q(customer__company=company) | Q(customer__company__isnull=True, agent__user__brand=company),
            ).order_by("pk"))
            for order in editing:
                for snapshot in order.reservation_snapshot:
                    item_type = snapshot["item_type"]
                    if item_type not in SIZE_MAPPING or snapshot["size_group"] not in SIZE_MAPPING[item_type]:
                        errors.append(f"Order {order.pk} has a snapshot range that requires review.")
                        continue
                    members = expand_range(item_type, snapshot["size_group"])
                    if not set(members).issubset(quantities.get(snapshot["variant_id"], {})):
                        errors.append(f"Order {order.pk} has a snapshot without matching stock.")
            if errors:
                raise CommandError("\n".join(errors[:30]) + f"\nTotal unresolved records: {len(errors)}")
            self.stdout.write(f"{len(items)} items, {len(quantities)} variants, {len(snapshot_lines)} order lines.")
            if not options["apply"]:
                return
            configured = {}
            for code in {item.type for item in items}:
                item_ranges = list(dict.fromkeys([
                    *ITEM_CREATION_SIZES_BY_TYPE[code],
                    *(group for groups in SIZE_MAPPING[code].values() for group in groups),
                ]))
                order_ranges = ORDER_CREATION_SIZES_BY_TYPE[code]
                sizes = sorted(labels[code].union(
                    member for label in [*item_ranges, *order_ranges] for member in expand_range(code, label)
                ))
                if ItemType.objects.filter(brand=company, code=code).exists():
                    raise CommandError(f"Company already has a configured {code!r} chart. Review before migration.")
                item_type = ItemType.objects.create(brand=company, code=code, name=code.title(), sizes=sizes)
                order_ids = {}
                for use, ranges in ((SizeRange.Use.ITEM, item_ranges), (SizeRange.Use.ORDER, order_ranges)):
                    for position, label in enumerate(ranges):
                        row = SizeRange.objects.create(
                            item_type=item_type, use=use, label=label,
                            members=expand_range(code, label), position=position,
                        )
                        if use == SizeRange.Use.ORDER:
                            order_ids[label] = row.pk
                configured[code] = item_type, order_ids
            ItemVariantSize.objects.filter(item_variant_id__in=quantities).delete()
            ItemVariantSize.objects.bulk_create([
                ItemVariantSize(item_variant_id=variant_id, size=size, stock=quantity)
                for variant_id, sizes in quantities.items() for size, quantity in sizes.items()
            ])
            for line in lines:
                if line.pk not in snapshot_lines:
                    continue
                _, range_ids = configured[line.item_type]
                line.size_range_id = range_ids.get(line.size_group)
                line.size_members = snapshot_lines[line.pk]
                line.pieces_per_set = get_piece_count(line.size_group, line.item_type)
                line.save(update_fields=["size_range", "size_members", "pieces_per_set"])
            for order in editing:
                for snapshot in order.reservation_snapshot:
                    code = snapshot["item_type"]
                    if code not in configured:
                        continue
                    snapshot["size_range_id"] = configured[code][1].get(snapshot["size_group"])
                    snapshot["size_members"] = expand_range(code, snapshot["size_group"])
                    snapshot["pieces_per_set"] = get_piece_count(snapshot["size_group"], code)
                order.save(update_fields=["reservation_snapshot"])
            for item in items:
                Item.objects.filter(pk=item.pk).update(item_type=configured[item.type][0])
                touch_catalog(item)
            Brand.objects.filter(pk=company.pk).update(range_protocol_required=True)
            self.stdout.write(self.style.SUCCESS("Company size charts migrated."))
