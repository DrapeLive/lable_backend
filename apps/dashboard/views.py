from rest_framework.views import APIView
from rest_framework.response import Response
from django.db.models import Count, OuterRef, Q, Subquery, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone
from drf_spectacular.utils import OpenApiTypes, extend_schema
from datetime import timedelta
from apps.orders.models import Order, OrderItem, OrderLog
from apps.orders.utils import get_piece_count
from apps.agents.models import Agent
from apps.accounts.permissions import IsCompanyOperator, IsSuperuser, admin_business
from apps.accounts.staff_access import StaffAccessMixin, permissions_for
from apps.orders.views import tenant_orders
from apps.tally.customer_workflow import authorized_customers


class AdminDashboardView(StaffAccessMixin, APIView):
    permission_classes = [IsCompanyOperator | IsSuperuser]
    staff_access_rules = {
        "GET": ["orders.view", "customers.view", "agents.view", "reports.view"],
    }

    def get(self, request):
        permissions = permissions_for(request.user)
        can_view_orders = permissions["orders"]["view"]
        can_view_customers = permissions["customers"]["view"]
        can_view_agents = permissions["agents"]["view"]
        biz = request.user.business
        data = {status.lower(): 0 for status, _ in Order.STATUS_CHOICES}
        agents = []
        if can_view_orders:
            order_qs = tenant_orders(request.user)
            if biz:
                order_qs = order_qs.filter(items__item_type=biz).distinct()
            # D2: an admin only sees/counts their own drafts.
            counts = dict(order_qs.filter(~Q(status="DRAFT") | Q(created_by=request.user))
                          .order_by().values("status").annotate(count=Count("pk", distinct=True))
                          .values_list("status", "count"))
            data = {status.lower(): counts.get(status, 0) for status, _ in Order.STATUS_CHOICES}

        if can_view_customers or can_view_agents:
            order_qs = tenant_orders(request.user)
            customers = authorized_customers(request.user, include_inactive=True)
            if biz:
                customers = customers.filter(order__in=order_qs)
            customer_counts = dict(customers.order_by().values("agent_id").annotate(
                count=Count("pk", distinct=True),
            ).values_list("agent_id", "count"))
            for agent in Agent.objects.filter(is_active=True, user__brand_id=request.user.brand_id).select_related("user"):
                if not (can_view_agents or request.user.role == "ADMIN" or request.user.is_superuser):
                    continue
                customers_count = customer_counts.get(agent.pk, 0) if can_view_customers else 0
                agents.append({
                    "agent": agent.user.username,
                    "customers": customers_count,
                })

        return Response({
            "order_summary": data,
            "agents": agents,
        })


