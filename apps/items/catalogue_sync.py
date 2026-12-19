"""Bounded catalogue projections over the existing durable sync sequence."""

from django.conf import settings
from django.db.models import Q
from rest_framework.exceptions import PermissionDenied

from apps.accounts.permissions import admin_business
from apps.agents.models import Agent, AgentItem
from apps.sync.projection import numeric_targets, projection_page

from .models import ItemVariant, ItemVariantSize


SALT = "stockflow.catalogue.snapshot.v2"


def catalogue_page(request, items, limit, serialize, size_options):
    user = request.user
    company = user.brand_id
    if not company:
        raise PermissionDenied("Choose a company before synchronizing the catalogue.")
    items = items.filter(brand_id=company)
    variants = ItemVariant.objects.order_by("id").prefetch_related("sizes")
    agent_id = None
    if user.role == "AGENT":
        agent_id = Agent.objects.filter(user=user, is_active=True).values_list("id", flat=True).first()
        if agent_id is None:
            raise PermissionDenied("The agent account is unavailable.")
        assigned = AgentItem.objects.filter(agent_id=agent_id, variant__item__brand_id=company)
        items = items.filter(pk__in=assigned.values("variant__item_id"))
        variants = variants.filter(pk__in=assigned.values("variant_id"))

    scope = f"{company}:{user.pk}:{user.role}:{admin_business(user) or ''}:{agent_id or 0}"
    types = Q(entity__in=("item", "item_variant", "inventory"))
    if agent_id:
        types |= Q(entity="catalogue_access", scope=f"agent:{agent_id}")

    def affected(changes):
        targets = {key: set() for key in ("item", "item_variant", "inventory", "catalogue_access")}
        for kind, key in numeric_targets(changes):
            targets[kind].add(key)
        ids = targets["item"] | targets["catalogue_access"]
        if targets["item_variant"]:
            ids.update(ItemVariant.objects.filter(pk__in=targets["item_variant"], item__brand_id=company)
                       .values_list("item_id", flat=True))
        if targets["inventory"]:
            ids.update(ItemVariantSize.objects.filter(pk__in=targets["inventory"], item_variant__item__brand_id=company)
                       .values_list("item_variant__item_id", flat=True))
        possible_removals = ids
        if agent_id:
            possible_removals = targets["catalogue_access"] | set(
                AgentItem.objects.filter(agent_id=agent_id, variant__item_id__in=ids)
                .values_list("variant__item_id", flat=True)
            )
        return ids, possible_removals

    return projection_page(
        request, items, company=company, scope=scope, limit=limit, salt=SALT,
        serialize=lambda rows, count: serialize(request, rows, 1, count, variants=variants),
        visible=lambda changes: changes.filter(types), affected=affected, minutes=30 if agent_id else 120,
        row_key="items", removal_key="removed_item_ids",
        metadata={"archive_after_days": settings.ARCHIVE_AFTER_DAYS}, initial={"size_options": size_options},
    )
