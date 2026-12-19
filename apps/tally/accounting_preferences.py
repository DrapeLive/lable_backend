from django.shortcuts import get_object_or_404
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.business.commercial_views import check_workspace
from apps.business.datasets import operating_context
from apps.customers.models import Customer

from . import scheduling
from .models import TallyCustomerSalesLedger, TallyLedger, TallyManagementAudit
from .operating_scope import AccountingAdminWriteMixin, accounting, operational_connections
from .permissions import IsTallyAdmin, admin_company
from .services import sales_ledger_classification


class TallyScheduleView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsTallyAdmin]

    def get(self, request, connection_id):
        company = admin_company(request)
        context = operating_context(company.pk)
        check_workspace(request, context)
        get_object_or_404(operational_connections(company.pk, context=context), pk=connection_id)
        approved = scheduling.approved_intervals(context)
        return Response({"intervals": scheduling.configured_intervals(context),
                         "minimums": {key: scheduling.MINIMUM_SECONDS[key] for key, value in approved.items() if value is not None},
                         "maximum": scheduling.MAXIMUM_SECONDS, "workspace": context.metadata()})

    def patch(self, request, connection_id):
        company = admin_company(request)
        context = self._commercial_locked
        technical = get_object_or_404(operational_connections(company.pk, context=context), pk=connection_id)
        approved = scheduling.approved_intervals(context)
        supported = {key for key, value in approved.items() if value is not None}
        intervals = scheduling.validate_intervals(request.data.get("intervals"), supported)
        if intervals.keys() - supported:
            raise ValidationError("Only operations authorized for this workspace can be scheduled.")
        updated = {**scheduling.configured_intervals(context), **intervals}
        TallyManagementAudit.objects.create(company=company, connection=technical, actor=request.user,
            action=scheduling.SCHEDULE_ACTION, details={"revision": context.provenance, "intervals": updated})
        return Response({"intervals": updated, "workspace": context.metadata()})


class CustomerSalesPreferenceView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsTallyAdmin]

    def _scope(self, request, customer_id):
        company = admin_company(request)
        context = operating_context(company.pk)
        check_workspace(request, context)
        technical = get_object_or_404(operational_connections(company.pk, context=context))
        customer = get_object_or_404(context.scope(Customer.objects.filter(company=company, is_active=True)),
                                     pk=customer_id)
        return company, context, technical, customer

    def get(self, request, customer_id):
        company, context, technical, customer = self._scope(request, customer_id)
        preference = TallyCustomerSalesLedger.objects.filter(customer=customer, ledger__connection=technical,
            ledger__company=company).values("ledger_id", "voucher_type_id").first()
        return Response({"connection": technical.pk, "preference": preference, "workspace": context.metadata()})

    def patch(self, request, customer_id):
        company, context, technical, customer = self._scope(request, customer_id)
        pk = request.data.get("sales_ledger_id")
        if type(pk) is not int or pk <= 0:
            raise ValidationError({"sales_ledger_id": "Select an imported sales ledger."})
        ledger = get_object_or_404(accounting(TallyLedger.objects.all(), company, context=context)
                                   .select_related("parent_group"), pk=pk, connection=technical)
        if sales_ledger_classification(ledger) != "eligible":
            raise ValidationError({"sales_ledger_id": "Select a non-customer Sales or Income ledger."})
        preference, _ = TallyCustomerSalesLedger.objects.update_or_create(customer=customer, defaults={"ledger": ledger})
        TallyManagementAudit.objects.create(company=company, connection=technical, actor=request.user, ledger=ledger,
            action="CUSTOMER_SALES_PREFERENCE", details={"customer": customer.pk})
        return Response({"connection": technical.pk, "preference": {"ledger_id": ledger.pk,
            "voucher_type_id": preference.voucher_type_id}, "workspace": context.metadata()})
