from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.http import JsonResponse
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.filters import SearchFilter
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet

from apps.accounts.permissions import OPERATOR_ROLES, check_admin_pin, operator_company
from apps.accounts.staff_access import StaffAccessMixin, enforce_staff_access
from apps.agents.models import Agent
from apps.business.commercial_views import CommercialWriteMixin, check_workspace
from apps.business.datasets import commercial_operation, operating_context
from apps.business.subscriptions import feature_enabled, require_capacity
from apps.orders.models import Order
from apps.notification.utils import notify_user_safely
from apps.tally.customer_workflow import CUSTOMER_ACCOUNTING_FIELDS, authorized_customers, company_customers
from apps.tally.permissions import IsTallyAdmin, admin_company
from transports.models import Transport

from .models import Customer
from .serializers import CustomerSerializer


def _customer_admin_company(request):
    if request.user.is_superuser:
        return admin_company(request)
    if request.user.brand_id is None:
        raise PermissionDenied("An active tenant membership is required.")
    return request.user.brand


class CustomerPagination(PageNumberPagination):
    page_size = 50
    page_size_query_param = "page_size"
    max_page_size = 100


class CustomerViewSet(StaffAccessMixin, CommercialWriteMixin, ModelViewSet):
    serializer_class = CustomerSerializer
    permission_classes = [IsAuthenticated]
    pagination_class = CustomerPagination
    filter_backends = [SearchFilter]
    search_fields = ["name", "address", "contact"]
    staff_access_rules = {
        "list": ["customers.view"],
        "retrieve": ["customers.view", "orders.view", "orders.create", "orders.edit"],
        "create": ["customers.create"],
        "update": ["customers.edit"],
        "partial_update": ["customers.edit"],
        "destroy": ["customers.delete"],
        "delete_info": ["customers.delete"],
        "lookup": ["orders.view", "orders.create", "orders.edit", "customers.view", "customers.create", "customers.edit"],
    }

    def commercial_brand(self, request):
        return self.tenant_id()

    def tenant_id(self):
        user = self.request.user
        if user.role in OPERATOR_ROLES:
            return operator_company(self.request).pk
        if user.role == "AGENT" and user.brand_id and getattr(user, "agent", None) and user.agent.is_active:
            return user.brand_id
        raise PermissionDenied("An active tenant membership is required.")

    def get_serializer_context(self):
        return {**super().get_serializer_context(), "customer_company_id": self.tenant_id(),
                "include_ledger_status": self.action == "retrieve"}

    def get_queryset(self):
        include_inactive = (self.request.user.role in OPERATOR_ROLES and
            (self.action == "retrieve" or self.request.query_params.get("include_inactive") == "true"))
        return authorized_customers(
            self.request.user, include_inactive, company_id=self.tenant_id(),
            hide_superseded=self.action == "list",
        ).order_by("-id")

    def perform_create(self, serializer):
        company_id = self.tenant_id()
        workspace = operating_context(company_id).require()
        dataset_id = workspace.dataset_id
        require_capacity(company_id, "customers", dataset_id=dataset_id)
        if self.request.user.role == "AGENT":
            customer = serializer.save(agent=self.request.user.agent, company_id=company_id, dataset_id=dataset_id)
            recipients = get_user_model().objects.filter(
                brand_id=company_id, role="ADMIN", is_active=True,
            ).values_list("pk", flat=True)
            for admin_id in recipients:
                notify_user_safely(
                    admin_id,
                    "New Customer",
                    "An agent added a customer.",
                    commercial_notice={
                        "brand_id": company_id, "dataset_id": dataset_id, "workspace_revision": workspace.provenance,
                    },
                )
        else:
            customer = serializer.save(company_id=company_id, dataset_id=dataset_id)
        if workspace.mode == "TALLY" and feature_enabled(company_id, "tally"):
            from apps.tally.services import enqueue_ledger_sync_job
            if enqueue_ledger_sync_job(customer, self.request.user) is None:
                customer.import_status = "REVIEW"
                customer.save(update_fields=["import_status"])

    @transaction.atomic
    def perform_update(self, serializer):
        from apps.tally.services import UNRESOLVED_LEDGER_ATTEMPT

        customer = serializer.instance
        changed_accounting = any(
            field in serializer.validated_data and serializer.validated_data[field] != getattr(customer, field)
            for field in CUSTOMER_ACCOUNTING_FIELDS
        )
        if changed_accounting and customer.tally_ledger_id and (customer.source == "TALLY" or customer.tally_synced_at):
            raise ValidationError("Verified accounting fields are managed by Tally. Review the ledger before changing them.")
        if changed_accounting and customer.tally_ledger_jobs.filter(
            UNRESOLVED_LEDGER_ATTEMPT, company_id=self.tenant_id(),
        ).exists():
            raise ValidationError("Accounting fields are held while the previous ledger attempt is unresolved.")
        if customer.source == "TALLY" and customer.tally_ledger_id:
            from apps.tally.operating_scope import require_operational_connection
            require_operational_connection(customer.tally_ledger.connection)
        # Persist the resolved owner before an admin clears a legacy agent link.
        serializer.save(company_id=self.tenant_id())

    @action(detail=False, methods=["get"], url_path="lookup")
    def lookup(self, request):
        """Minimal active-customer choices for order forms and pickers."""
        queryset = self.get_queryset().filter(is_active=True).select_related("agent__user", "preferred_transport")
        search = (request.query_params.get("search") or "").strip()
        if search:
            queryset = queryset.filter(Q(name__icontains=search) | Q(contact__icontains=search))
        customer_id = request.query_params.get("id")
        if customer_id:
            if not customer_id.isascii() or not customer_id.isdecimal() or len(customer_id) > 18:
                return Response({"detail": "Use a valid customer ID."}, status=400)
            queryset = queryset.filter(pk=int(customer_id))
        page = self.paginate_queryset(queryset)
        rows = page if page is not None else queryset[:100]
        data = [
            {
                "id": customer.pk,
                "name": customer.name,
                "contact": customer.contact,
                "address": customer.address,
                "gst": customer.gst,
                "agent": customer.agent_id,
                "agent_id": customer.agent_id,
                "agent_name": (
                    customer.agent.user.display_name
                    or customer.agent.user.username
                ) if customer.agent_id else None,
                "preferred_transport": customer.preferred_transport_id,
                "preferred_transport_name": customer.preferred_transport.name
                if customer.preferred_transport_id else None,
                "is_active": customer.is_active,
            }
            for customer in rows
        ]
        if page is not None:
            return self.get_paginated_response(data)
        return Response(data)

    @action(detail=True, methods=["get"])
    def delete_info(self, request, pk=None):
        customer = self.get_object()
        orders_count = (
            Order.objects.filter(customer=customer, dataset_id=customer.dataset_id).exclude(status="DRAFT").count()
        )
        return JsonResponse(
            {
                "orders_count": orders_count,
            }
        )

    def destroy(self, request, *args, **kwargs):
        if request.user.role not in OPERATOR_ROLES:
            raise PermissionDenied("Only Admin can deactivate customers.")
        pin_error = check_admin_pin(request)
        if pin_error:
            return pin_error

        customer = self.get_object()
        customer.deleted_reason = str(request.data.get("reason") or "Deactivated by Admin")
        customer.is_active = False
        customer.deactivated_at = timezone.now()
        customer.save(update_fields=["is_active", "deactivated_at", "deleted_reason"])

        return Response(status=status.HTTP_204_NO_CONTENT)


class BulkCustomerRowSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=255)
    agent = serializers.CharField(max_length=150)
    address = serializers.CharField(max_length=10000, allow_blank=True, default="")
    contact = serializers.CharField(max_length=20, allow_blank=True, default="")
    gst = serializers.CharField(max_length=20, allow_blank=True, default="")
    transport = serializers.CharField(max_length=100, allow_blank=True, default="")


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsTallyAdmin])
@transaction.atomic
def bulk_import_customers(request):
    company = _customer_admin_company(request)
    with commercial_operation(company.pk) as context:
        check_workspace(request, context)
        return _bulk_import(request, company, context.require())


def _bulk_import(request, company, context):
    rows = request.data.get("customers") if isinstance(request.data, dict) else None
    if not isinstance(rows, list) or not rows or len(rows) > 10000:
        return Response({"error": "Supply between 1 and 10000 customer rows."}, status=400)
    agents = {
        agent.user.username: agent for agent in Agent.objects.filter(
            user__brand=company, is_active=True, user__is_active=True,
        ).select_related("user")
    }
    existing_names = set(context.scope(company_customers(company.pk)).values_list("name", flat=True))
    customers, errors, ownership_error = [], [], False
    for index, row in enumerate(rows, 1):
        serializer = BulkCustomerRowSerializer(data=row)
        if not serializer.is_valid():
            errors.append({"row": index, "error": "Invalid customer fields."})
            continue
        fields = dict(serializer.validated_data)
        agent = agents.get(fields.pop("agent"))
        if agent is None:
            errors.append({"row": index, "error": "Agent unavailable in this tenant."})
            ownership_error = True
            continue
        if fields["name"] in existing_names:
            errors.append({"row": index, "error": "Customer already exists in this tenant."})
            continue
        transport_name = fields.pop("transport")
        transport = None
        if transport_name:
            matches = list(Transport.objects.filter(name__iexact=transport_name, is_active=True)[:2])
            if len(matches) != 1:
                errors.append({"row": index, "error": "Transport unavailable."})
                continue
            transport = matches[0]
        existing_names.add(fields["name"])
        customers.append(Customer(
            company=company, dataset_id=context.dataset_id, agent=agent, preferred_transport=transport, **fields,
        ))
    if ownership_error:
        return Response({"created": 0, "failed": len(rows), "errors": errors}, status=400)
    require_capacity(company.pk, "customers", len(customers), dataset_id=context.dataset_id)
    connection = None
    if context.mode == "TALLY" and feature_enabled(company.pk, "tally"):
        from apps.tally.operating_scope import operational_connections
        connection = operational_connections(company.pk, context=context).first()
        if connection is None:
            for customer in customers:
                customer.import_status = "REVIEW"
    from apps.sync.events import defer_publication_changes, record_change

    with defer_publication_changes(company.pk):
        Customer.objects.bulk_create(customers)
        for customer in customers:
            record_change(company.pk, "customer", customer.pk, "created", f"agent:{customer.agent_id}",
                          dataset_id=context.dataset_id)
    if connection is not None:
        from apps.tally.services import enqueue_ledger_sync_job
        for customer in customers:
            enqueue_ledger_sync_job(customer, request.user, connection=connection)
    return Response(
        {"created": len(customers), "failed": len(errors), **({"errors": errors} if errors else {})},
        status=207 if errors else 201,
    )
