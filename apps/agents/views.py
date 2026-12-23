from django.db.models import Q
from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied
from rest_framework import serializers, status
from rest_framework.decorators import action
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework.viewsets import ModelViewSet
from collections import defaultdict
from django.db import transaction

from apps.accounts.permissions import (
    IsAdminOrSelfAgent,
    admin_business,
    check_admin_pin,
    operator_company,
)
from apps.accounts.staff_access import StaffAccessMixin, enforce_staff_access
from apps.accounts.staff_access import can as staff_can
from apps.items.models import ItemVariant
from apps.notification.utils import notify_user_safely
from apps.orders.models import Order
from apps.sync.events import defer_publication_changes
from apps.business.commercial_views import CommercialWriteMixin
from apps.business.datasets import operating_context
from apps.business.subscriptions import require_capacity
from apps.tally.customer_workflow import company_customers
from apps.tally.permissions import admin_company

from .models import Agent, AgentItem
from .serializers import AgentItemListSerializer, AgentSerializer, InactiveAgentSerializer


def _require_catalog_access(request, *, write):
    user = request.user
    if user.role != "SUB_ADMIN":
        return
    enforce_staff_access(request, ["agents.edit" if write else "agents.view"])
    if not staff_can(user, "stock", "edit" if write else "view"):
        from apps.accounts.staff_access import StaffPermissionDenied

        action = "edit" if write else "view"
        raise StaffPermissionDenied(f"Stock {action} access is required to manage item assignments.")


def _catalog_agent(request, agent_id, *, write=False):
    user = request.user
    _require_catalog_access(request, write=write)
    if user.role in ("ADMIN", "SUB_ADMIN"):
        queryset = Agent.objects.filter(user__brand=operator_company(request))
    elif not write and user.role == "AGENT" and user.brand_id:
        queryset = Agent.objects.filter(user=user)
    else:
        raise PermissionDenied("Only a tenant admin can manage item assignments.")
    return get_object_or_404(queryset.filter(is_active=True, user__is_active=True), pk=agent_id)


def _catalog_assignments(agent, user):
    queryset = agent.assigned_items.filter(variant__item__brand_id=agent.user.brand_id)
    business = admin_business(user)
    return queryset.filter(variant__item__type=business) if business else queryset


class AgentViewSet(StaffAccessMixin, CommercialWriteMixin, ModelViewSet):
    serializer_class = AgentSerializer
    permission_classes = [IsAdminOrSelfAgent]
    staff_access_rules = {
        "list": ["agents.view"],
        "retrieve": ["agents.view"],
        "create": ["agents.create"],
        "update": ["agents.edit"],
        "partial_update": ["agents.edit"],
        "destroy": ["agents.delete"],
        "activation": ["agents.delete"],
        "delete_info": ["agents.delete"],
        "inactive": ["agents.view", "agents.delete"],
        "lookup": ["agents.view", "customers.view", "customers.create", "customers.edit",
                   "orders.view", "orders.create", "orders.edit"],
    }

    def commercial_brand(self, request):
        return operator_company(request).pk if request.user.role in ("ADMIN", "SUB_ADMIN") else request.user.brand_id

    def commercial_write(self, request):
        return self.action in ("destroy", "activation")

    def get_queryset(self):
        user = self.request.user

        if user.role == "SUB_ADMIN":
            queryset = Agent.objects.filter(user__brand_id=operator_company(self.request).pk)
            if self.action in ("inactive",):
                return queryset.exclude(is_active=True, user__is_active=True).select_related("user").order_by("-deactivated_at", "-pk")
            if self.action in ("destroy", "activation", "retrieve", "delete_info", "update", "partial_update"):
                return queryset.select_related("user").order_by("-id")
            return queryset.filter(is_active=True, user__is_active=True).select_related("user").order_by("-id")
        if user.role == "ADMIN":
            return Agent.objects.filter(user__brand=operator_company(self.request), is_active=True, user__is_active=True).order_by("-id")

        return Agent.objects.filter(user=user, is_active=True).order_by('-id')

    @transaction.atomic
    def perform_create(self, serializer):
        company = operator_company(self.request)
        require_capacity(company.pk, "agents")
        serializer.save(brand=company)

    @transaction.atomic
    def perform_update(self, serializer):
        serializer.save()

    @action(detail=False, methods=["get"], url_path="lookup")
    def lookup(self, request):
        """Minimal active-agent choices for customer and order forms."""
        agents = (
            Agent.objects.filter(user__brand_id=operator_company(self.request).pk,
                                 is_active=True, user__is_active=True)
            .select_related("user").order_by("user__display_name", "user__username")
        )
        search = (request.query_params.get("search") or "").strip()
        if search:
            agents = agents.filter(
                Q(user__username__icontains=search)
                | Q(user__display_name__icontains=search)
                | Q(user__email__icontains=search)
            )
        return Response([
            {
                "id": agent.pk,
                "contact": agent.contact,
                "user": {
                    "id": agent.user_id,
                    "username": agent.user.username,
                    "email": agent.user.email,
                    "display_name": agent.user.display_name,
                },
            }
            for agent in agents[:200]
        ])

    @action(detail=True, methods=["get"])
    def delete_info(self, request, pk=None):
        agent = self.get_object()
        context = operating_context(agent.user.brand_id)
        customers = context.scope(company_customers(agent.user.brand_id))
        customers_count = customers.filter(agent=agent).count()
        orders_count = (
            context.scope(Order.objects.filter(agent=agent, customer__in=customers)).exclude(status="DRAFT").count()
        )
        return Response(
            {
                "customers_count": customers_count,
                "orders_count": orders_count,
                "transferable_agents": [],
            }
        )

    @action(detail=False, methods=["get"])
    def inactive(self, request):
        agents = (Agent.objects.filter(user__brand=operator_company(request))
                  .exclude(is_active=True, user__is_active=True)
                  .select_related("user").order_by("-deactivated_at", "-pk"))
        return Response(InactiveAgentSerializer(agents, many=True).data)

    @action(detail=True, methods=["post"])
    def activation(self, request, pk=None):
        serializer = AgentActivationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        return self._set_active(request, pk, serializer.validated_data["active"])

    def destroy(self, request, *args, **kwargs):
        if request.data.get("action", "deactivate") != "deactivate":
            return Response({"error": "Use agent deactivation to keep the account history."}, status=400)
        return self._set_active(request, kwargs["pk"], False)

    @transaction.atomic
    def _set_active(self, request, pk, active):
        company = operator_company(request)
        pin_error = check_admin_pin(request, required=request.user.role == "ADMIN")
        if pin_error:
            return pin_error
        agent = get_object_or_404(
            Agent.objects.select_related("user").select_for_update().filter(user__brand=company), pk=pk,
        )
        if active != agent.is_active or active != agent.user.is_active:
            if active:
                require_capacity(company.pk, "agents")
            with defer_publication_changes(company.pk):
                agent.set_active(active)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AgentActivationSerializer(serializers.Serializer):
    active = serializers.BooleanField()


