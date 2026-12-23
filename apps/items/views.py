from contextlib import contextmanager
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q, Sum
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework import serializers
from django.shortcuts import get_object_or_404
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet

from drf_spectacular.utils import OpenApiTypes, extend_schema

from apps.items.media import variant_media_url
from apps.accounts.permissions import IsCompanyOperator, IsAgentOrAdmin, admin_business, check_admin_pin
from apps.accounts.staff_access import StaffAccessMixin
from apps.agents.models import Agent, AgentItem
from apps.business.commercial_views import CommercialWriteMixin
from apps.business.datasets import commercial_operation
from apps.business.models import Brand
from apps.orders.models import OrderItem
from apps.orders.utils import PIECE_COUNT, SIZE_MAPPING
from apps.sync.events import defer_publication_changes, flush_publication_changes, pruned_through, tail_cursor
from apps.sync.models import SyncChange

from .models import Item, ItemCategory, ItemType, ItemVariant, ItemVariantSize, SizeRange
from .size_charts import adjust_range, item_ranges, ranges_for_type, resolve_range, variant_ranges
from .catalogue_sync import catalogue_page
from .serializers import (
    CreateItemSerializer,
    CustomerRequirementSerializer,
    ItemCategorySerializer,
    ItemSerializer,
    ItemVariantSerializer,
    UpdateItemSerializer,
)
from .services import delete_item_keep_history

ITEM_CREATION_SIZES_BY_TYPE = {
    "gents": [
        "S,M,L,XL,XXL",
        "S,M,L,XL",
        "M,L,XL,XXL",
        "M,L,XL",
    ],
    "kids": [
        "20-24",
        "26-36",
        "38",
    ],
}

ORDER_CREATION_SIZES_BY_TYPE = {
    "gents": [
        "S,M,L,XL,XXL",
        "S,M,L,XL",
        "M,L,XL,XXL",
        "M,L,XL",
    ],
    "kids": [
        "20-24",
        "20-36",
        "20-30",
        "26-36",
        "32-36",
        "20-38",
        "26-38",
        "32-38",
    ],
}


def get_agent_reservation_boost(user):
    """Return {(variant_id, size): qty} the agent can additionally see as available
    because of their currently-EDITING orders."""
    boost = {}
    if not hasattr(user, "role") or user.role != "AGENT":
        return boost

    from apps.orders.views import tenant_orders

    editing_orders = tenant_orders(user).filter(agent__user=user, status="EDITING")
    for order in editing_orders:
        for snap in order.reservation_snapshot:
            item_type = snap["item_type"]
            if item_type not in SIZE_MAPPING:
                continue
            size_group = snap["size_group"]
            if size_group not in SIZE_MAPPING[item_type]:
                continue
            variant_id = snap["variant_id"]
            qty = snap["quantity"]
            for size in SIZE_MAPPING[item_type][size_group]:
                key = (variant_id, size)
                boost[key] = boost.get(key, 0) + qty
    return boost


def _tenant_catalog(qs, user):
    if user.is_superuser and user.role == "ADMIN" and user.brand_id is None:
        return qs
    if user.brand_id is None:
        return qs.none()
    field = "item__brand_id" if qs.model is ItemVariant else "brand_id"
    return qs.filter(**{field: user.brand_id})


def filter_items_by_business(qs, user):
    qs = _tenant_catalog(qs, user)
    biz = admin_business(user)
    field = "item__type" if qs.model is ItemVariant else "type"
    return qs.filter(**{field: biz}) if biz else qs


def _visible_order_lines(user):
    from apps.orders.views import tenant_orders

    orders = tenant_orders(user)
    if user.role == "AGENT":
        orders = orders.filter(agent__user=user)
    return OrderItem.objects.filter(order__in=orders)


def _clamp_int(raw, default, lo, hi):
    try:
        val = int(raw)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, val))


def _sync_total_stock(qs):
    return (
        ItemVariantSize.objects.filter(item_variant__item__in=qs, item_variant__item__item_type__isnull=True)
        .aggregate(total=Sum("stock"))["total"]
        or 0
    )