class AdminAnalyticsView(StaffAccessMixin, APIView):
    permission_classes = [IsCompanyOperator | IsSuperuser]
    staff_access_rules = {"GET": ["reports.view"]}

    @extend_schema(
        summary="Analytics KPIs, trend, top lists and dispatch time metrics",
        description=(
            "`kpis` total order value/sets/pieces are computed over placed "
            "(non-DRAFT) orders in the requested date range, using each order "
            "item's snapshotted `item_price`, `size_group` and `item_type` — "
            "never live item prices. Definitions: `total_sets` = sum of item "
            "quantities; `total_pieces` = sum(quantity × pieces-per-set); "
            "`total_value` = sum(item_price × quantity × pieces-per-set) "
            "before GST, matching the per-order invoice `total_price`. "
            "`agent_analytics` groups the same placed orders by assigned "
            "agent; unassigned orders are excluded, and its summary is the "
            "sum of the returned agent rows. `item_analytics` groups the same "
            "placed order items independently by category, size chart, and fabric. "
            "Rows whose Item was hard-deleted are skipped, matching the KPI "
            "and invoice totals."
        ),
        responses={200: OpenApiTypes.OBJECT},
    )
    def get(self, request):
        """Placed (non-DRAFT) order totals in range.

        `total_sets`  = Σ OrderItem.quantity
        `total_pieces` = Σ quantity × pieces-per-set
        `total_value` = Σ item_price × quantity × pieces-per-set (pre GST)

        Both use the snapshot fields stored on each OrderItem so editing the
        underlying Item (price change / soft delete) never rewrites history;
        rows whose Item hard-deleted and therefore lost its FK are skipped to
        stay consistent with the invoice total_price formula.
        """
        biz = admin_business(request.user)

        from_date = request.query_params.get('from')
        to_date = request.query_params.get('to')

        today = timezone.localdate()
        if not to_date:
            to_date = today.isoformat()
        if not from_date:
            from_date = (today - timedelta(days=30)).isoformat()

        order_qs = tenant_orders(request.user)
        if biz:
            order_qs = order_qs.filter(items__item_type=biz).distinct()

        order_qs = order_qs.filter(
            created_at__date__gte=from_date,
            created_at__date__lte=to_date
        )

        # DRAFT orders are work-in-progress and must not distort analytics:
        # they are excluded from totals, trends and top lists, but the
        # dedicated `kpis.draft` counter is kept for the status donut.
        placed_qs = order_qs.exclude(status='DRAFT')

        # Order value / set totals — one aggregate query. Group items by their
        # snapshotted (price, size_group, item_type) rows so pieces-per-set can
        # be applied in Python over the few distinct groups; `item__isnull`
        # skips OrderItems whose Item was hard-deleted (mirrors invoice math).
        total_sets = 0
        total_pieces = 0
        total_value = 0.0
        agent_amounts = {}
        sold_item_ids = set()
        category_totals = {}
        chart_totals = {}
        fabric_totals = {}
        item_rows = (
            OrderItem.objects
            .filter(order__in=placed_qs, item__isnull=False)
            .values(
                'item_id',
                'order__agent_id',
                'item_price',
                'size_group',
                'pieces_per_set',
                'item_type',
                'item__category',
                'item__item_type_id',
                'item__item_type__name',
                'item__fabric',
            )
            .annotate(qty=Sum('quantity'))
        )
        for row in item_rows:
            pcs = row['pieces_per_set'] or get_piece_count(row['size_group'], row['item_type'] or 'gents')
            qty = row['qty']
            row_pieces = qty * pcs
            row_value = float(row['item_price']) * row_pieces
            total_sets += qty
            total_pieces += row_pieces
            total_value += row_value
            sold_item_ids.add(row['item_id'])
            if row['order__agent_id'] is not None:
                agent_amounts[row['order__agent_id']] = (
                    agent_amounts.get(row['order__agent_id'], 0.0) + row_value
                )

            chart_id = row['item__item_type_id']
            chart_name = row['item__item_type__name'] or 'No size chart'
            fabric = (row['item__fabric'] or '').strip() or 'Fabric not set'
            category = row['item__category'].strip() or 'Uncategorized'
            category_row = category_totals.setdefault(category, {'pieces': 0, 'sales': 0.0})
            category_row['pieces'] += row_pieces
            category_row['sales'] += row_value
            chart_row = chart_totals.setdefault(
                chart_id, {'name': chart_name, 'pieces': 0, 'sales': 0.0}
            )
            chart_row['pieces'] += row_pieces
            chart_row['sales'] += row_value
            fabric_row = fabric_totals.setdefault(
                fabric, {'pieces': 0, 'sales': 0.0}
            )
            fabric_row['pieces'] += row_pieces
            fabric_row['sales'] += row_value

        def breakdown_rows(totals):
            rows = [
                {
                    'name': values.get('name', name),
                    'pieces': values['pieces'],
                    'sales': round(values['sales'], 2),
                }
                for name, values in totals.items()
            ]
            rows.sort(
                key=lambda row: (-row['sales'], -row['pieces'], row['name'])
            )
            return rows

        item_analytics = {
            'summary': {
                'total_pieces': total_pieces,
                'total_sales': round(total_value, 2),
                'distinct_items': len(sold_item_ids),
            },
            'size_charts': breakdown_rows(chart_totals),
            'categories': breakdown_rows(category_totals),
            'fabrics': breakdown_rows(fabric_totals),
        }

        status_counts = dict(order_qs.order_by().values("status").annotate(count=Count("pk", distinct=True))
                             .values_list("status", "count"))
        kpis = {
            'total': sum(count for status, count in status_counts.items() if status != "DRAFT"),
            'draft': status_counts.get("DRAFT", 0),
            'pending': status_counts.get("PENDING", 0),
            'editing': status_counts.get("EDITING", 0),
            'packed': status_counts.get("PACKED", 0),
            'dispatched': status_counts.get("DISPATCHED", 0),
            'total_sets': total_sets,
            'total_pieces': total_pieces,
            'total_value': round(total_value, 2),
        }

        trend = (
            placed_qs
            .annotate(day=TruncDate('created_at'))
            .values('day')
            .annotate(count=Count('id', distinct=True))
            .order_by('day')
        )

        top_customers = (
            placed_qs
            .values('customer_id', 'customer__name')
            .annotate(count=Count('id', distinct=True))
            .order_by('-count')[:10]
        )

        top_agents = (
            placed_qs
            .values('agent_id', 'agent__user__username')
            .annotate(count=Count('id', distinct=True))
            .order_by('-count')[:10]
        )

        agent_counts = (
            placed_qs
            .filter(agent__isnull=False)
            .values('agent_id', 'agent__user__username')
            .annotate(orders=Count('id', distinct=True))
        )
        agent_rows = [
            {
                'id': row['agent_id'],
                'username': row['agent__user__username'],
                'orders': row['orders'],
                'order_amount': round(
                    agent_amounts.get(row['agent_id'], 0.0), 2
                ),
            }
            for row in agent_counts
        ]
        agent_rows.sort(
            key=lambda row: (
                -row['order_amount'],
                -row['orders'],
                row['username'],
            )
        )
        agent_analytics = {
            'summary': {
                'agents': len(agent_rows),
                'orders': sum(row['orders'] for row in agent_rows),
                'order_amount': round(
                    sum(row['order_amount'] for row in agent_rows), 2
                ),
            },
            'agents': agent_rows,
        }

        top_items = (
            OrderItem.objects
            .filter(order__in=placed_qs)
            .values('item_name')
            .annotate(qty=Sum('quantity'))
            .order_by('-qty')[:10]
        )

        latest_dispatch = OrderLog.objects.filter(order_id=OuterRef("pk"), action="DISPATCHED").order_by("-created_at")
        dispatched_in_range = order_qs.filter(status="DISPATCHED").annotate(
            last_dispatch_log_at=Subquery(latest_dispatch.values("created_at")[:1]),
        )
        dispatch_times = []
        for order in dispatched_in_range:
            if order.last_dispatch_log_at:
                delta = order.last_dispatch_log_at - order.created_at
                dispatch_times.append(delta.total_seconds() / 3600)

        if dispatch_times:
            avg_dispatch = sum(dispatch_times) / len(dispatch_times)
            sorted_times = sorted(dispatch_times)
            median_dispatch = sorted_times[len(sorted_times) // 2]
            within_24h = sum(1 for t in dispatch_times if t <= 24) / len(dispatch_times) * 100
        else:
            avg_dispatch = None
            median_dispatch = None
            within_24h = None

        time_metrics = {
            'avg_dispatch_hours': avg_dispatch,
            'median_dispatch_hours': median_dispatch,
            'dispatched_within_24h_pct': within_24h,
        }

        return Response({
            'kpis': kpis,
            'trend': list(trend),
            'top_customers': [
                {'id': c['customer_id'], 'name': c['customer__name'], 'count': c['count']}
                for c in top_customers
            ],
            'top_agents': [
                {'id': a['agent_id'], 'username': a['agent__user__username'], 'count': a['count']}
                for a in top_agents
            ],
            'agent_analytics': agent_analytics,
            'item_analytics': item_analytics,
            'top_items': [
                {'name': i['item_name'], 'qty': i['qty']}
                for i in top_items
            ],
            'time_metrics': time_metrics,
        })