class AgentDetail(StaffAccessMixin, APIView):
    permission_classes = [IsAuthenticated]
    staff_access_rules = {"GET": ["agents.view"]}

    def get(self, request, user_id):
        if request.user.role in ("ADMIN", "SUB_ADMIN"):
            agents = Agent.objects.filter(user__brand=operator_company(request))
        else:
            agents = Agent.objects.filter(user=request.user)
        agent = get_object_or_404(agents, user_id=user_id)
        serializer = AgentSerializer(agent, context={"request": request})
        return Response(serializer.data)


class AgentItemsView(APIView):
    permission_classes = [IsAdminOrSelfAgent]

    def get(self, request, agent_id):
        agent = _catalog_agent(request, agent_id)
        biz = admin_business(request.user)
        qs = (
            _catalog_assignments(agent, request.user)
            .filter(variant__item__is_deleted=False)
            .select_related("variant__item")
            .prefetch_related("variant__sizes")
        )
        if biz:
            qs = qs.filter(variant__item__type=biz)
        qs = qs.order_by('-id')

        item_groups = defaultdict(list)
        for ai in qs:
            item_groups[ai.variant.item_id].append(ai)

        result = []
        for item_id, agent_items in item_groups.items():
            item_obj = agent_items[0].variant.item
            result.append(
                AgentItemListSerializer.from_assigned_variants(
                    item_obj, agent_items, request
                )
            )
        return Response(result)

    @transaction.atomic
    def post(self, request, agent_id):
        agent = _catalog_agent(request, agent_id, write=True)
        agent = get_object_or_404(
            Agent.objects.select_for_update()
            .select_related("user")
            .filter(
                user__brand_id=agent.user.brand_id,
                is_active=True,
                user__is_active=True,
            ),
            pk=agent.pk,
        )
        variant_ids = request.data.get("variant_ids")

        if not isinstance(variant_ids, list):
            return Response(
                {"error": "variant_ids must be a list"},
                status=status.HTTP_400_BAD_REQUEST,
            )
        if any(type(variant_id) is not int or variant_id < 1 for variant_id in variant_ids):
            return Response(
                {"error": "variant_ids must contain positive integer IDs"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        biz = admin_business(request.user)
        candidates = ItemVariant.objects.select_for_update().filter(
            item__brand_id=agent.user.brand_id,
            item__is_deleted=False,
            id__in=variant_ids,
        )
        if biz:
            candidates = candidates.filter(item__type=biz)
        variants_by_id = {variant.id: variant for variant in candidates}
        if set(variant_ids) != set(variants_by_id):
            return Response(
                {"error": "One or more variants are unavailable for this agent."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        existing_qs = _catalog_assignments(agent, request.user)
        existing_variant_ids = set(
            existing_qs.values_list("variant_id", flat=True)
        )
        incoming_variant_ids = set(variant_ids)

        ids_to_remove = existing_variant_ids - incoming_variant_ids
        if ids_to_remove:
            existing_qs.filter(variant_id__in=ids_to_remove).delete()

        ids_to_add = incoming_variant_ids - existing_variant_ids
        assigned_count = 0
        for variant_id in ids_to_add:
            _, created = AgentItem.objects.get_or_create(
                agent=agent,
                variant=variants_by_id[variant_id],
            )
            if created:
                assigned_count += 1

        qs = (
            _catalog_assignments(agent, request.user)
            .filter(variant__item__is_deleted=False)
            .select_related("variant__item")
            .prefetch_related("variant__sizes")
            .all()
        )
        item_groups = defaultdict(list)
        for ai in qs:
            item_groups[ai.variant.item_id].append(ai)

        result = []
        for item_id, agent_items in item_groups.items():
            item_obj = agent_items[0].variant.item
            result.append(
                AgentItemListSerializer.from_assigned_variants(
                    item_obj, agent_items, request
                )
            )

        if assigned_count > 0:
            notify_user_safely(
                agent.user_id,
                "Items Assigned",
                f"{assigned_count} item{'s' if assigned_count > 1 else ''} have been assigned to you",
                data={"type": "item_assignment"},
            )

        return Response(result)

    def delete(self, request, agent_id):
        agent = _catalog_agent(request, agent_id, write=True)
        _catalog_assignments(agent, request.user).delete()
        return Response(status=status.HTTP_204_NO_CONTENT)

class AgentItemDetailView(APIView):
    permission_classes = [IsAdminOrSelfAgent]

    def delete(self, request, agent_id, variant_id):
        agent = _catalog_agent(request, agent_id, write=True)
        agent_item = get_object_or_404(
            _catalog_assignments(agent, request.user), variant_id=variant_id
        )

        biz = admin_business(request.user)
        if biz and agent_item.variant.item.type != biz:
            return Response({"error": "Not found"}, status=404)

        agent_item.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AgentItemTransferView(APIView):
    permission_classes = [IsAdminOrSelfAgent]

    def post(self, request, agent_id):
        source_agent = _catalog_agent(request, agent_id, write=True)
        target_agent_id = request.data.get("target_agent_id")
        
        if not target_agent_id:
            return Response(
                {"error": "target_agent_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
            
        target_agent = _catalog_agent(request, target_agent_id, write=True)
        
        if source_agent.id == target_agent.id:
            return Response(
                {"error": "Source and target agents cannot be the same."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        biz = admin_business(request.user)
        source_items = _catalog_assignments(source_agent, request.user).filter(
            variant__item__is_deleted=False
        )
        
        if biz:
            source_items = source_items.filter(variant__item__type=biz)
            
        if not source_items.exists():
            return Response(
                {"message": "No items to transfer."},
                status=status.HTTP_200_OK
            )
            
        target_existing_variants = set(
            target_agent.assigned_items.values_list("variant_id", flat=True)
        )
        
        assigned_count = 0
        with transaction.atomic():
            for item in source_items:
                if item.variant_id not in target_existing_variants:
                    AgentItem.objects.create(agent=target_agent, variant_id=item.variant_id)
                    assigned_count += 1
                    
            source_items.delete()

        if assigned_count > 0:
            notify_user_safely(
                target_agent.user_id,
                "Items Transferred",
                f"{assigned_count} item{'s' if assigned_count > 1 else ''} have been transferred to you",
                data={"type": "item_assignment"},
            )

        return Response(
            {"message": "Items successfully transferred."},
            status=status.HTTP_200_OK
        )


class AgentItemCopyView(APIView):
    permission_classes = [IsAdminOrSelfAgent]

    def post(self, request, agent_id):
        source_agent = _catalog_agent(request, agent_id, write=True)
        target_agent_id = request.data.get("target_agent_id")
        
        if not target_agent_id:
            return Response(
                {"error": "target_agent_id is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
            
        target_agent = _catalog_agent(request, target_agent_id, write=True)
        
        if source_agent.id == target_agent.id:
            return Response(
                {"error": "Source and target agents cannot be the same."},
                status=status.HTTP_400_BAD_REQUEST,
            )

        biz = admin_business(request.user)
        source_items = _catalog_assignments(source_agent, request.user).filter(
            variant__item__is_deleted=False
        )
        
        if biz:
            source_items = source_items.filter(variant__item__type=biz)
            
        if not source_items.exists():
            return Response(
                {"message": "No items to copy."},
                status=status.HTTP_200_OK
            )
            
        target_existing_variants = set(
            target_agent.assigned_items.values_list("variant_id", flat=True)
        )
        
        assigned_count = 0
        with transaction.atomic():
            for item in source_items:
                if item.variant_id not in target_existing_variants:
                    AgentItem.objects.create(agent=target_agent, variant_id=item.variant_id)
                    assigned_count += 1
                    
        if assigned_count > 0:
            notify_user_safely(
                target_agent.user_id,
                "Items Copied",
                f"{assigned_count} item{'s' if assigned_count > 1 else ''} have been copied to you",
                data={"type": "item_assignment"},
            )

        return Response(
            {"message": "Items successfully copied."},
            status=status.HTTP_200_OK
        )