def _sync_items_payload(request, qs, page, page_size, *, variants=None):
    """Build sync item entries for a page of ``qs`` (constant query count)."""
    start = (page - 1) * page_size
    end = start + page_size
    items = []
    qs = qs.select_related("item_type").order_by("id")[start:end].prefetch_related(
        "variants__sizes" if variants is None else Prefetch("variants", queryset=variants, to_attr="sync_variants")
    )
    for item in qs:
        rows = item.variants.all() if variants is None else item.sync_variants
        first = min(rows, key=lambda variant: variant.pk, default=None)
        revision = item.catalog_updated_at
        if item.item_type_id:
            revision = max(
                (size.stock_updated_at for variant in rows for size in variant.sizes.all()),
                default=revision,
            )
            revision = max(revision, item.catalog_updated_at)
        items.append(
            {
                "id": item.id,
                "rev": revision.isoformat(),
                "name": item.name,
                "type": item.type,
                "category": item.category,
                "item_type_id": item.item_type_id,
                "size_chart_name": item.item_type.name if item.item_type_id else None,
                **({"description": item.description} if variants is not None else {}),
                "fabric": item.fabric,
                "price": str(item.price),
                "thumb": (
                    variant_media_url(request, first.image.url)
                    if first is not None and first.image
                    else None
                ),
                "out_of_stock_since": (
                    item.out_of_stock_since.isoformat()
                    if item.out_of_stock_since
                    else None
                ),
                "variants": [
                    {
                        "id": variant.id,
                        "qr_code": str(variant.qr_code) if variant.qr_code else None,
                        "display_order": variant.display_order,
                        "image": (
                            variant_media_url(request, variant.image.url)
                            if variant.image
                            else None
                        ),
                        **(variant_ranges(variant) if item.item_type_id else {"sizes": [
                            {"id": s.id, "size": s.size, "stock": s.stock}
                            for s in variant.sizes.all()
                        ]}),
                    }
                    for variant in rows
                ],
            }
        )
    return items


def _sync_stock_payload(size_ids, active_ids):
    rows = ItemVariantSize.objects.filter(
        id__in=size_ids,
        item_variant__item__in=active_ids,
        item_variant__item__item_type__isnull=True,
    ).values_list("id", "size", "stock")
    return [{"id": rid, "size": sz, "stock": st} for rid, sz, st in rows]


class InventoryWriteMixin(CommercialWriteMixin):
    @contextmanager
    def commercial_scope(self, request):
        brand_id = request.user.brand_id
        with commercial_operation(brand_id, lane="orders", allow_paused=True) as context:
            with defer_publication_changes(brand_id):
                yield context

    def commercial_write(self, request):
        return bool(request.user.brand_id) and super().commercial_write(request)

    def workspace_precondition(self, request):
        return False  # The physical catalog is Brand-owned across commercial generations.


