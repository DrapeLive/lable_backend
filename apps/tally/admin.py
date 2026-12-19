from django.contrib import admin
from django.db.models import F

from .models import (
    TallyAgent,
    TallyAgentGroupAssignment,
    TallyBillOutstanding,
    TallyCompanyConnection,
    TallyConnectorApiKey,
    TallyCustomerOutstanding,
    TallyLedger,
    TallyLedgerGroup,
    TallyOutstandingSnapshot,
    TallyRegistrationKey,
    TallySyncBatch,
    TallySyncRun,
)
from .operating_scope import accounting


class CommercialReadOnlyAdmin(admin.ModelAdmin):
    def get_queryset(self, request):
        queryset = super().get_queryset(request)
        company = request.user.brand
        if not company:
            return queryset.none()
        if self.model is TallyBillOutstanding:
            snapshots = accounting(TallyOutstandingSnapshot.objects.all(), company)
            return queryset.filter(
                snapshot__in=snapshots, ledger__company=company, ledger__connection_id=F("snapshot__connection_id"),
            )
        if self.model is TallySyncBatch:
            return queryset.filter(run__in=accounting(TallySyncRun.objects.all(), company))
        return accounting(queryset, company)

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False


class CredentialMetadataAdmin(CommercialReadOnlyAdmin):
    exclude = ("token_hash", "registration_key_hash", "key_hash")

    def get_queryset(self, request):
        return self.model.objects.all() if request.user.is_superuser else self.model.objects.none()

    def has_view_permission(self, request, obj=None):
        return request.user.is_superuser

    def has_module_permission(self, request):
        return request.user.is_superuser


@admin.register(TallyCompanyConnection)
class TallyCompanyConnectionAdmin(CommercialReadOnlyAdmin):
    list_display = ("name", "external_id", "company", "status", "is_enabled", "accounting_config_state", "last_successful_sync_at")
    list_filter = ("status", "is_enabled")
    search_fields = ("name", "external_id", "company__name")


@admin.register(TallyAgent)
class TallyAgentAdmin(CredentialMetadataAdmin):
    list_display = ("name", "identifier", "connection", "is_active", "registered_at", "last_seen_at")
    list_filter = ("is_active",)
    search_fields = ("name", "machine_name", "identifier", "connection__name")


@admin.register(TallyConnectorApiKey)
class TallyConnectorApiKeyAdmin(CredentialMetadataAdmin):
    list_display = ("id", "name", "company", "key_prefix", "expires_at", "last_used_at", "revoked_at", "created_at")
    list_filter = ("company", "revoked_at")
    search_fields = ("name", "key_prefix", "company__name")


@admin.register(TallyRegistrationKey)
class TallyRegistrationKeyAdmin(CredentialMetadataAdmin):
    list_display = ("id", "company", "key_prefix", "expires_at", "used_at", "revoked_at", "created_at")
    list_filter = ("company", "used_at", "revoked_at")
    search_fields = ("key_prefix", "company__name")


@admin.register(TallyLedgerGroup)
class TallyLedgerGroupAdmin(CommercialReadOnlyAdmin):
    list_display = ("path", "name", "company", "connection", "depth", "last_seen_at")
    search_fields = ("name", "path", "external_id")


@admin.register(TallyLedger)
class TallyLedgerAdmin(CommercialReadOnlyAdmin):
    list_display = ("name", "group_path", "company", "is_customer", "customer", "last_seen_at")
    list_filter = ("is_customer",)
    search_fields = ("name", "external_id", "group_path")


@admin.register(TallyOutstandingSnapshot)
class TallyOutstandingSnapshotAdmin(CommercialReadOnlyAdmin):
    list_display = ("connection", "snapshot_at", "status", "total_receivable", "total_credit")
    list_filter = ("status",)
    search_fields = ("connection__name", "sync_run__sync_id")


@admin.register(TallyCustomerOutstanding)
class TallyCustomerOutstandingAdmin(CommercialReadOnlyAdmin):
    list_display = ("ledger", "signed_balance", "receivable_amount", "credit_amount", "snapshot")
    search_fields = ("ledger__name",)


@admin.register(TallyBillOutstanding)
class TallyBillOutstandingAdmin(CommercialReadOnlyAdmin):
    list_display = ("bill_reference", "ledger", "pending_amount", "due_date", "snapshot")
    search_fields = ("bill_reference", "ledger__name")


@admin.register(TallyAgentGroupAssignment)
class TallyAgentGroupAssignmentAdmin(CommercialReadOnlyAdmin):
    list_display = ("agent", "group", "include_nested", "company", "updated_at")
    list_filter = ("include_nested",)
    search_fields = ("agent__user__username", "group__path")


@admin.register(TallySyncRun)
class TallySyncRunAdmin(CommercialReadOnlyAdmin):
    list_display = ("sync_id", "connection", "status", "source_snapshot_at", "received_ledger_count", "started_at")
    list_filter = ("status",)
    search_fields = ("sync_id", "connection__name")


@admin.register(TallySyncBatch)
class TallySyncBatchAdmin(CommercialReadOnlyAdmin):
    list_display = ("run", "batch_index", "record_count", "received_at")
    search_fields = ("run__sync_id",)
