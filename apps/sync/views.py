from django.conf import settings
from django.db.models import Count, Exists, F, OuterRef, Prefetch, Q, Subquery, prefetch_related_objects
from django.db.models.functions import Coalesce
from django.utils.cache import add_never_cache_headers
from rest_framework import status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import OPERATOR_ROLES, admin_business
from apps.accounts.staff_access import ExcludeSubAdmin
from apps.agents.models import Agent
from apps.business.datasets import actor_context
from apps.customers.serializers import CustomerSerializer
from apps.orders.models import Order
from apps.orders.serializers import OrderSerializer
from apps.orders.views import readable_orders, recent_orders, tenant_orders
from apps.tally.customer_workflow import authorized_customers

from .directory import agent_directory, customer_directory, order_directory, supplier_directory
from .events import (
    COMMERCIAL_ENTITIES, cursor_bounds, event_payload, flush_publication_changes, pruned_through, tail_cursor,
)
from .finance import customer_finance, ledger_masters, supplier_finance, voucher_summaries
from .models import SyncChange
from .tickets import issue_ticket
from .visibility import visible_changes


def _company(user):
    return user.brand_id or 0


def _limit(request, default=200, maximum=1000):
    try:
        return max(1, min(int(request.query_params.get("limit", default)), maximum))
    except (TypeError, ValueError):
        return default


def _agent_id(user):
    agent = Agent.objects.filter(user=user, is_active=True).only("id").first()
    return agent.id if agent else None


class SyncTicketView(APIView):
    permission_classes = [IsAuthenticated, ExcludeSubAdmin]

    def post(self, request):
        if not settings.SYNC_REALTIME_ENABLED:
            return Response(
                {"detail": "Realtime sync is disabled."},
                status=status.HTTP_503_SERVICE_UNAVAILABLE,
            )
        response = Response(
            {
                "ticket": issue_ticket(request.user, request.auth),
                "expires_in": settings.SYNC_WS_TICKET_SECONDS,
                "cursor": tail_cursor(_company(request.user)),
                **actor_context(request.user).metadata(),
            }
        )
        add_never_cache_headers(response)
        return response


