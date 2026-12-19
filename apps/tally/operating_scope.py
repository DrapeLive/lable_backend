from django.conf import settings
from django.db.models import Exists, F, OuterRef, Q
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied

from apps.business.commercial_views import CommercialWriteMixin, check_workspace
from apps.business.datasets import operating_context

from .models import TallyAgent, TallyCompanyConnection, TallyConnectorApiKey
from .connection_lifecycle import eligible_technical_rows
from .permissions import admin_company


def operational_connections(brand_id, *, context=None):
    context = context or operating_context(brand_id)
    connections = context.scope(TallyCompanyConnection.objects.filter(company_id=brand_id))
    if not context.legacy and context.mode != "TALLY":
        return connections.none()
    preparation_credentials = TallyAgent.objects.filter(connection_id=OuterRef("pk"), is_preparation_only=True)
    permitted = ~Exists(preparation_credentials)
    if context.managed and getattr(settings, "TALLY_READ_ONLY_WORKSPACE_SWITCH_ENABLED", False):
        from .prepared_sync import active_test_scope

        scope = active_test_scope(context, allow_paused=True)
        if scope:
            # The active dataset uses its verified masters while the device stays read-only.
            permitted = Q(permitted) | Q(pk=scope["connection"], agent__pk=scope["agent"])
    candidates = eligible_technical_rows(connections).filter(permitted)
    peers = candidates.exclude(pk=OuterRef("pk"))
    if not context.legacy:
        candidates = candidates.filter(dataset_observed_guid=F("dataset__verified_tally_company_guid"),
                                       dataset_verified_at__isnull=False, dataset_verification_source="CONNECTOR_XML")
    return candidates.filter(~Exists(peers))


def accounting(queryset, company, *, context=None):
    """Operational accounting roots and their validated technical owner."""
    connections = operational_connections(company.pk, context=context)
    model = queryset.model.__name__
    if model in ("TallySyncRequest", "TallySyncRun", "TallyInvoiceSyncJob", "TallyLedgerSyncJob"):
        queryset = queryset.filter(workspace_revision=operating_context(company.pk).provenance)
    if model == "TallyCompanyConnection":
        return queryset.filter(pk__in=connections)
    if model == "TallyAgentGroupAssignment":
        return queryset.filter(
            company=company, group__company=company, group__connection__in=connections, agent__user__brand=company,
        )
    if model == "TallyCustomerOutstanding":
        return queryset.filter(
            company=company, snapshot__company=company, snapshot__connection__in=connections,
            ledger__company=company, ledger__connection_id=F("snapshot__connection_id"),
            snapshot__sync_run__company=company, snapshot__sync_run__connection_id=F("snapshot__connection_id"),
        )
    scoped = queryset.filter(company=company, connection__in=connections)
    if model == "TallyOutstandingSnapshot":
        return scoped.filter(sync_run__company=company, sync_run__connection_id=F("connection_id"))
    if model == "TallyLedger":
        scoped = scoped.filter(Q(parent_group__isnull=True) | Q(
            parent_group__company=company, parent_group__connection_id=F("connection_id"),
        ))
        from .customer_workflow import company_customers
        customers = operating_context(company.pk).scope(company_customers(company.pk))
        return scoped.filter(Q(customer__isnull=True) | Q(customer__in=customers))
    if model == "TallyLedgerGroup":
        return scoped.filter(Q(parent__isnull=True) | Q(
            parent__company=company, parent__connection_id=F("connection_id"),
        ))
    if model == "TallyManagementAudit" and operating_context(company.pk).legacy:
        scoped = queryset.filter(company=company).filter(
            Q(connection__in=connections) | Q(connection__isnull=True),
        )
    references = {
        "TallyMappingRule": ("ledger", "inventory_group", "stock_master"),
        "TallyTaxLedgerRule": ("ledger",),
        "TallyStockMasterConfiguration": ("verified_stock_master",),
        "TallySyncRequest": ("sync_run",),
        "TallyVoucher": ("sync_run",),
        "TallyManagementAudit": ("ledger", "group"),
        "TallyInvoiceSyncJob": ("ledger",),
        "TallyLedgerSyncJob": ("ledger",),
    }
    for relation in references.get(model, ()):
        scoped = scoped.filter(Q(**{f"{relation}__isnull": True}) | Q(**{
            f"{relation}__company": company, f"{relation}__connection_id": F("connection_id"),
        }))
    if model in ("TallyInvoiceSyncJob", "TallyLedgerSyncJob", "TallyManagementAudit"):
        from .customer_workflow import company_customers
        context = operating_context(company.pk)
        customers = context.scope(company_customers(company.pk))
        if model == "TallyManagementAudit":
            return scoped.filter(
                Q(old_customer__isnull=True) | Q(old_customer__in=customers),
                Q(new_customer__isnull=True) | Q(new_customer__in=customers),
            )
        scoped = scoped.filter(customer__in=customers)
        if model == "TallyInvoiceSyncJob":
            scoped = scoped.filter(order__customer__in=customers, order__dataset_id=context.dataset_id).filter(
                Q(invoice__isnull=True) | Q(invoice__customer__in=customers, invoice__dataset_id=context.dataset_id),
            )
    return scoped


def require_operational_connection(connection):
    if not operational_connections(connection.company_id).filter(pk=connection.pk, is_enabled=True).exists():
        raise PermissionDenied("This connection is outside the operational accounting workspace.")
    return connection


class AccountingAdminWriteMixin(CommercialWriteMixin):
    subscription_recovery = False

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if self.commercial_write(request) and not self.subscription_recovery:
            from apps.business.subscriptions import require_feature

            require_feature(self.commercial_brand(request), "tally")

    def commercial_brand(self, request):
        return admin_company(request).pk

    def read_context(self, request, company):
        context = operating_context(company.pk)
        if "X-StockFlow-Workspace" in request.headers:
            check_workspace(request, context)
        return context


class AccountingConnectorWriteMixin(CommercialWriteMixin):
    fleet_exempt = False
    fleet_admission = False

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        auth = request.auth
        if isinstance(auth, TallyAgent):
            authorized = TallyAgent.objects.select_for_update().filter(
                pk=auth.pk, connection_id=auth.connection_id, token_hash=auth.token_hash,
                is_active=True, revoked_at__isnull=True,
            ).first()
        else:
            authorized = TallyConnectorApiKey.objects.select_for_update().filter(
                pk=auth.pk, company_id=auth.company_id, key_hash=auth.key_hash, revoked_at__isnull=True,
            ).first()
        if authorized is None or not authorized.is_active:
            raise AuthenticationFailed("The connector credential is no longer active.")
        self.fleet_state = self.fleet_owner = None
        if not self.fleet_exempt:
            from . import fleet

            self.fleet_state, self.fleet_owner = fleet.connector_access(request)
            if self.fleet_admission:
                fleet.require_window(self.fleet_state, self.fleet_owner, request)

    def commercial_brand(self, request):
        return request.auth.company.pk

    def commercial_write(self, request):
        return True

    def workspace_precondition(self, request):
        return True
