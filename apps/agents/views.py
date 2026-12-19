from django.shortcuts import get_object_or_404
from rest_framework.exceptions import PermissionDenied
from rest_framework import status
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
)
from apps.items.models import ItemVariant
from apps.notification.utils import notify_user_safely
from apps.orders.models import Order
from apps.sync.events import defer_publication_changes, record_change
from apps.business.commercial_views import CommercialWriteMixin
from apps.business.datasets import operating_context
from apps.business.subscriptions import require_capacity
from apps.tally.customer_workflow import company_customers
from apps.tally.permissions import admin_company

from .models import Agent, AgentItem
from .serializers import AgentItemListSerializer, AgentSerializer


def _catalog_agent(request, agent_id, *, write=False):
    user = request.user
    if user.role == "ADMIN":
        queryset = Agent.objects.filter(user__brand=admin_company(request))
    elif not write and user.role == "AGENT" and user.brand_id:
        queryset = Agent.objects.filter(user=user)
    else:
        raise PermissionDenied("Only a tenant admin can manage item assignments.")
    return get_object_or_404(queryset.filter(is_active=True, user__is_active=True), pk=agent_id)


def _catalog_assignments(agent, user):
    queryset = agent.assigned_items.filter(variant__item__brand_id=agent.user.brand_id)
    business = admin_business(user)
    return queryset.filter(variant__item__type=business) if business else queryset


class AgentViewSet(CommercialWriteMixin, ModelViewSet):
    serializer_class = AgentSerializer
    permission_classes = [IsAdminOrSelfAgent]

    def commercial_brand(self, request):
        return admin_company(request).pk if request.user.role == "ADMIN" else request.user.brand_id

    def commercial_write(self, request):
        return request.method == "DELETE"

    def get_queryset(self):
        user = self.request.user

        if user.role == "SUB_ADMIN" and self.request.method == "GET":
            return Agent.objects.filter(user__brand_id=user.brand_id, is_active=True, user__is_active=True).order_by("-id")
        if user.role == "ADMIN":
            return Agent.objects.filter(user__brand=admin_company(self.request), is_active=True, user__is_active=True).order_by("-id")

        return Agent.objects.filter(user=user, is_active=True).order_by('-id')

    @transaction.atomic
    def perform_create(self, serializer):
        company = admin_company(self.request)
        require_capacity(company.pk, "agents")
        serializer.save(brand=company)

    @transaction.atomic
    def perform_update(self, serializer):
        serializer.save()

    @action(detail=True, methods=["get"])
    def delete_info(self, request, pk=None):
        agent = self.get_object()
        context = operating_context(agent.user.brand_id)
        customers = context.scope(company_customers(agent.user.brand_id))
        customers_count = customers.filter(agent=agent).count()
        orders_count = (
            context.scope(Order.objects.filter(agent=agent, customer__in=customers)).exclude(status="DRAFT").count()
        )
        other_agents = self.get_queryset().exclude(id=agent.id) if request.user.role == "ADMIN" else Agent.objects.none()
        transferable_agents = [
            {"id": a.id, "name": a.user.username} for a in other_agents
        ]
        return Response(
            {
                "customers_count": customers_count,
                "orders_count": orders_count,
                "transferable_agents": transferable_agents,
            }
        )

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        company = admin_company(request)
        pin_error = check_admin_pin(request)
        if pin_error:
            return pin_error

        agent = self.get_object()
        action_param = request.data.get("action", "deactivate")

        if action_param == "transfer":
            transfer_to_id = request.data.get("transfer_to_id")
            if not transfer_to_id:
                return Response(
                    {"error": "transfer_to_id is required for transfer action."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                target_agent = Agent.objects.get(
                    id=transfer_to_id, user__brand=company, is_active=True, user__is_active=True,
                )
            except Agent.DoesNotExist:
                return Response(
                    {"error": "Target agent not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )

            customers = operating_context(company.pk).require().scope(company_customers(company.pk)).filter(
                agent=agent, source="LEGACY",
            )
            if target_agent.pk == agent.pk or agent.customers.exclude(pk__in=customers).exists():
                return Response({"error": "Customer ownership or Tally assignment requires review."}, status=409)
            with defer_publication_changes(company.pk):
                transferred = list(customers.values_list("pk", "dataset_id"))
                customers.update(agent=target_agent, company=company)
                for customer_id, dataset_id in transferred:
                    record_change(company.pk, "customer", customer_id, "invalidated", f"agent:{agent.pk}",
                                  dataset_id=dataset_id)
                    record_change(company.pk, "customer", customer_id, "updated", f"agent:{target_agent.pk}",
                                  dataset_id=dataset_id)
                agent.hard_delete()
            return Response(status=status.HTTP_204_NO_CONTENT)

        agent.soft_delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AgentDetail(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, user_id):
        if request.user.role == "ADMIN":
            agents = Agent.objects.filter(user__brand=admin_company(request))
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
        variant_ids = request.data.get("variant_ids", [])

        if not isinstance(variant_ids, list):
            return Response(
                {"error": "variant_ids must be a list"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        biz = admin_business(request.user)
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
            try:
                candidates = ItemVariant.objects.filter(item__brand_id=agent.user.brand_id)
                if biz:
                    candidates = candidates.filter(item__type=biz)
                variant = candidates.get(id=variant_id)
                AgentItem.objects.create(agent=agent, variant=variant)
                assigned_count += 1
            except ItemVariant.DoesNotExist:
                pass

        qs = (
            _catalog_assignments(agent, request.user)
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
        source_items = _catalog_assignments(source_agent, request.user)
        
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
        source_items = _catalog_assignments(source_agent, request.user)
        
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