class SyncChangesView(APIView):
    permission_classes = [IsAuthenticated, ExcludeSubAdmin]

    def get(self, request):
        company = _company(request.user)
        try:
            cursor = max(0, int(request.query_params.get("cursor", 0)))
        except (TypeError, ValueError):
            return Response(
                {"detail": "cursor must be an integer."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        limit = _limit(request)
        flush_publication_changes(company)
        pruned, tail = cursor_bounds(company)
        context = actor_context(request.user)
        workspace = context.event_scope or "closed"
        received_workspace = request.query_params.get("workspace")
        resync = cursor < pruned or cursor > tail or (received_workspace is not None and received_workspace != workspace)
        rows = []
        if not resync and cursor < tail:
            qs = SyncChange.objects.filter(company_id=company, seq__gt=cursor, seq__lte=tail)
            resync = qs.filter(entity__in=COMMERCIAL_ENTITIES, commercial_scope__isnull=True).exists()
            if not resync:
                agent = _agent_id(request.user) if request.user.role == "AGENT" else None
                rows = list(visible_changes(qs, request.user, agent, context).order_by("seq")[: limit + 1])
                # Retention may advance between the bounds check and the row read.
                # Never acknowledge a window that may have lost unseen changes.
                if cursor < pruned_through(company):
                    resync = True
                    rows = []
        has_more = len(rows) > limit
        rows = rows[:limit]
        next_cursor = rows[-1].seq if has_more else tail
        return Response(
            {
                "schema": 1,
                "cursor": next_cursor,
                "next_cursor": next_cursor,
                "workspace": workspace,
                "has_more": has_more,
                "resync_required": resync,
                "changes": [event_payload(row) for row in rows],
            }
        )


class SyncStateView(APIView):
    permission_classes = [IsAuthenticated, ExcludeSubAdmin]

    def get(self, request):
        company = _company(request.user)
        pruned, tail = cursor_bounds(company)
        return Response(
            {
                "schema": 1,
                "cursor": tail,
                **actor_context(request.user).metadata(),
                "pruned_through": pruned,
                "retention_events": settings.SYNC_RETENTION_EVENTS,
            }
        )


class SyncSnapshotView(APIView):
    permission_classes = [IsAuthenticated, ExcludeSubAdmin]

    def get(self, request):
        entity = request.query_params.get("entity", "")
        if entity == "customer-finance" and request.query_params.get("protocol") == "2":
            return customer_finance(request, _limit(request, default=25, maximum=25))
        if entity == "supplier-finance" and request.query_params.get("protocol") == "2":
            return supplier_finance(request, _limit(request, default=25, maximum=25))
        if entity == "voucher-summaries" and request.query_params.get("protocol") == "2":
            return voucher_summaries(request, _limit(request, default=100, maximum=100))
        if entity in ("ledger-masters", "ledger-groups") and request.query_params.get("protocol") == "2":
            return ledger_masters(request, _limit(request, default=100, maximum=100), groups=entity == "ledger-groups")
        projections = {
            "customers": customer_directory, "orders": order_directory,
            "agents": agent_directory, "suppliers": supplier_directory,
        }
        if entity in projections and request.query_params.get("protocol") == "2":
            agent = _agent_id(request.user) if request.user.role == "AGENT" else None
            return projections[entity](request, agent, _limit(request, default=100, maximum=100))
        limit = _limit(request, default=500, maximum=1000)
        try:
            cursor = max(0, int(request.query_params.get("cursor", 0)))
        except (TypeError, ValueError):
            cursor = 0
        company = _company(request.user)

        workspace = actor_context(request.user).event_scope or "closed"
        supplied = request.query_params.get("workspace")
        if supplied is not None and supplied != workspace:
            return Response({"detail": "Commercial workspace changed.", "workspace": workspace}, status=409)
        if entity == "customers":
            from apps.tally.models import TallyCustomerOutstanding
            from apps.tally.services import current_snapshots

            customer_orders = Order.objects.filter(customer_id=OuterRef("pk")).filter(
                Q(dataset_id=OuterRef("dataset_id")) | Q(dataset__isnull=True, customer__dataset__isnull=True)
            )
            order_counts = customer_orders.exclude(status="DRAFT").order_by().values("customer_id").annotate(
                total=Count("pk")
            ).values("total")
            qs = authorized_customers(
                request.user, include_inactive=request.user.role in OPERATOR_ROLES
            ).select_related("company", "agent__user", "tally_ledger__connection", "tally_ledger__parent_group").annotate(
                snapshot_order_count=Coalesce(Subquery(order_counts), 0)
            )
            if business := admin_business(request.user):
                qs = qs.annotate(snapshot_has_business_orders=Exists(customer_orders.filter(items__item_type=business)))
            if cursor:
                qs = qs.filter(id__lt=cursor)
            rows = list(qs.order_by("-id")[: limit + 1])
            has_more = len(rows) > limit
            rows = rows[:limit]
            if rows and request.user.brand_id:
                outstanding = TallyCustomerOutstanding.objects.filter(
                    company_id=request.user.brand_id, snapshot__in=current_snapshots(request.user.brand),
                    snapshot__connection_id=F("ledger__connection_id"),
                ).order_by("-snapshot__snapshot_at", "-pk")[:1]
                prefetch_related_objects(rows, Prefetch("tally_ledger__outstanding_lines", outstanding,
                                                         to_attr="snapshot_outstanding"))
            data = CustomerSerializer(
                rows, many=True, context={"request": request}
            ).data
        elif entity == "orders":
            qs = Order.objects.select_related(
                "customer__company", "customer__agent__user", "agent__user"
            ).prefetch_related("items__variant", "items__item")
            qs = readable_orders(request.user, recent_orders(tenant_orders(request.user, qs)))
            if cursor:
                qs = qs.filter(id__lt=cursor)
            rows = list(qs.order_by("-id")[: limit + 1])
            has_more = len(rows) > limit
            rows = rows[:limit]
            data = OrderSerializer(
                rows, many=True, context={"request": request}
            ).data
        else:
            return Response(
                {"detail": "entity must be customers or orders."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        current_workspace = actor_context(request.user).event_scope or "closed"
        if current_workspace != workspace:
            return Response({"detail": "Commercial workspace changed.", "workspace": current_workspace}, status=409)
        next_cursor = rows[-1].id if rows else cursor
        return Response(
            {
                "schema": 1,
                "company_id": company,
                "workspace": workspace,
                "entity": entity,
                "cursor": next_cursor,
                "has_more": has_more,
                "results": data,
            }
        )
