from decimal import Decimal

from django.db.models import F, Q, Value
from django.db.models.functions import Coalesce, Lower, NullIf, Replace
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from apps.accounts.permissions import OPERATOR_ROLES, admin_business
from apps.agents.models import Agent
from apps.business.datasets import actor_context
from apps.orders.serializers import OrderSerializer
from apps.orders.utils import line_piece_count
from apps.orders.views import readable_orders, recent_orders, tenant_orders
from apps.tally.customer_workflow import authorized_customers
from apps.tally.models import TallyMasterCheckpoint
from apps.tally.operating_scope import operational_connections
from apps.tally.supplier_finance import _population

from .events import flush_publication_changes
from .projection import DELTA_LIMIT, numeric_targets, projection_page
from .visibility import visible_changes


def _workspace_projection(request, agent, limit, entity, queryset, serialize):
    user = request.user
    company = user.brand_id
    if not company or user.role not in (*OPERATOR_ROLES, "AGENT") or (user.role == "AGENT" and not agent):
        raise PermissionDenied("This synchronization projection is unavailable for your account.")
    context = actor_context(user).require()
    workspace = context.event_scope
    scope = f"{company}:{user.pk}:{user.role}:{admin_business(user) or ''}:{agent or 0}:{workspace}"
    if entity == "order":
        scope += ":card-summary-3"
    elif entity == "customer":
        scope += ":labels-1"
    rows = queryset(user, context)
    flush_publication_changes(company)

    def affected(changes):
        targets = numeric_targets(changes)
        ids = {pk for kind, pk in targets if kind == entity}
        labels = Q(agent_id__in=[pk for kind, pk in targets if kind == "agent_label"])
        if entity == "order":
            labels |= Q(customer_id__in=[pk for kind, pk in targets if kind == "order_customer_label"])
        related = set()
        if entity in ("customer", "order"):
            related = set(rows.filter(labels).order_by("pk").values_list("pk", flat=True).distinct()[:DELTA_LIMIT + 1])
        return ids | related, ids

    topics = {
        "customer": ("customer", "agent_label"),
        "order": ("order", "agent_label", "order_customer_label"),
    }.get(entity, (entity,))

    response = projection_page(
        request, rows, company=company, scope=scope, limit=limit, serialize=serialize,
        visible=lambda changes: visible_changes(changes.filter(entity__in=topics), user, agent, context),
        affected=affected, minutes=15 if agent else 30, salt=f"stockflow.{entity}s.snapshot.v2",
        row_key="rows", removal_key="removed_ids", metadata={"workspace": workspace},
    )
    if actor_context(user).event_scope != workspace:
        return Response({"detail": "Commercial workspace changed."}, status=409)
    return response


def customer_directory(request, agent, limit):
    def serialize(customers, count):
        return list(customers.order_by("pk").values(
            "id", "name", "state", "is_active", "agent_id", "tally_ledger_id", "preferred_transport_id",
            group_id=F("tally_ledger__parent_group_id"), agent_name=F("agent__user__username"),
        )[:count])

    return _workspace_projection(request, agent, limit, "customer",
                                 lambda user, _: authorized_customers(user, hide_superseded=True), serialize)


def agent_directory(request, agent, limit):
    if request.user.role not in OPERATOR_ROLES:
        raise PermissionDenied("Only an administrator can synchronize the agent directory.")

    def serialize(agents, count):
        return list(agents.order_by("pk").values(
            "id", "user_id", username=F("user__username"),
            name=Coalesce(NullIf("user__display_name", Value("")), "user__username"),
        )[:count])

    return _workspace_projection(request, agent, limit, "agent", lambda user, _: Agent.objects.filter(
        user__brand_id=user.brand_id, user__role="AGENT", user__is_active=True, is_active=True,
    ), serialize)


def supplier_directory(request, agent, limit):
    if request.user.role not in OPERATOR_ROLES:
        raise PermissionDenied("Only an administrator can synchronize the supplier directory.")

    def suppliers(user, context):
        connection = operational_connections(user.brand_id, context=context).values_list("pk", flat=True).first()
        usable = TallyMasterCheckpoint.objects.filter(
            connection_id=connection, workspace_revision=context.provenance, component="ledgers",
            recovery_reason="", publication__status="COMPLETED",
        ).values_list("evidence__usable", flat=True).first()
        return _population(user.brand_id, connection).alias(
            master_key=Replace(Lower("external_id"), Value("-")),
        ).filter(master_key__in=list(usable or ()))

    def serialize(ledgers, count):
        return list(ledgers.order_by("pk").values(
            "id", "name", "parent_group_id", parent_group_path=F("parent_group__path"),
        )[:count])

    return _workspace_projection(request, agent, limit, "supplier", suppliers, serialize)


def order_directory(request, agent, limit):
    def serialize(orders, count):
        serializer = OrderSerializer()
        rows = []
        for order in orders.order_by("pk").select_related("customer", "agent__user").prefetch_related("items", "split_orders")[:count]:
            lines = order.items.all()
            pieces = [(item, item.quantity * line_piece_count(item)) for item in lines]
            value = sum((item.item_price or 0) * quantity for item, quantity in pieces)
            if order.status == "DISPATCHED" and order.split_from_id:
                value += sum(Decimal(bundle["total_price"]) for bundle in serializer.get_dispatch_history(order))
            rows.append({
                "id": order.pk, "status": order.status, "sort_at": order.created_at,
                "created_at": serializer.original_created_at(order), "dispatched_at": order.dispatched_at,
                "customer_id": order.customer_id, "name": order.customer.name, "agent_id": order.agent_id,
                "agent_name": order.agent.user.username if order.agent_id else "",
                "split_from_id": order.split_from_id, "total_sets": sum(item.quantity for item in lines),
                "total_pieces": sum(quantity for _, quantity in pieces), "line_count": len(lines),
                "unpacked_lines": sum(item.packed_quantity < quantity for item, quantity in pieces)
                if order.status in ("PENDING", "PACKED") else 0,
                "total_value": str(value),
                "has_partial_dispatch_remainder": serializer.get_has_partial_dispatch_remainder(order),
            })
        return rows

    return _workspace_projection(request, agent, limit, "order",
                                 lambda user, _: readable_orders(user, recent_orders(tenant_orders(user))), serialize)