class ItemViewSet(StaffAccessMixin, InventoryWriteMixin, ModelViewSet):
    queryset = Item.objects.select_related("item_type").prefetch_related("variants__sizes").all()
    serializer_class = ItemSerializer
    staff_access_rules = {
        "list": ["stock.view"],
        "retrieve": ["stock.view"],
        "create": ["stock.create"],
        "update": ["stock.edit"],
        "partial_update": ["stock.edit"],
        "destroy": ["stock.delete"],
        "variant_stock": ["stock.edit"],
        "get_stock_list": ["stock.view"],
        "order_options": ["stock.view", "orders.view", "orders.create", "orders.edit"],
        "items_sync": ["stock.view"],
        "get_by_qr": ["stock.view", "orders.view", "orders.create", "orders.edit"],
        "get_archived": ["stock.view"],
        "check_out_of_stock": ["stock.view", "orders.view", "orders.create", "orders.edit"],
        "customer_requirements": ["orders.view", "stock.view"],
    }

    def get_permissions(self):
        if self.action == "items_sync":
            return [IsAgentOrAdmin()] if self.request.query_params.get("protocol") == "2" else [IsCompanyOperator()]
        if self.request.method in ["POST", "PUT", "PATCH", "DELETE"]:
            return [IsCompanyOperator()]
        return [IsAuthenticated()]

    def get_queryset(self):
        cutoff = timezone.now() - timedelta(days=settings.ARCHIVE_AFTER_DAYS)
        user = self.request.user
        variants = ItemVariant.objects.prefetch_related("sizes")
        items = Item.objects.select_related("item_type")
        if user.role == "AGENT":
            assigned = AgentItem.objects.filter(agent__user=user, agent__is_active=True)
            items = items.filter(pk__in=assigned.values("variant__item_id"))
            variants = variants.filter(pk__in=assigned.values("variant_id"))
        return (
            filter_items_by_business(
                items.prefetch_related(Prefetch("variants", queryset=variants)),
                user,
            )
            .filter(is_deleted=False)
            .exclude(out_of_stock_since__isnull=False, out_of_stock_since__lte=cutoff)
            .order_by("-id")
        )

    def get_serializer_class(self):
        if self.action == "create":
            return CreateItemSerializer
        if self.action in ["update", "partial_update"]:
            return UpdateItemSerializer
        return ItemSerializer

    def destroy(self, request, *args, **kwargs):
        pin_error = check_admin_pin(request)
        if pin_error:
            return pin_error
        instance = self.get_object()
        delete_item_keep_history(instance)
        return Response(status=status.HTTP_204_NO_CONTENT)


    @action(detail=True, methods=["post"], url_path="variant-stock")
    def variant_stock(self, request, pk=None):
        item = self.get_object()
        serializer = StockAdjustmentInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        variant = get_object_or_404(item.variants, pk=data["variant_id"])
        size_range = resolve_range(item, data["size_range_id"], SizeRange.Use.ITEM)
        adjust_range(variant, size_range, data["quantity"], data["operation"])
        return Response(variant_ranges(ItemVariant.objects.get(pk=variant.pk)))

    @action(detail=False, methods=["get"], url_path="stock-list")
    def get_stock_list(self, request):
        return self._stock_list_payload(request)

    @action(detail=False, methods=["get"], url_path="order-options")
    def order_options(self, request):
        """Stock choices for order forms (includes users without Stock access)."""
        return self._stock_list_payload(request)

    def _stock_list_payload(self, request):
        variants = ItemVariant.objects.order_by("id").prefetch_related("sizes")
        items = (
            filter_items_by_business(
                Item.objects.all(),
                request.user,
            )
            .filter(is_deleted=False)
            .select_related("item_type")
            .order_by("-id")
        )
        if request.user.role == "AGENT":
            assigned = AgentItem.objects.filter(agent__user=request.user, agent__is_active=True)
            items = items.filter(pk__in=assigned.values("variant__item_id"))
            variants = variants.filter(pk__in=assigned.values("variant_id"))
        item_id = request.query_params.get("item")
        if item_id is not None:
            if not item_id.isascii() or not item_id.isdecimal() or len(item_id) > 18:
                return Response({"detail": "Use a valid item ID."}, status=400)
            items = items.filter(pk=int(item_id))
        items = items.prefetch_related(Prefetch("variants", queryset=variants, to_attr="stock_variants"))

        boost = get_agent_reservation_boost(request.user)

        result = []
        for item in items:
            variants = []
            total_pieces = 0
            configured_ranges = ranges_for_type(item.item_type) if item.item_type_id else []
            legacy_piece_counts = PIECE_COUNT.get(item.type, {})
            for variant in item.stock_variants:
                if item.item_type_id:
                    stock = variant_ranges(variant, ranges=configured_ranges)
                    total_pieces += stock["total_stock"]
                    variants.append({
                        "id": variant.pk, "qr_code": str(variant.qr_code),
                        "image": variant_media_url(request, variant.image.url) if variant.image else None,
                        "display_order": variant.display_order,
                        **stock,
                    })
                    continue
                sizes = [
                    {
                        "id": s.pk,
                        "size_range": s.size,
                        "stock": s.stock + boost.get((variant.id, s.size), 0),
                    }
                    for s in variant.sizes.all()
                ]
                total_pieces += sum(
                    size["stock"] * legacy_piece_counts.get(size["size_range"], size["size_range"].count(",") + 1)
                    for size in sizes
                )
                variants.append(
                    {
                        "id": variant.id,
                        "qr_code": str(variant.qr_code) if variant.qr_code else None,
                        "image": variant_media_url(request, variant.image.url)
                        if variant.image
                        else None,
                        "sizes": sizes,
                        "total_stock": sum(s["stock"] for s in sizes),
                        "display_order": variant.display_order,
                    }
                )

            result.append(
                {
                    "id": item.id,
                    "name": item.name,
                    "type": item.type,
                    "category": item.category,
                    "item_type_id": item.item_type_id,
                    "size_chart_name": item.item_type.name if item.item_type_id else None,
                    "fabric": item.fabric,
                    "price": str(item.price),
                    "inventory_totals": {
                        "stock": sum(variant["total_stock"] for variant in variants),
                        "pieces": total_pieces,
                        "value": str(item.price * total_pieces),
                    },
                    "image": variants[0]["image"] if variants else None,
                    "variants": variants,
                    **(item_ranges(variants) if item.item_type_id else {}),
                }
            )

        return Response(result)

    @extend_schema(
        summary="Incremental sync feed for the mobile Inventory screen",
        description=(
            "Accepts an opaque cursor (?since=<cursor>) and returns either a delta "
            " (catalog items, stock rows and removed ids since the cursor) or a "
            "full snapshot (bootstrap / pruned-log / too-many-deltas). "
            "The cursor is the durable change-log sequence, which is ordered by "
            "commit, so concurrent or same-timestamp writes are never skipped. "
            "A legacy ISO timestamp cursor triggers one full snapshot. "
            "Full snapshots are paged via page/page_size. The response also "
            "carries `server_time` (UTC ISO) so clients can correct for "
            "device-clock skew, `check` (an integrity fingerprint over the "
            "server's visible item set) and `archive_after_days`. Delta "
            "`stock` rows carry the ItemVariantSize `id` so clients can map "
            "them onto the sizes returned in `items`."
        ),
        responses={200: OpenApiTypes.OBJECT},
    )
    @action(detail=False, methods=["get"], url_path="sync")
    def items_sync(self, request):
        since_raw = request.query_params.get("since", "").strip()
        page = _clamp_int(request.query_params.get("page"), 1, 1, 10_000_000)
        page_size = _clamp_int(request.query_params.get("page_size"), 100, 1, 500)
        company = request.user.brand_id or 0
        flush_publication_changes(company)

        if request.query_params.get("protocol") == "2":
            items = filter_items_by_business(Item.objects.all(), request.user).filter(is_deleted=False)
            return catalogue_page(request, items, min(page_size, 100), _sync_items_payload, {
                "size_chart_metadata": 1,
                "category_metadata": 1,
                "item_creation_sizes_by_type": ITEM_CREATION_SIZES_BY_TYPE,
                "order_creation_sizes_by_type": ORDER_CREATION_SIZES_BY_TYPE,
            })

        # Read the fence before any query: sequence allocation is serialized
        # with commit, so everything with seq <= fence is already committed.
        fence = tail_cursor(company)

        cutoff = timezone.now() - timedelta(days=settings.ARCHIVE_AFTER_DAYS)

        active = filter_items_by_business(
            Item.objects.prefetch_related("variants__sizes"),
            request.user,
        )
        # The durable cursor is company-scoped; keep the visible set aligned.
        if request.user.brand_id:
            active = active.filter(brand_id=request.user.brand_id)
        active = active.filter(is_deleted=False).exclude(
            out_of_stock_since__isnull=False, out_of_stock_since__lte=cutoff
        )
        active_ids = set(active.values_list("id", flat=True))

        check = {"items": len(active_ids), "total_stock": _sync_total_stock(active)}

        # The cursor is the durable change-log sequence. Legacy ISO cursors
        # cannot be reconciled with out-of-order commits, so they fall back to
        # one full snapshot (and receive a sequence cursor back).
        try:
            since_seq = int(since_raw) if since_raw else None
        except ValueError:
            since_seq = None

        cursor = str(fence)
        window = []
        use_full = since_seq is None
        if not use_full and since_seq < pruned_through(company):
            use_full = True
        if not use_full:
            window_qs = SyncChange.objects.filter(
                company_id=company,
                seq__gt=since_seq,
                seq__lte=fence,
                entity__in=("item", "item_variant", "inventory"),
            )
            if (
                window_qs.values("entity", "entity_id").distinct().count()
                > settings.ITEM_SYNC_MAX_DELTA_ITEMS
            ):
                use_full = True
            else:
                window = list(window_qs.values_list("entity", "entity_id"))

        if use_full:
            items_data = _sync_items_payload(request, active, page, page_size)
            page_has_more = (page * page_size) < check["items"]
            return Response(
                {
                    "mode": "full",
                    "category_metadata": 1,
                    "cursor": cursor,
                    "server_time": timezone.now().isoformat(),
                    "archive_after_days": settings.ARCHIVE_AFTER_DAYS,
                    "items": items_data,
                    "stock": [],
                    "removed_item_ids": [],
                    "check": check,
                    "next_page": page + 1 if page_has_more else None,
                }
            )

        item_ids, variant_ids, inventory_ids = set(), set(), set()
        for entity, entity_id in window:
            try:
                eid = int(entity_id)
            except (TypeError, ValueError):
                continue
            if entity == "item":
                item_ids.add(eid)
            elif entity == "item_variant":
                variant_ids.add(eid)
            else:
                inventory_ids.add(eid)

        if variant_ids:
            item_ids |= set(
                ItemVariant.objects.filter(id__in=variant_ids).values_list(
                    "item_id", flat=True
                )
            )

        removed_ids = sorted(item_ids - active_ids)
        delta_active = active.filter(id__in=item_ids & active_ids)
        delta_items = _sync_items_payload(request, delta_active, 1, 500)
        stock_rows_data = _sync_stock_payload(inventory_ids, active_ids)

        return Response(
            {
                "mode": "delta",
                "category_metadata": 1,
                "cursor": cursor,
                "server_time": timezone.now().isoformat(),
                "archive_after_days": settings.ARCHIVE_AFTER_DAYS,
                "items": delta_items,
                "stock": stock_rows_data,
                "removed_item_ids": removed_ids,
                "check": check,
                "next_page": None,
            }
        )

    @action(detail=False, methods=["get"], url_path="by-qr")
    def get_by_qr(self, request):
        qr_code = request.query_params.get("qr_code", "").strip()

        if not qr_code or len(qr_code) > 255 or "/" in qr_code:
            return Response({"error": "No such item with this QR exists"}, status=400)

        try:
            variant = (
                _tenant_catalog(ItemVariant.objects.select_related("item"), request.user)
                .prefetch_related("sizes")
                .get(qr_code=qr_code, item__is_deleted=False)
            )
        except (ItemVariant.DoesNotExist, ValidationError):
            return Response({"error": "Invalid QR code"}, status=400)

        biz = admin_business(request.user)
        if biz and variant.item.type != biz:
            return Response({"error": "Not found"}, status=404)

        item = variant.item
        variants = item.variants.prefetch_related("sizes").all()
        agent_id = request.query_params.get("agent_id")
        assigned_variant_ids = None

        if agent_id or request.user.role == "AGENT":
            try:
                agents = Agent.objects.filter(user__brand_id=item.brand_id, is_active=True)
                if request.user.role == "AGENT":
                    agents = agents.filter(user=request.user)
                agent = agents.get(user_id=agent_id or request.user.id)
            except Agent.DoesNotExist:
                return Response({"error": "Agent not found"}, status=404)

            assigned_variant_ids = list(
                AgentItem.objects.filter(agent=agent).values_list(
                    "variant_id", flat=True
                )
            )
            if variant.id not in assigned_variant_ids:
                return Response(
                    {
                        "error": "This item is not assigned to you. Please contact admin for assignment."
                    },
                    status=status.HTTP_400_BAD_REQUEST,
                )
            variants = variants.filter(id__in=assigned_variant_ids)

        boost = (
            reservation_boost_for_order(request.user, request.query_params.get("order_id"))
            if item.item_type_id else get_agent_reservation_boost(request.user)
        )

        response_variants = []
        for v in variants:
            variant_data = {
                "id": v.id,
                "qr_code": v.qr_code,
                "image": variant_media_url(request, v.image.url) if v.image else None,
                **(variant_ranges(v, boost=boost)
                   if item.item_type_id else {"sizes": [
                    {
                        "id": s.id,
                        "size_range": s.size,
                        "stock": s.stock + boost.get((v.id, s.size), 0),
                    }
                    for s in v.sizes.all()
                ]}),
                "display_order": v.display_order,
            }
            response_variants.append(variant_data)

        return Response(
            {
                "id": item.id,
                "name": item.name,
                "price": item.price,
                "type": item.type,
                "description": item.description,
                "category": item.category,
                "item_type_id": item.item_type_id,
                "size_chart_name": item.item_type.name if item.item_type_id else None,
                "fabric": item.fabric,
                "variants": response_variants,
                **(item_ranges(response_variants) if item.item_type_id else {}),
                "matched_variant_id": variant.id,
            }
        )

    @action(detail=False, methods=["get"], url_path="archived")
    def get_archived(self, request):
        cutoff = timezone.now() - timedelta(days=settings.ARCHIVE_AFTER_DAYS)
        items = filter_items_by_business(
            Item.objects.prefetch_related("variants__sizes"),
            request.user,
        ).filter(
            is_deleted=False,
            out_of_stock_since__isnull=False,
            out_of_stock_since__lte=cutoff,
        )
        serializer = self.get_serializer(items, many=True)
        return Response(serializer.data)

    @action(detail=False, methods=["get"], url_path="by-qr/out-of-stock")
    def check_out_of_stock(self, request):
        qr_code = request.query_params.get("qr_code", "").strip()
        order_id = request.query_params.get("order_id")

        if not qr_code or len(qr_code) > 255 or "/" in qr_code:
            return Response({"error": "Invalid QR code"}, status=400)

        try:
            variant = (
                _tenant_catalog(ItemVariant.objects.select_related("item"), request.user)
                .prefetch_related("sizes")
                .get(qr_code=qr_code, item__is_deleted=False)
            )
        except (ItemVariant.DoesNotExist, ValidationError):
            return Response({"error": "Variant not found"}, status=404)

        biz = admin_business(request.user)
        if biz and variant.item.type != biz:
            return Response({"error": "Not found"}, status=404)

        item = variant.item
        item_type = item.type
        if request.user.role == "AGENT" and not AgentItem.objects.filter(
            agent__user=request.user, agent__is_active=True, variant=variant,
        ).exists():
            return Response({"error": "This item is not assigned to you."}, status=403)
        if item.item_type_id:
            boost = reservation_boost_for_order(request.user, order_id)
            ranges = variant_ranges(variant, boost=boost)["order_creation_sizes"]
            return Response({
                "out_of_stock": not any(row["quantity"] > 0 for row in ranges),
                "order_creation_sizes": ranges,
                "group_stock": {row["size"]: row["quantity"] for row in ranges},
            })
        boost = get_agent_reservation_boost(request.user)

        # Existing draft quantities for this order
        draft_reserved: dict[str, int] = {}

        if order_id:
            draft_items = _visible_order_lines(request.user).filter(
                order_id=order_id,
                order__status="DRAFT",
                variant=variant,
                stock_reserved=False,
            )
            owner = Q(order__created_by=request.user)
            if request.user.role == "AGENT":
                owner |= Q(order__created_by__isnull=True, order__agent__user=request.user)
            draft_items = draft_items.filter(owner)

            for d in draft_items:
                for draft_size in SIZE_MAPPING[item_type][d.size_group]:
                    draft_reserved[draft_size] = draft_reserved.get(draft_size, 0) + d.quantity

        # Build a flat stock map: { size: total_stock } across all variants
        stock_map: dict[str, int] = {}
        for s in variant.sizes.all():
            effective = s.stock + boost.get((variant.id, s.size), 0)
            # Reducing quantity that are already orderdered by the agent
            effective -= draft_reserved.get(s.size, 0)

            stock_map[s.size] = max(0, effective)

        size_groups = ORDER_CREATION_SIZES_BY_TYPE.get(item_type, [])

        group_stock = {}
        for group in size_groups:
            members = SIZE_MAPPING[item_type][group]
            group_stock[group] = min(stock_map.get(m, 0) for m in members)

        out_of_stock = all(v == 0 for v in group_stock.values())

        return Response(
            {
                "out_of_stock": out_of_stock,
                "group_stock": group_stock,
            }
        )

    @action(detail=False, methods=["get"], url_path="customer-requirements")
    def customer_requirements(self, request):
        item_id = request.query_params.get("item_id")
        if not item_id:
            return Response(
                {"detail": "item_id query parameter is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        try:
            order_item = _visible_order_lines(request.user).select_related("item").get(pk=item_id)
        except (OrderItem.DoesNotExist, ValueError):
            return Response(
                {"detail": "OrderItem not found."}, status=status.HTTP_404_NOT_FOUND
            )

        if (order_item.item is None or order_item.item.is_deleted or
                not _tenant_catalog(Item.objects.filter(pk=order_item.item_id), request.user).exists()):
            return Response(
                {"detail": "Item not found."}, status=status.HTTP_404_NOT_FOUND
            )

        item = order_item.item

        biz = admin_business(request.user)
        if biz and item.type != biz:
            return Response(
                {"detail": "Item not found."}, status=status.HTTP_404_NOT_FOUND
            )

        order_items = (
            _visible_order_lines(request.user).filter(item=item, packed_quantity=0)
            .select_related("order__customer", "variant")
            .order_by("-id")
        )

        serializer = CustomerRequirementSerializer(
            order_items, many=True, context={"request": request}
        )

        return Response(
            {
                "item": {"id": item.id, "name": item.name},
                "customers": serializer.data,
            }
        )


class ItemCategoryViewSet(StaffAccessMixin, ModelViewSet):
    serializer_class = ItemCategorySerializer
    staff_access_rules = {
        "list": ["stock.view"],
        "retrieve": ["stock.view"],
        "create": [],
        "update": [],
        "partial_update": [],
        "destroy": [],
    }

    def get_queryset(self):
        company_id = self.request.user.brand_id
        if not company_id:
            return ItemCategory.objects.none()
        return ItemCategory.objects.filter(brand_id=company_id).select_related("size_chart")

    def get_permissions(self):
        if self.request.method in ("POST", "PUT", "PATCH", "DELETE"):
            return [IsCompanyOperator()]
        return [IsAuthenticated()]

    def _save(self, serializer, **fields):
        try:
            with transaction.atomic():
                chart = serializer.validated_data.get("size_chart")
                if chart is not None:
                    company = Brand.objects.select_for_update().only("pk").get(pk=self.request.user.brand_id)
                    if not ItemType.objects.filter(pk=chart.pk, brand=company, is_active=True).exists():
                        raise serializers.ValidationError({"size_chart_id": "Select an active size chart from this company."})
                if serializer.instance is not None:
                    # Reload after locking so a concurrent rename cannot restore an old chart assignment.
                    serializer.instance = get_object_or_404(
                        ItemCategory.objects.select_for_update(),
                        pk=serializer.instance.pk,
                        brand_id=self.request.user.brand_id,
                    )
                serializer.save(**fields)
        except IntegrityError as error:
            raise serializers.ValidationError({"name": "This category already exists."}) from error

    def perform_create(self, serializer):
        company_id = self.request.user.brand_id
        if not company_id:
            raise serializers.ValidationError({"name": "An active company is required."})
        self._save(serializer, brand_id=company_id)

    def perform_update(self, serializer):
        self._save(serializer)

    def destroy(self, request, *args, **kwargs):
        if request.user.role == "SUB_ADMIN":
            pin_error = check_admin_pin(request)
            if pin_error:
                return pin_error
        return super().destroy(request, *args, **kwargs)


class ItemVariantViewSet(StaffAccessMixin, InventoryWriteMixin, ModelViewSet):
    queryset = (
        ItemVariant.objects.prefetch_related("sizes")
        .filter(item__is_deleted=False)
        .all()
    )
    serializer_class = ItemVariantSerializer
    staff_access_rules = {
        "list": ["stock.view"],
        "retrieve": ["stock.view"],
        "create": ["stock.create"],
        "update": ["stock.edit"],
        "partial_update": ["stock.edit"],
        "destroy": ["stock.delete"],
        "get_all_variants": ["stock.view"],
    }

    def get_queryset(self):
        user = self.request.user
        variants = filter_items_by_business(super().get_queryset(), user)
        if user.role == "AGENT":
            variants = variants.filter(assigned_agents__agent__user=user, assigned_agents__agent__is_active=True)
        return variants

    def get_permissions(self):
        if self.request.method in ["POST", "PUT", "PATCH", "DELETE"]:
            return [IsCompanyOperator()]
        return [IsAuthenticated()]

    def destroy(self, request, *args, **kwargs):
        if request.user.role == "SUB_ADMIN":
            pin_error = check_admin_pin(request)
            if pin_error:
                return pin_error
        return super().destroy(request, *args, **kwargs)

    @action(detail=False, methods=["get"], url_path="all")
    def get_all_variants(self, request):
        variants = filter_items_by_business(
            ItemVariant.objects.select_related("item__item_type").prefetch_related("sizes"),
            request.user,
        ).filter(item__is_deleted=False)

        if request.user.role == "AGENT":
            variants = variants.filter(assigned_agents__agent__user=request.user, assigned_agents__agent__is_active=True)
        boost = get_agent_reservation_boost(request.user)

        result = []
        for variant in variants:
            if variant.item.item_type_id:
                ranges = variant_ranges(variant)
                result.append({
                    "id": variant.pk, "item_id": variant.item_id, "item_name": variant.item.name,
                    "item_type": variant.item.type, "item_price": str(variant.item.price),
                    "size_chart_name": variant.item.item_type.name,
                    "qr_code": str(variant.qr_code),
                    "image": variant_media_url(request, variant.image.url) if variant.image else None,
                    **ranges,
                    "unique_sizes": [row["size"] for row in ranges["order_creation_sizes"]],
                })
                continue
            sizes_with_boost = [
                {"size": s.size, "stock": s.stock + boost.get((variant.id, s.size), 0)}
                for s in variant.sizes.all()
            ]
            total_stock = sum(s["stock"] for s in sizes_with_boost)
            unique_sizes = list(set(s["size"] for s in sizes_with_boost))

            result.append(
                {
                    "id": variant.id,
                    "item_id": variant.item.id,
                    "item_name": variant.item.name,
                    "item_type": variant.item.type,
                    "item_price": str(variant.item.price),
                    "qr_code": str(variant.qr_code) if variant.qr_code else None,
                    "image": variant_media_url(request, variant.image.url)
                    if variant.image
                    else None,
                    "sizes": sizes_with_boost,
                    "total_stock": total_stock,
                    "unique_sizes": unique_sizes,
                }
            )

        return Response(result)


class SizeRangesAPIView(StaffAccessMixin, APIView):
    permission_classes = [IsAgentOrAdmin]
    staff_access_rules = {
        "GET": ["stock.view", "orders.view", "orders.create", "orders.edit",
                "agents.view", "agents.edit"],
    }

    def get(self, request):
        item_sizes = ITEM_CREATION_SIZES_BY_TYPE
        order_sizes = ORDER_CREATION_SIZES_BY_TYPE
        user = request.user
        if user.brand_id and user.brand.range_protocol_required:
            legacy_products = Item.objects.filter(item_type__isnull=True, is_deleted=False)
            legacy_types = set(filter_items_by_business(legacy_products, user).values_list("type", flat=True).distinct())
            item_sizes = {code: sizes for code, sizes in item_sizes.items() if code in legacy_types}
            order_sizes = {code: sizes for code, sizes in order_sizes.items() if code in legacy_types}
        return Response(
            {
                "item_creation_sizes_by_type": item_sizes,
                "order_creation_sizes_by_type": order_sizes,
            }
        )


class StockAdjustmentInput(serializers.Serializer):
    variant_id = serializers.IntegerField(min_value=1)
    size_range_id = serializers.IntegerField(min_value=1)
    quantity = serializers.IntegerField()
    operation = serializers.UUIDField()


def reservation_boost_for_order(user, order_id):
    if not order_id or not str(order_id).isascii() or not str(order_id).isdecimal() or len(str(order_id)) > 18:
        return {}
    from apps.orders.views import _edit_access_error, tenant_orders

    order = tenant_orders(user).filter(pk=order_id, status="EDITING").first()
    if not order or _edit_access_error(user, order):
        return {}
    boost = {}
    for line in order.reservation_snapshot:
        for member in line.get("size_members", ()):
            key = (line["variant_id"], member)
            boost[key] = boost.get(key, 0) + line["quantity"]
    return boost
