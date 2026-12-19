import secrets
import uuid
from datetime import timedelta
from decimal import Decimal
from re import fullmatch

from django.db import transaction
from django.conf import settings
from django.db.models import Q, OuterRef, Subquery, Exists, F, Prefetch
from django.shortcuts import get_object_or_404
from django.utils import timezone
from django.utils.dateparse import parse_date
from django.contrib.auth import get_user_model
from rest_framework import status
from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.pagination import PageNumberPagination
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.agents.models import Agent
from apps.business.subscriptions import require_feature
from apps.business.commercial_views import check_workspace
from apps.business.datasets import commercial_operation, operating_context
from apps.sync.events import defer_publication_changes, record_change
from .connection_lifecycle import matches_identifier, pairing_connection
from . import accounting_incremental, actual_financial, fleet, master_sync, scheduling
from .invoice_reconciliation import (
    InvoiceReviewDecisionSerializer, invoice_review_evidence, managed_invoice_intent, record_invoice_review,
)

from .authentication import TallyAgentAuthentication, TallyApiKeyAuthentication
from .financial_capture import FINANCIAL, SUPPLIER_PAYABLES, financial_lines, financial_snapshots, financial_totals, record_financial_problem, stage_financial_batch
from .financial_reporting import (
    FinancialReports, financial_attempt, ledger_posted_vouchers, movement_voucher_payload, posted_voucher_detail,
    published_movement_versions, voucher_observation,
)
from .voucher_history import HISTORY, VERIFIED_SOURCE, bill_history, stage_financial_vouchers, voucher_versions
from .operating_scope import (
    AccountingAdminWriteMixin, AccountingConnectorWriteMixin, accounting, operational_connections,
    require_operational_connection,
)
from .models import (
    TallyAgent,
    TallyAgentGroupAssignment,
    TallyCompanyConnection,
    TallyConnectorApiKey,
    TallyCustomerOutstanding,
    TallyLedger,
    TallyLedgerGroup,
    TallyLedgerSyncJob,
    TallyLedgerSyncAction,
    TallyManagementAudit,
    TallySyncRequest,
    TallyInvoiceSyncJob,
    TallyInvoiceSyncAction,
    TallyOutstandingSnapshot,
    TallySyncRun,
    TallyVoucher,
    TallyVoucherEntry,
    TallyStockMaster,
    TallyStockMasterConfiguration,
    TallyStockGroup,
    TallyUnitOfMeasure,
    TallyVoucherType,
    TallyGstRegistration,
    TallyMappingRule,
    TallyTaxLedgerRule,
    TallyGstRate,
    TallyStockDeductionAuthorization,
)


from apps.customers.models import Customer
from apps.orders.models import Order
from apps.orders.models import DispatchInvoice
from .permissions import IsTallyAdmin, IsTallyConnector, admin_company
from . import gst
from .serializers import (
    AgentRegistrationSerializer,
    FinancialBatchSerializer,
    FinancialVoucherBatchSerializer,
    SyncFailSerializer,
    SyncStartSerializer,
    TallyAgentOptionSerializer,
    TallyConnectorKeyCreateSerializer,
    TallyConnectorKeySerializer,
    TallyConnectorMapSerializer,
    TallyGroupAssignmentSerializer,
    TallyGroupInputSerializer,
    TallyGroupsPayloadSerializer,
    TallyGroupSerializer,
    TallyGstRegistrationSerializer,
    TallyLedgerBatchSerializer,
    TallyLedgerDetailSerializer,
    TallyLedgerSerializer,
    TallyStockMasterBatchSerializer,
    TallyCustomerMappingSerializer,
    TallyManagementAuditSerializer,
    TallySyncRequestSerializer,
    TallyInvoiceSyncJobSerializer,
    PendingTallyInvoiceSerializer,
    TallyLedgerSyncJobSerializer,
    TallyOutstandingLineSerializer,
    TallyRegistrationKeyCreateSerializer,
    TallySnapshotSummarySerializer,
    TallySyncRunSerializer,
    TallyVoucherBatchSerializer,
    TallyVoucherDetailSerializer,
    TallyVoucherSerializer,
    TallyMappingRuleSerializer,
    TallyTaxLedgerRuleSerializer,
    TallyStockMasterSerializer,
    TallyStockMasterConfigurationSerializer,
    TallyMasterExtractionBatchSerializer,
    TallyStockGroupSerializer,
    TallyUnitOfMeasureSerializer,
    TallyVoucherTypeSerializer,
)
from .services import (
    SyncConflict,
    resolve_mapping_rules,
    resolve_tax_ledger_rules,
    resolve_voucher_type,
    accounting_config_readiness,
    auto_configure_accounting,
    agent_outstanding,
    auto_link_ledgers,
    current_outstanding,
    current_snapshots,
    fail_sync,
    finalize_sync,
    ledger_create_job_findings,
    ledger_snapshot_digest,
    no_gst_invoice_test_allowed,
    prepare_invoice_sync_job,
    queue_installed_optional_invoice,
    installed_optional_profile,
    installed_optional_runtime,
    installed_gst_item_pilot,
    run_timeout,
    sweep_stale_runs,
    stale_after,
    start_sync,
    sync_customers_from_ledgers,
    sales_ledger_classification,
    tax_ledger_classification,
    test_company_allowlisted,
    test_connection_authorized,
    verified_company_identity_matches,
    verified_company_guid,
    test_connection_authorized,
    upload_ledgers,
    upload_vouchers,
    upsert_groups,
    upsert_gst_registrations,
    upsert_stock_groups,
    upsert_stock_masters,
    upsert_units,
    upsert_voucher_types,
)
from .throttling import TallyAgentSyncThrottle, TallyRegistrationThrottle


def _company_agents(company):
    return Agent.objects.filter(user__brand=company)


def _agent_can_assign_to_company(agent, company):
    return agent.user.brand_id == company.id and agent.is_active and agent.user.is_active


def _company_customers(company):
    from .customer_workflow import company_customers
    return operating_context(company.pk).scope(company_customers(company.pk)).filter(is_active=True)


def _gst_registrations_payload(connection):
    return [
        {
            "id": row.id,
            "name": row.name,
            "gstin": row.gstin,
            "state": row.state,
            "registration_type": row.registration_type,
            "effective_from": row.effective_from.isoformat() if row.effective_from else None,
            "is_active": row.is_active,
            "gstr1_periodicity": row.gstr1_periodicity,
            "verified_at": row.verified_at.isoformat() if row.verified_at else None,
        }
        for row in connection.gst_registrations.order_by("-effective_from", "name")
    ]


def _accounting_config_status(connection, config, *, readiness=None):
    from .prepared_sync import active_test_scope

    config = config or {}
    optional = installed_optional_profile(connection)
    present = bool(config.get("voucher_type") and (config.get("sales_ledger") or optional))
    if readiness is None:
        readiness = accounting_config_readiness(connection, config, for_setup=True)
    valid = present and readiness["ready"]
    installed_gst = bool(optional and optional.get("verified_gst_item_profiles") and installed_optional_runtime(connection))
    return {
        "configuration_present": present,
        "accounting_config_valid": valid,
        "accounting_configured": valid,
        "installed_optional_preparation": bool(optional),
        "installed_gst_item_setup": installed_gst,
        "optional_stock_effect_approved": installed_gst and TallyStockDeductionAuthorization.objects.filter(
            company_id=connection.company_id, connection=connection,
            is_authorized=True, risk_acknowledged=True, authorized_at__lte=timezone.now(), authorized_by__isnull=False,
        ).exists(),
        "hosted_invoice_draft_enabled": bool(optional and not optional.get("job_id") and (
            master_sync.active_actual_baseline().get("profile") == master_sync.ACTUAL_SETUP
            or active_test_scope(operating_context(connection.company_id)).get("profile") == master_sync.ACTUAL_SETUP
        )),
        # Invoice readiness depends on a specific DispatchInvoice and its lines.
        "invoice_ready": None,
    }


def _is_accounting_configured(connection, config):
    return _accounting_config_status(connection, config)["accounting_configured"]


class AgentRegistrationView(APIView):
    authentication_classes = []
    permission_classes = []
    throttle_classes = [TallyRegistrationThrottle]

    def post(self, request):
        serializer = AgentRegistrationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        candidate = TallyAgent.objects.select_related("connection").filter(
            identifier=data["agent_identifier"], is_active=True, revoked_at__isnull=True, is_preparation_only=False,
        ).first()
        if candidate is None or not candidate.check_registration_key(data["registration_key"]):
            return Response({"error": "Invalid agent identifier or registration key."}, status=400)
        with commercial_operation(candidate.connection.company_id) as context:
            state = fleet.state_for(candidate.connection) if fleet.monitor_exists(context.brand_id) else None
            replacement = fleet.check_replacement(state) if state else None
            agent = (
                TallyAgent.objects.select_for_update(of=("self",))
                .select_related("connection")
                .filter(pk=candidate.pk, connection__company_id=context.brand_id, is_active=True,
                        revoked_at__isnull=True, is_preparation_only=False)
                .first()
            )
            if agent is None or not agent.check_registration_key(data["registration_key"]):
                return Response(
                    {"error": "Invalid agent identifier or registration key."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            connection = agent.connection
            if not operational_connections(context.brand_id, context=context).filter(pk=connection.pk).exists():
                return Response(
                    {"error": "This Tally connection is disabled."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            provided = (data.get("tally_company_identifier") or "").strip()
            expected_ext = (connection.external_id or "").strip()
            expected_name = (connection.name or "").strip()
            if not matches_identifier(connection, provided):
                return Response(
                    {"error": "The Tally company does not match this registration."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            provided_name = (data.get("tally_company_name") or "").strip()
            if (
                provided_name
                and expected_name
                and not connection.dataset_id
                and provided_name != expected_name
                and provided_name.lower() not in {expected_ext.lower(), expected_name.lower()}
            ):
                return Response(
                    {"error": "The Tally company name does not match this registration."},
                    status=status.HTTP_400_BAD_REQUEST,
                )

            token = agent.issue_token()
            agent.name = data.get("name") or agent.name
            agent.machine_name = data.get("machine_name") or ""
            agent.app_version = data.get("app_version") or ""
            agent.save(
                update_fields=[
                    "name",
                    "machine_name",
                    "app_version",
                    "token_prefix",
                    "token_hash",
                    "registration_key_hash",
                    "registered_at",
                ]
            )
            if state:
                fleet.complete_replacement(state, agent, replacement)
            if data.get("tally_company_name"):
                connection.name = data["tally_company_name"]
            if connection.status == "PENDING":
                connection.status = "CONNECTED"
            # Keep the legacy transport hint for existing clients. Pairing does
            # not attest verified company GUID or modify dataset identity.
            if context.legacy and not connection.verified_company_identifier:
                connection.verified_company_identifier = expected_ext
            connection.save(
                update_fields=[
                    "name",
                    "status",
                    "verified_company_identifier",
                    "updated_at",
                ]
            )

        return Response(
            {
                "token": token,
                "token_type": "Bearer",
                "agent_identifier": str(agent.identifier),
                "company": connection.company.name,
                "tally_company": connection.name or connection.external_id,
            }
        )


def _is_agent(auth):
    return isinstance(auth, TallyAgent)


def _claimant(auth):
    return str(auth.identifier) if _is_agent(auth) else f"api-key:{auth.pk}"


def _check_claim_attempt(request, job):
    attempt = request.headers.get("X-Tally-Claim-Attempt")
    if (job.attempt_count > 1 or attempt is not None) and attempt != str(job.attempt_count):
        raise ValidationError("This connector claim has been superseded.")


def _connector_failure(status_value):
    if status_value in ("FAILED", "NEEDS_REVIEW", "UNKNOWN_OUTCOME"):
        return "Connector reported an unsuccessful or uncertain operation."
    return ""


def _connector_connections(auth):
    context = operating_context(auth.company.pk)
    connections = operational_connections(auth.company.pk, context=context)
    if _is_agent(auth):
        return connections.filter(pk=auth.connection_id)
    if context.managed:
        enrolled = TallyAgent.objects.filter(
            connection_id=OuterRef("pk"), is_active=True, is_preparation_only=False, revoked_at__isnull=True,
        ).exclude(token_hash="").exclude(token_prefix="")
        return connections.filter(Exists(enrolled))
    return connections


def _connector_connection(auth, identifier):
    if _is_agent(auth):
        connection = auth.connection
        if identifier and not matches_identifier(connection, identifier):
            raise ValidationError(
                {"tally_company_identifier": "Does not match this Tally company."}
            )
        if not connection.is_enabled:
            raise ValidationError({"detail": "This Tally connection is disabled."})
        return require_operational_connection(connection)
    connection = _connector_connections(auth).first()
    if connection is None or not matches_identifier(connection, identifier):
        raise ValidationError(
            {
                "tally_company_identifier": (
                    "This Tally company is not mapped to your business. "
                    "Map it in the Tally agent settings."
                )
            }
        )
    return connection


def _connector_run(request, sync_id, *, allow_financial=False, allow_master=False):
    auth = request.auth
    qs = TallySyncRun.objects.select_related("snapshot", "connection").filter(
        company_id=F("connection__company_id"),
        workspace_revision=operating_context(auth.company.pk).provenance,
        connection__in=_connector_connections(auth),
    )
    if _is_agent(auth):
        qs = qs.filter(connection=auth.connection)
    else:
        qs = qs.filter(connection__company=auth.company)
    try:
        run = qs.get(sync_id=sync_id)
    except (TallySyncRun.DoesNotExist, ValueError, TypeError):
        return None
    if hasattr(run, "snapshot") and "ledger_vouchers" in run.snapshot.reconciliation:
        raise PermissionDenied("Voucher browsing batches use the original fleet window.")
    if hasattr(run, "snapshot") and FINANCIAL in run.snapshot.reconciliation:
        if not allow_financial or not _is_agent(auth) or auth.pk != run.agent_id:
            raise PermissionDenied("This route does not accept the financial capture.")
    isolated_master = hasattr(run, "snapshot") and master_sync.MASTER in run.snapshot.reconciliation
    isolated_accounting = hasattr(run, "snapshot") and accounting_incremental.WINDOW in run.snapshot.reconciliation.get(FINANCIAL, {})
    if isolated_master and not allow_master:
        raise PermissionDenied("This route does not accept master capture pages.")
    request_row = run.requests.exclude(scheduling={}).first()
    if fleet.monitor_exists(auth.company.pk):
        state, owner = fleet.connector_access(request)
        saved_owner = request_row.scheduling.get("fleet_owner") if request_row else (
            run.snapshot.reconciliation.get("fleet_owner") if hasattr(run, "snapshot") else None)
        fleet.require_owner(state, owner, saved_owner)
        if hasattr(run, "snapshot") and run.snapshot.reconciliation.get(FINANCIAL, {}).get("routine_authority"):
            fleet.require_window(state, owner, request, admitted=True)
            if run.snapshot.reconciliation.get("provider_window") != request.headers.get("X-Tally-Provider-Window"):
                raise scheduling.WorkBlocked("Use the original authorized financial provider window.")
    if request_row:
        scheduling.require_claim(request_row, run.connection, auth, request.headers.get("X-Tally-Work-Lease"),
                                 active=run.status == "RUNNING")
    if isolated_master:
        profile = master_sync.admission(run.snapshot.reconciliation[master_sync.MASTER])
        master_sync.require_profile(run.connection, auth, profile)
        _isolated_provider_window(request, request_row, profile, active=run.status == "RUNNING")
    if isolated_accounting:
        accounting_incremental.require_synthetic(run.connection, auth)
        _isolated_provider_window(request, request_row, accounting_incremental.ADMISSION, active=run.status == "RUNNING")
    return run


def _isolated_provider_window(request, row, profile, *, active=True):
    state, owner = fleet.connector_access(request)
    if (state is None or not row or not row.scheduling.get(profile) or not row.scheduling.get("provider_started")
            or row.scheduling.get("fleet_window") != request.headers.get("X-Tally-Provider-Window")):
        raise scheduling.WorkBlocked("Use the original admitted provider window.")
    fleet.require_owner(state, owner, row.scheduling.get("fleet_owner"))
    if active:
        fleet.require_window(state, owner, request, admitted=True)


def _connector_runs(auth):
    qs = TallySyncRun.objects.select_related("snapshot").filter(
        company_id=F("connection__company_id"),
        workspace_revision=operating_context(auth.company.pk).provenance,
        connection__in=_connector_connections(auth),
    )
    if _is_agent(auth):
        return qs.filter(connection=auth.connection)
    return qs.filter(connection__company=auth.company)


def _paginated_list_response(queryset, request, view, serializer_class):
    paginator = OutstandingPagination()
    page = paginator.paginate_queryset(queryset, request, view=view)
    if page is not None:
        return paginator.get_paginated_response(serializer_class(page, many=True).data)
    return Response(
        {
            "count": queryset.count(),
            "next": None,
            "previous": None,
            "results": serializer_class(queryset, many=True).data,
        }
    )


class SyncTransportWriteMixin(AccountingConnectorWriteMixin):
    commercial_lane = "accounting"


class SyncStartView(SyncTransportWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]
    throttle_classes = [TallyAgentSyncThrottle]

    def commercial_scope(self, request):
        data = request.data
        if isinstance(data, dict) and (master_sync.MASTER in data or FINANCIAL in data):
            return super().commercial_scope(request)
        return commercial_operation(self.commercial_brand(request))

    @transaction.atomic
    def post(self, request):
        require_feature(request.auth.company.pk, "tally")
        serializer = SyncStartSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        routine = data.pop("routine_finance", False)
        if FINANCIAL in data and not _is_agent(request.auth):
            raise PermissionDenied("Financial capture requires an authenticated registered connector.")
        if _is_agent(request.auth):
            agent = request.auth
            connection = _connector_connection(agent, data["tally_company_identifier"])
            provided_agent = data.get("agent_identifier")
            if provided_agent and str(provided_agent) != str(agent.identifier):
                raise ValidationError(
                    {"agent_identifier": "Does not match the authenticated agent."}
                )
        else:
            connection = _connector_connection(
                request.auth, data["tally_company_identifier"]
            )
            agent = None
            provided_agent = data.get("agent_identifier")
            if provided_agent:
                agent = TallyAgent.objects.filter(
                    identifier=provided_agent, connection=connection, is_active=True
                ).first()
                if agent is None:
                    raise ValidationError(
                        {
                            "agent_identifier": (
                                "No active agent with this identifier is registered "
                                "for this Tally connection."
                            )
                        }
                    )
        request_row = None
        isolated_master = master_sync.MASTER in data
        master_profile = (master_sync.ADMISSION if isolated_master
                          and data[master_sync.MASTER].get("profile") in tuple(master_sync.ACTUAL_COMPONENTS)
                          else "synthetic_master")
        actual_capture = data.get(FINANCIAL, {}).get("protocol") == actual_financial.PROTOCOL
        from .company_onboarding import governed

        if governed(connection.pk) and master_profile != master_sync.ADMISSION and not actual_capture:
            raise PermissionDenied("This company requires approved XML master or financial evidence.")
        if (getattr(settings, "TALLY_ACTUAL_DOCKER_QUALIFICATION", False)
            and master_profile != master_sync.ADMISSION and not actual_capture):
            raise PermissionDenied("Only approved actual XML staging is available in this service.")
        isolated_accounting = accounting_incremental.WINDOW in data.get(FINANCIAL, {})
        isolated = isolated_master or isolated_accounting
        managed = operating_context(connection.company_id).managed
        if managed:
            active = scheduling.claimed_work(connection)
            if active and data.get("sync_request_id") != active.pk:
                raise scheduling.WorkBlocked()
            if FINANCIAL in data and not isolated_accounting and data.get("sync_request_id") is not None:
                raise ValidationError("The master request does not authorize a financial capture.")
            if (FINANCIAL not in data and data.get("sync_request_id") is None
                    and scheduling.configured_intervals(operating_context(connection.company_id)).get("master") is not None):
                raise scheduling.WorkBlocked("Claim a refresh request before starting a scheduled workspace import.")
        if data.get("sync_request_id") is not None:
            TallyCompanyConnection.objects.select_for_update().get(pk=connection.pk)
            request_row = get_object_or_404(
                TallySyncRequest.objects.select_for_update(),
                pk=data["sync_request_id"], company_id=connection.company_id,
                connection=connection, status="CLAIMED", claimed_by=_claimant(request.auth),
                workspace_revision=operating_context(connection.company_id).provenance,
            )
            if managed:
                scheduling.require_claim(request_row, connection, request.auth, request.headers.get("X-Tally-Work-Lease"))
            elif not request_row.claim_expires_at or request_row.claim_expires_at <= timezone.now():
                raise ValidationError("Sync request claim is not active.")
            if (isolated_master != bool(request_row.scheduling.get(master_profile))
                    or (not isolated_master and bool(request_row.scheduling.get(master_sync.ADMISSION)))
                    or isolated_accounting != bool(request_row.scheduling.get(accounting_incremental.ADMISSION))):
                raise scheduling.WorkBlocked("The admitted provider profile does not match this capture.")
            if request_row.sync_run_id is not None and not isolated:
                raise ValidationError("This sync request already has a run.")
            if isolated and request_row.sync_run_id is not None and request_row.sync_run.sync_id != data.get("sync_id"):
                raise ValidationError("Replay the original master run for this claim.")
        if isolated_master:
            master_sync.require_profile(connection, request.auth, master_profile)
            _isolated_provider_window(request, request_row, master_profile)
        if isolated_accounting:
            accounting_incremental.require_synthetic(connection, request.auth)
            _isolated_provider_window(request, request_row, accounting_incremental.ADMISSION)
        if self.fleet_state:
            admitted = bool(request_row and request_row.scheduling.get("provider_started"))
            fleet.require_window(self.fleet_state, self.fleet_owner, request, admitted=admitted)
            if FINANCIAL not in data:
                if not admitted:
                    raise scheduling.WorkBlocked("The enrolled master extraction must be admitted before staging.")
                fleet.require_owner(self.fleet_state, self.fleet_owner, request_row.scheduling.get("fleet_owner"))
                if request_row.scheduling.get("fleet_window") != request.headers.get("X-Tally-Provider-Window"):
                    raise scheduling.WorkBlocked("Stage the import through its original provider window.")
        if routine:
            from . import routine_financial

            terminal_master = fleet.published_window(self.fleet_state, self.fleet_owner) if self.fleet_state else None
            if not actual_capture or request_row or not terminal_master:
                raise PermissionDenied("Routine finance requires the completed master request in its original provider window.")
            current = master_sync.require_actual(connection, request.auth)
            window = self.fleet_state.installations[self.fleet_owner]["window"]
            plan = routine_financial.load(connection, current, window.get("verification_intent"))
            if (not routine_financial.matches_start(plan, data)
                    or routine_financial.assignment(plan) != window.get(routine_financial.SLOT)):
                raise PermissionDenied("The current independent financial evidence does not match the admitted run.")
            data["_routine_finance"] = {**plan, "epoch": current["epoch"], "request": terminal_master.pk}
        run, created = start_sync(connection, agent, data)
        if self.fleet_state and FINANCIAL in data:
            snapshot = run.snapshot
            if created:
                snapshot.reconciliation = {**snapshot.reconciliation, "fleet_owner": self.fleet_owner,
                    **({"provider_window": window["id"]} if routine else {})}
                snapshot.save(update_fields=["reconciliation"])
            else:
                fleet.require_owner(self.fleet_state, self.fleet_owner, snapshot.reconciliation.get("fleet_owner"))
        if request_row is not None:
            if not created and (not isolated or request_row.sync_run_id != run.pk):
                raise ValidationError("This sync request requires a new run.")
            if created:
                request_row.sync_run = run
                request_row.save(update_fields=["sync_run"])
        return Response(
            TallySyncRunSerializer(run).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


class MasterCheckpointView(SyncTransportWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication]
    permission_classes = [IsTallyConnector]
    throttle_classes = [TallyAgentSyncThrottle]

    def post(self, request):
        auth = request.auth
        connection = auth.connection
        require_operational_connection(connection)
        revision = operating_context(connection.company_id).provenance
        request_id = request.data.get("sync_request_id")
        if type(request_id) is not int or request_id < 1:
            raise ValidationError("An admitted master request is required.")
        row = get_object_or_404(TallySyncRequest, pk=request_id, company_id=connection.company_id,
                                connection=connection, workspace_revision=revision)
        scheduling.require_claim(row, connection, auth, request.headers.get("X-Tally-Work-Lease"))
        profile = master_sync.ADMISSION if row.scheduling.get(master_sync.ADMISSION) else "synthetic_master"
        approved = master_sync.require_profile(connection, auth, profile)
        _isolated_provider_window(request, row, profile)
        if (profile == master_sync.ADMISSION and "component" in request.data
                and not (request.data["component"] == "ledgers" and approved.get("named_ledger_fields"))):
            raise ValidationError("The actual master profile supports full extraction only.")
        if request.data.get("include_fingerprints", False) is not False:
            raise ValidationError("Request one pinned component page for fingerprint comparison.")
        if "component" not in request.data and {"after", "baseline", "publication", "digest"} & request.data.keys():
            raise ValidationError("A pinned fingerprint page requires an exact master component.")
        result = (master_sync.fingerprint_page(connection, revision, request.data)
                  if "component" in request.data else master_sync.read_checkpoints(connection, revision))
        return Response(result, headers={"Cache-Control": "private, no-store"})


class MasterPageView(SyncTransportWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication]
    permission_classes = [IsTallyConnector]
    throttle_classes = [TallyAgentSyncThrottle]

    def post(self, request, sync_id):
        run = _connector_run(request, sync_id, allow_master=True)
        if run is None or master_sync.MASTER not in run.snapshot.reconciliation:
            return Response({"error": "Master sync not found."}, status=status.HTTP_404_NOT_FOUND)
        return Response(master_sync.stage_page(run, request.auth, request.data))


class FinancialCheckpointView(SyncTransportWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication]
    permission_classes = [IsTallyConnector]
    throttle_classes = [TallyAgentSyncThrottle]

    def post(self, request):
        auth = request.auth
        connection = require_operational_connection(auth.connection)
        accounting_incremental.require_synthetic(connection, auth)
        revision = operating_context(connection.company_id).provenance
        request_id = request.data.get("sync_request_id")
        if type(request_id) is not int or request_id < 1:
            raise ValidationError("An admitted accounting request is required.")
        row = get_object_or_404(TallySyncRequest, pk=request_id, company_id=connection.company_id,
                               connection=connection, workspace_revision=revision)
        scheduling.require_claim(row, connection, auth, request.headers.get("X-Tally-Work-Lease"))
        _isolated_provider_window(request, row, accounting_incremental.ADMISSION)
        return Response(accounting_incremental.checkpoint_page(connection, revision,
            request.data.get("publication"), request.data.get("after")), headers={"Cache-Control": "private, no-store"})


class SyncGroupsView(AccountingConnectorWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]
    throttle_classes = [TallyAgentSyncThrottle]

    def post(self, request, sync_id):
        run = _connector_run(request, sync_id)
        if run is None:
            return Response({"error": "Sync not found."}, status=status.HTTP_404_NOT_FOUND)
        if run.status != "RUNNING":
            return Response(
                {"error": "This sync is not accepting uploads."},
                status=status.HTTP_409_CONFLICT,
            )
        serializer = TallyGroupsPayloadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        groups = list(serializer.validated_data["groups"])
        groups_by_id = {group["external_id"]: group for group in groups}
        for group in groups:
            if not group.get("path"):
                ancestors = []
                current = group
                seen = set()
                while current and current["external_id"] not in seen:
                    seen.add(current["external_id"])
                    ancestors.append(current["name"])
                    current = groups_by_id.get(current.get("parent_external_id"))
                group["path"] = "/".join(reversed(ancestors))[:1000]
        # Ensure common built-in groups exist for this connection
        existing_ext = {g.get("external_id") for g in groups}
        existing_names = {str(g.get("name") or "").strip().lower() for g in groups}
        for name in ["Cash-in-Hand", "Bank Accounts", "Sundry Debtors", "Sundry Creditors"]:
            if name.lower() not in existing_names and name not in existing_ext:
                groups.append({
                    "external_id": name,
                    "name": name,
                    "parent_external_id": "",
                    "path": name,
                    "depth": 0,
                })
        count = upsert_groups(run, groups)
        return Response({"groups": count})


class FinancialCaptureRejectionMixin:
    def dispatch(self, request, *args, **kwargs):
        response = super().dispatch(request, *args, **kwargs)
        # The authenticated rejection commits only the diagnostic after staging rolled back.
        if getattr(self, "_rejected_financial_batch", False):
            response.status_code = status.HTTP_400_BAD_REQUEST
        return response

    def _reject_financial_batch(self, run, actor, problem, detail):
        record_financial_problem(run, actor, problem)
        self._rejected_financial_batch = True
        return Response(detail)


class SyncLedgersView(FinancialCaptureRejectionMixin, SyncTransportWriteMixin, APIView):
    def commercial_scope(self, request):
        company_id = self.commercial_brand(request)
        if TallySyncRun.objects.filter(company_id=company_id, sync_id=self.kwargs["sync_id"],
                                       snapshot__reconciliation__has_key=FINANCIAL).exists():
            return super().commercial_scope(request)
        return commercial_operation(company_id)

    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]
    throttle_classes = [TallyAgentSyncThrottle]

    def post(self, request, sync_id):
        run = _connector_run(request, sync_id, allow_financial=True)
        if run is None:
            return Response({"error": "Sync not found."}, status=status.HTTP_404_NOT_FOUND)
        if hasattr(run, "snapshot") and FINANCIAL in run.snapshot.reconciliation:
            capture = run.snapshot.reconciliation[FINANCIAL]
            actual = capture["protocol"] == actual_financial.PROTOCOL
            kind = capture["capture_type"]
            if actual:
                from .serializers import ActualLedgerBalanceBatchInput, InitialMovementBalanceBatchInput, OfficialOutstandingBatchInput

                if capture.get("initial_paged"):
                    kind = actual_financial.LEDGER_BALANCE
                    batch = InitialMovementBalanceBatchInput
                elif kind in (actual_financial.OUTSTANDING, actual_financial.LEDGER_BALANCE):
                    batch = ActualLedgerBalanceBatchInput if kind == actual_financial.LEDGER_BALANCE else OfficialOutstandingBatchInput
                else:
                    raise PermissionDenied("This run requires its approved voucher batches.")
                serializer = batch(data=request.data)
            elif kind == SUPPLIER_PAYABLES:
                from .serializers import SupplierBalanceBatchSerializer

                serializer = SupplierBalanceBatchSerializer(data=request.data)
            else:
                serializer = FinancialBatchSerializer(data=request.data)
            if not serializer.is_valid():
                row_errors = serializer.errors.get("rows", [])
                keys = set().union(*(row.keys() for row in row_errors if isinstance(row, dict)))
                problem = ("currency_unverified" if "currency" in keys or "base_currency" in keys else
                           "sign_unverified" if "balance_type" in keys else "invalid_financial_batch")
                return self._reject_financial_batch(run, request.auth, problem, serializer.errors)
            try:
                result = (actual_financial.stage(run, request.auth, serializer.validated_data, kind,
                                                  wire_rows=request.data.get("rows") if capture.get("initial_paged") else None)
                          if actual else stage_financial_batch(run, request.auth, serializer.validated_data))
            except ValidationError as exc:
                problem = exc.detail.get("code", "invalid_financial_batch") if isinstance(exc.detail, dict) else "invalid_financial_batch"
                return self._reject_financial_batch(run, request.auth, str(problem), exc.detail)
            return Response(result)
        serializer = TallyLedgerBatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = upload_ledgers(
            run,
            serializer.validated_data["batch_index"],
            serializer.validated_data["ledgers"],
        )
        return Response(result)


class SyncStockMastersView(AccountingConnectorWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    def post(self, request, sync_id):
        run = _connector_run(request, sync_id)
        if run is None:
            return Response({"error": "Sync not found."}, status=status.HTTP_404_NOT_FOUND)
        if run.status != "RUNNING":
            raise SyncConflict("This sync is not accepting master uploads.")
        serializer = TallyStockMasterBatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        received = upsert_stock_masters(run, serializer.validated_data["stock_masters"])
        return Response({"received": received})


class SyncMasterExtractionView(AccountingConnectorWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    def post(self, request, sync_id):
        run = _connector_run(request, sync_id)
        if run is None:
            return Response({"error": "Sync not found."}, status=status.HTTP_404_NOT_FOUND)
        if run.status != "RUNNING":
            raise SyncConflict("This sync is not accepting master uploads.")
        serializer = TallyMasterExtractionBatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        groups_count = upsert_stock_groups(run, data.get("stock_groups", []))
        units_count = upsert_units(run, data.get("units", []))
        vouchers_count = upsert_voucher_types(run, data.get("voucher_types", []))
        gst_count = upsert_gst_registrations(run, data.get("gst_registrations", []))
        return Response({
            "stock_groups": groups_count,
            "units": units_count,
            "voucher_types": vouchers_count,
            "gst_registrations": gst_count,
        })


class SyncVouchersView(FinancialCaptureRejectionMixin, SyncTransportWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]
    throttle_classes = [TallyAgentSyncThrottle]

    def post(self, request, sync_id):
        run = _connector_run(request, sync_id, allow_financial=True)
        if run is None:
            return Response({"error": "Sync not found."}, status=status.HTTP_404_NOT_FOUND)
        if hasattr(run, "snapshot") and FINANCIAL in run.snapshot.reconciliation:
            capture = run.snapshot.reconciliation[FINANCIAL]
            if capture["capture_type"] not in (HISTORY, SUPPLIER_PAYABLES):
                raise PermissionDenied("This capture has no voucher component.")
            actual = capture["protocol"] == actual_financial.PROTOCOL
            if actual:
                from .serializers import ActualVoucherBatchInput
                serializer = ActualVoucherBatchInput(data=request.data)
            else:
                serializer = FinancialVoucherBatchSerializer(data=request.data)
            if not serializer.is_valid():
                return self._reject_financial_batch(run, request.auth, "invalid_voucher_evidence", serializer.errors)
            try:
                if actual:
                    return Response(actual_financial.stage(run, request.auth, serializer.validated_data, HISTORY,
                        wire_rows=request.data.get("vouchers") if capture.get("initial_paged") else None))
                return Response(stage_financial_vouchers(run, request.auth, serializer.validated_data, wire=request.data))
            except ValidationError as exc:
                problem = exc.detail.get("code", "invalid_voucher_evidence") if isinstance(exc.detail, dict) else "invalid_voucher_evidence"
                return self._reject_financial_batch(run, request.auth, str(problem), exc.detail)
        serializer = TallyVoucherBatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = upload_vouchers(
            run,
            serializer.validated_data["batch_index"],
            serializer.validated_data["vouchers"],
        )
        return Response(result)


class SyncFinalizeView(FinancialCaptureRejectionMixin, SyncTransportWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]
    throttle_classes = [TallyAgentSyncThrottle]

    def post(self, request, sync_id):
        run = _connector_run(request, sync_id, allow_financial=True, allow_master=True)
        if run is None:
            return Response({"error": "Sync not found."}, status=status.HTTP_404_NOT_FOUND)
        try:
            run = finalize_sync(run, actor=request.auth)
        except ValidationError as exc:
            if (not hasattr(run, "snapshot") or run.snapshot.reconciliation.get(FINANCIAL, {}).get("capture_type") not in (HISTORY, SUPPLIER_PAYABLES)
                or (isinstance(exc.detail, dict) and "missing_voucher_batches" in exc.detail)):
                raise
            problem = exc.detail.get("code", "invalid_voucher_evidence") if isinstance(exc.detail, dict) else "invalid_voucher_evidence"
            return self._reject_financial_batch(run, request.auth, str(problem), exc.detail)
        request_row = run.requests.exclude(scheduling={}).filter(status="CLAIMED").first()
        reference_changed = run.status == "FAILED" and run.errors == [master_sync.LEDGER_REFERENCE_CHANGED]
        if request_row and (run.status in ("COMPLETED", "SUPERSEDED") or reference_changed):
            scheduling.require_claim(request_row, run.connection, request.auth, request.headers.get("X-Tally-Work-Lease"))
            if run.status == "COMPLETED":
                scheduling.finish_request(request_row, "COMPLETED")
            else:
                scheduling.finish_request(request_row, "FAILED",
                                          failure="reference_changed" if reference_changed else "no_authoritative_publication")
        return Response(TallySyncRunSerializer(run).data)


class SyncFailView(SyncTransportWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]
    throttle_classes = [TallyAgentSyncThrottle]

    def post(self, request, sync_id):
        run = _connector_run(request, sync_id, allow_financial=True, allow_master=True)
        if run is None:
            return Response({"error": "Sync not found."}, status=status.HTTP_404_NOT_FOUND)
        serializer = SyncFailSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        run = fail_sync(run, ["Connector synchronization failed."], actor=request.auth)
        request_row = run.requests.exclude(scheduling={}).filter(status="CLAIMED").first()
        if request_row and run.status == "FAILED":
            scheduling.finish_request(request_row, "FAILED", failure="publication_failed")
        return Response(TallySyncRunSerializer(run).data)


class SyncStatusView(SyncTransportWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    def get(self, request):
        sweep_stale_runs(brand_id=request.auth.company.pk)
        sync_id = request.query_params.get("sync_id")
        qs = _connector_runs(request.auth)
        if sync_id:
            run = qs.filter(sync_id=sync_id).first()
            if run is None:
                return Response({"error": "Sync not found."}, status=status.HTTP_404_NOT_FOUND)
            return Response(TallySyncRunSerializer(run).data)
        run = qs.order_by("-started_at").first()
        return Response(TallySyncRunSerializer(run).data if run else {"sync_id": None})


class SyncHistoryView(SyncTransportWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    def get(self, request):
        runs = _connector_runs(request.auth)[:50]
        return Response(TallySyncRunSerializer(runs, many=True).data)


class ConnectorSyncRequestView(AccountingConnectorWriteMixin, APIView):
    fleet_admission = True
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    def get(self, request):
        require_feature(request.auth.company.pk, "tally")
        connection = _connector_connection(request.auth, request.query_params.get("tally_company_identifier"))
        now = timezone.now()
        TallyCompanyConnection.objects.filter(pk=connection.pk).update(connector_last_seen_at=now)
        context = operating_context(connection.company_id)
        if context.managed:
            scope = scheduling.credential_scope(connection, request.auth)
            intervals = scheduling.configured_intervals(context)
            rows = scheduling.request_rows(connection)
            lease = scheduling.claimed_work(connection)
            diagnostic = scheduling.master_diagnostics(connection, intervals.get("master"), now, lease=lease)
            diagnostic["workspace"] = context.event_scope
            diagnostic["connection"] = connection.pk
            result = {"request": None, "scheduling": diagnostic, "intervals": intervals}
            if request.query_params.get("status_only") == "true" or lease:
                return Response(result, headers={"Cache-Control": "private, no-store"})
            sweep_stale_runs(brand_id=connection.company_id)
            if scheduling.active_provider_work(connection):
                diagnostic.update(request_state="BLOCKED", blocked_reason="conflicting_provider_work",
                                  action="Wait for the current connector work to finish.")
                return Response(result, headers={"Cache-Control": "private, no-store"})
            row = rows.filter(status="QUEUED").order_by("requested_at", "pk").first()
            if row and row.scheduling.get("requested_installation") not in (None, self.fleet_owner):
                return Response(result, headers={"Cache-Control": "private, no-store"})
            if row and not scheduling.active_request_administrator(row.requested_by_id, connection.company_id):
                scheduling.finish_request(row, "FAILED", now=now, failure="request_administrator_inactive")
                diagnostic.update(request_state="BLOCKED", blocked_reason="request_administrator_inactive",
                                  action="Ask a current StockFlow administrator to submit a new request.")
                return Response(result, headers={"Cache-Control": "private, no-store"})
            if (row is None and request.query_params.get("supports_master_schedule") == "true"
                    and diagnostic["next_due_at"] is not None and diagnostic["next_due_at"] <= now):
                row = rows.create(company_id=connection.company_id, connection=connection,
                                  workspace_revision=context.provenance, scheduling={"origin": "scheduled",
                                  "retry_count": diagnostic["retry_count"] + int(diagnostic["retry_delay_seconds"] is not None)})
            if row:
                token = secrets.token_urlsafe(32)
                row.scheduling = {"origin": "manual", **row.scheduling, "scope": scope,
                                  "lease_digest": scheduling.lease_digest(token)}
                if self.fleet_state:
                    row.scheduling["fleet_owner"] = self.fleet_owner
                row.status = "CLAIMED"
                row.claimed_at = now
                row.claim_expires_at = now + timedelta(minutes=15)
                row.claimed_by = _claimant(request.auth)
                row.save(update_fields=["status", "claimed_at", "claim_expires_at", "claimed_by", "scheduling"])
                result["request"] = TallySyncRequestSerializer(row).data
                result["request"]["lease"] = token
                diagnostic.update(request_state="RUNNING", last_attempt=now)
            return Response(result, headers={"Cache-Control": "private, no-store"})
        with transaction.atomic(), defer_publication_changes(connection.company_id):
            # Expired request IDs are terminal. A fresh admin request gets a
            # different ID, so results from the expired claim cannot match it.
            expired = accounting(TallySyncRequest.objects.all(), connection.company).filter(
                connection=connection, company_id=connection.company_id,
                status="CLAIMED", claim_expires_at__lte=now,
            ).update(status="FAILED", completed_at=now, error_message="Connector claim expired.")
            if expired:
                record_change(connection.company_id, "tally_status", connection.pk, "updated", "administrators",
                              dataset_id=connection.dataset_id)
            request_row = (
                accounting(TallySyncRequest.objects.all(), connection.company).select_for_update(of=("self",))
                .filter(connection=connection, company_id=connection.company_id, status="QUEUED")
                .order_by("requested_at")
                .first()
            )
            if request_row is None:
                return Response({"request": None})
            request_row.status = "CLAIMED"
            request_row.claimed_at = now
            request_row.claim_expires_at = now + timedelta(minutes=15)
            request_row.claimed_by = _claimant(request.auth)
            request_row.save(update_fields=[
                "status", "claimed_at", "claim_expires_at", "claimed_by"
            ])
        return Response({"request": TallySyncRequestSerializer(request_row).data})


class ConnectorSyncRequestReportView(AccountingConnectorWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    @transaction.atomic
    def post(self, request, pk):
        connection = _connector_connection(request.auth, request.data.get("tally_company_identifier"))
        qs = accounting(TallySyncRequest.objects.all(), connection.company).select_for_update(of=("self",)).filter(pk=pk)
        qs = qs.filter(connection=connection, company_id=connection.company_id)
        row = qs.first()
        if row is None:
            return Response({"error": "Sync request not found."}, status=status.HTTP_404_NOT_FOUND)
        new_status = request.data.get("status")
        if new_status not in ("COMPLETED", "FAILED"):
            raise ValidationError({"status": "Status must be COMPLETED or FAILED."})
        if row.claimed_by != _claimant(request.auth):
            raise PermissionDenied("Only the connector holding this claim may report it.")
        fleet.require_owner(self.fleet_state, self.fleet_owner, row.scheduling.get("fleet_owner"))
        if operating_context(connection.company_id).managed:
            scheduling.require_claim(row, connection, request.auth, request.headers.get("X-Tally-Work-Lease"), active=False)
            if row.status in ("COMPLETED", "FAILED") and row.status == new_status:
                reported_run = request.data.get("sync_run")
                if reported_run is not None and (not row.sync_run_id or str(row.sync_run.sync_id) != str(reported_run)):
                    raise ValidationError("This result belongs to a different import run.")
                return Response(TallySyncRequestSerializer(row).data)
            if row.status != "CLAIMED" or new_status != "FAILED":
                raise ValidationError("Only publication can complete a managed refresh request.")
            failure = request.data.get("failure")
            if (not isinstance(failure, str) or failure not in scheduling.READ_FAILURES
                    or request.data.get("provider_finished") is not True
                    or (row.sync_run_id and row.sync_run.status == "RUNNING")):
                raise scheduling.WorkBlocked("A terminal provider result is required to release this request.")
            scheduling.finish_request(row, "FAILED", failure=failure)
            return Response(TallySyncRequestSerializer(row).data)
        if row.status in ("COMPLETED", "FAILED"):
            if row.status != new_status:
                raise ValidationError("The sync request is already closed.")
            return Response(TallySyncRequestSerializer(row).data)
        if row.status != "CLAIMED" or not row.claim_expires_at or row.claim_expires_at <= timezone.now():
            raise ValidationError("Sync request claim is not active.")
        if new_status == "COMPLETED":
            run = accounting(TallySyncRun.objects.all(), connection.company).filter(
                pk=row.sync_run_id, connection=row.connection, company_id=row.company_id, status="COMPLETED",
            ).first()
            if run is None:
                raise ValidationError("No completed import run exists for this request.")
            reported_run = request.data.get("sync_run")
            if reported_run is not None and str(reported_run) != str(run.sync_id):
                raise ValidationError("This result belongs to a different import run.")
        row.status = new_status
        row.completed_at = timezone.now()
        row.error_message = _connector_failure(new_status)
        row.save(update_fields=["status", "completed_at", "error_message", "sync_run"])
        return Response(TallySyncRequestSerializer(row).data)


class ConnectorInvoiceJobView(AccountingConnectorWriteMixin, APIView):
    fleet_admission = True
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    def get(self, request):
        require_feature(request.auth.company.pk, "tally")
        connection = _connector_connection(
            request.auth, request.query_params.get("tally_company_identifier")
        )
        now = timezone.now()
        TallyCompanyConnection.objects.filter(pk=connection.pk).update(connector_last_seen_at=now)
        if operating_context(connection.company_id).managed and scheduling.claimed_work(connection):
            return Response({"job": None, "blocked_reason": "master_provider_work"})
        with transaction.atomic(), defer_publication_changes(connection.company_id):
            # Serialize claims across jobs for the same company, not just the same job row.
            TallyCompanyConnection.objects.select_for_update().get(pk=connection.pk)
            expired = accounting(TallyInvoiceSyncJob.objects.all(), connection.company).filter(
                connection=connection, company_id=connection.company_id,
                status__in=("CLAIMED", "PROCESSING"), claim_expires_at__lt=now,
            ).update(status="NEEDS_REVIEW", error_code="OUTCOME_UNKNOWN",
                     error_message="Connector lease expired. Read back the voucher before retrying.")
            if expired:
                record_change(connection.company_id, "invoice", connection.pk, "updated", "administrators",
                              dataset_id=connection.dataset_id)
            competing_jobs = TallyInvoiceSyncJob.objects.filter(
                connection=connection, invoice_id=OuterRef("invoice_id"),
                status__in=("CLAIMED", "PROCESSING", "NEEDS_REVIEW", "SYNCED", "OPTIONAL_PENDING"),
            ).exclude(pk=OuterRef("pk"))
            job_id = (
                accounting(TallyInvoiceSyncJob.objects.all(), connection.company)
                .filter(connection=connection, company_id=connection.company_id,
                        reconciliation_only=True, invoice_snapshot__connection_id=connection.pk,
                        customer__in=_company_customers(connection.company))
                .exclude(reconciliation_details__has_key="synthetic_claim")
                .filter(Q(invoice_snapshot__operation__isnull=True) | ~Q(invoice_snapshot__operation="OPTIONAL_SALES"))
                .filter(Q(ledger__isnull=True) | Q(ledger__connection=connection, ledger__company=connection.company))
                .filter(Q(invoice__isnull=True) | Q(invoice__customer_id=F("customer_id")))
                .filter(Q(invoice_snapshot__tally_company_identifier=connection.external_id)
                        | Q(invoice_snapshot__tally_company_identifier__isnull=True))
                .filter(Q(invoice_id__isnull=True) | ~Exists(competing_jobs))
                .filter(reconciliation_only=request.query_params.get("supports_invoice_reconciliation") == "true")
                .filter(
                    Q(status="QUEUED")
                )
                .filter(Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now))
                .order_by("created_at")
                .values_list("pk", flat=True).first()
            )
            if job_id is None:
                return Response({"job": None})
            job = accounting(TallyInvoiceSyncJob.objects.all(), connection.company).select_for_update(of=("self",)).get(pk=job_id)
            job.status = "CLAIMED"
            job.claimed_by = _claimant(request.auth)
            job.claim_expires_at = now + timedelta(minutes=15)
            job.attempt_count += 1
            job.last_attempt_at = now
            if self.fleet_state:
                job.reconciliation_details = {**job.reconciliation_details, "fleet_owner": self.fleet_owner}
            job.save(update_fields=[
                "status", "claimed_by", "claim_expires_at", "attempt_count",
                "last_attempt_at", "updated_at", "reconciliation_details",
            ])
        return Response({"job": TallyInvoiceSyncJobSerializer(
            job, context={"request": request}
        ).data})


class ConnectorInvoiceJobReportView(AccountingConnectorWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    @transaction.atomic
    def post(self, request, pk):
        connection = _connector_connection(
            request.auth, request.data.get("tally_company_identifier")
        )
        job = accounting(TallyInvoiceSyncJob.objects.all(), connection.company).select_for_update(of=("self",)).filter(
            pk=pk, connection=connection, company_id=connection.company_id,
            customer__in=_company_customers(connection.company),
            invoice_snapshot__connection_id=connection.pk,
        ).filter(
            Q(invoice__isnull=True) | Q(invoice__customer_id=F("customer_id")),
            Q(invoice_snapshot__tally_company_identifier=connection.external_id)
            | Q(invoice_snapshot__tally_company_identifier__isnull=True),
        ).first()
        if job is None:
            return Response({"error": "Invoice job not found or not claimed."}, status=status.HTTP_404_NOT_FOUND)
        if managed_invoice_intent(job):
            raise PermissionDenied("A managed Optional Sales intent cannot report through the legacy connector route.")
        reporter = _claimant(request.auth)
        if job.claimed_by != reporter:
            raise PermissionDenied("Only the connector holding this invoice claim may report it.")
        fleet.require_owner(self.fleet_state, self.fleet_owner, job.reconciliation_details.get("fleet_owner"))
        _check_claim_attempt(request, job)
        new_status = request.data.get("status")
        if job.status != "CLAIMED":
            reported_identifier = str(request.data.get("tally_voucher_identifier") or "")
            reported_number = str(request.data.get("tally_voucher_number") or "").strip()
            if (job.status == new_status
                and reported_identifier in ("", job.tally_voucher_identifier)
                and reported_number in ("", job.tally_voucher_number)):
                return Response(TallyInvoiceSyncJobSerializer(job).data)
            raise ValidationError("This invoice claim is no longer active.")
        if not job.claim_expires_at or job.claim_expires_at <= timezone.now():
            raise ValidationError("Invoice claim expired. Reconcile before reporting or retrying.")
        if new_status not in ("SYNCED", "OPTIONAL_PENDING", "FAILED", "NEEDS_REVIEW", "VALIDATION_ONLY"):
            raise ValidationError({"status": "Invalid invoice job status."})
        if new_status in {"SYNCED", "OPTIONAL_PENDING"} and not job.reconciliation_only:
            raise ValidationError({"detail": "Sales writes are held during Phase 0."})
        if new_status == "OPTIONAL_PENDING":
            if (job.job_type != "TEST_IMPORT" or job.sync_intent != "OPTIONAL"
                    or not settings.TALLY_OPTIONAL_VOUCHER_ENABLED
                    or not test_connection_authorized(job.connection, reporter)):
                raise ValidationError({"detail": "Optional pending is allowed only for an authorized optional test-company job."})
            if request.data.get("is_optional") is not True or request.data.get("voucher_state") != "OPTIONAL_PENDING":
                raise ValidationError({"detail": "Tally read-back must explicitly confirm Optional status."})
            if not str(request.data.get("tally_voucher_identifier") or "").strip():
                raise ValidationError({"detail": "A stable Tally voucher identity is required."})
        if new_status == "SYNCED" and (
            request.data.get("voucher_state") != "REGULAR_VERIFIED"
            or request.data.get("is_optional") is not False
            or not request.data.get("tally_voucher_identifier")
            or not str(request.data.get("tally_voucher_number") or "").strip()
        ):
            raise ValidationError(
                "A verified regular voucher read-back with a Tally-assigned invoice "
                "number is required before Synced."
            )
        if new_status == "SYNCED" and job.sync_intent == "OPTIONAL" and (
            not job.reconciliation_only or job.voucher_state != "OPTIONAL_PENDING"
        ):
            raise ValidationError({"detail": "Optional vouchers can become regular only after a read-back reconciliation request."})
        new_identifier = str(request.data.get("tally_voucher_identifier") or "")
        voucher_number = str(request.data.get("tally_voucher_number") or "").strip()
        voucher_date = request.data.get("tally_voucher_date")
        if len(new_identifier) > 255 or len(voucher_number) > 255:
            raise ValidationError({"detail": "Invalid Tally voucher identity."})
        try:
            parsed_voucher_date = parse_date(str(voucher_date)) if voucher_date else None
        except ValueError:
            parsed_voucher_date = None
        if voucher_date and parsed_voucher_date is None:
            raise ValidationError({"detail": "Invalid Tally voucher date."})
        if job.voucher_state == "OPTIONAL_PENDING" and job.tally_voucher_identifier and new_identifier:
            if job.tally_voucher_identifier != new_identifier:
                raise ValidationError({"detail": "Tally voucher identity changed during reconciliation."})
        job.reconciliation_status = "VERIFIED" if new_status == "SYNCED" else (
            "OPTIONAL_PENDING" if new_status == "OPTIONAL_PENDING" else "REQUIRED" if new_status == "NEEDS_REVIEW" else "")
        previous = job.status
        job.status = new_status
        job.tally_voucher_identifier = new_identifier or job.tally_voucher_identifier
        job.tally_voucher_number = voucher_number or job.tally_voucher_number
        job.tally_voucher_date = parsed_voucher_date or job.tally_voucher_date
        job.reconciliation_details = {
            **({"fleet_owner": self.fleet_owner} if self.fleet_state else {}),
            "readback_only": job.reconciliation_only,
            "optional": request.data.get("is_optional") is True,
        }
        job.verified_at = timezone.now() if new_status == "SYNCED" else None
        if new_status == "OPTIONAL_PENDING":
            job.voucher_state = "OPTIONAL_PENDING"
        elif new_status == "SYNCED":
            job.voucher_state = "REGULAR_VERIFIED"
            job.reconciliation_only = False
        elif new_status == "NEEDS_REVIEW" and request.data.get("is_optional") is True:
            job.voucher_state = "OPTIONAL_PENDING"
        job.tally_response_status = new_status
        job.error_code = "OUTCOME_UNKNOWN" if new_status == "NEEDS_REVIEW" else ""
        job.error_message = _connector_failure(new_status)
        job.claim_expires_at = None
        job.save(update_fields=[
            "status", "tally_voucher_identifier", "tally_voucher_number",
            "tally_voucher_date", "reconciliation_details", "verified_at",
            "tally_response_status", "error_code", "error_message",
            "claim_expires_at", "updated_at", "reconciliation_status", "voucher_state",
            "reconciliation_only",
        ])
        TallyInvoiceSyncAction.objects.create(
            job=job, company=connection.company, connection=connection,
            action="CONNECTOR_RESULT", previous_status=previous,
            new_status=new_status, details={"voucher": job.tally_voucher_identifier,
                "is_optional": request.data.get("is_optional"), "voucher_state": job.voucher_state},
        )
        return Response(TallyInvoiceSyncJobSerializer(job).data)


class ConnectorLedgerJobView(AccountingConnectorWriteMixin, APIView):
    fleet_admission = True
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    def get(self, request):
        require_feature(request.auth.company.pk, "tally")
        connection = _connector_connection(
            request.auth, request.query_params.get("tally_company_identifier")
        )
        now = timezone.now()
        TallyCompanyConnection.objects.filter(pk=connection.pk).update(connector_last_seen_at=now)
        if operating_context(connection.company_id).managed and scheduling.claimed_work(connection):
            return Response({"job": None, "blocked_reason": "master_provider_work"})
        with transaction.atomic():
            accounting(TallyLedgerSyncJob.objects.all(), connection.company).filter(connection=connection, company_id=connection.company_id, status__in=["CLAIMED", "PROCESSING"],
                claim_expires_at__lt=now).update(status="UNKNOWN_OUTCOME", error_code="OUTCOME_UNKNOWN",
                    error_message="Connector lease expired. Read back the ledger before retrying.")
            jobs = (
                accounting(TallyLedgerSyncJob.objects.all(), connection.company).select_for_update(of=("self",))
                .filter(connection=connection, company_id=connection.company_id, status="QUEUED",
                        job_type="STANDARD", operation="CREATE", approved_at__isnull=False, approved_by__isnull=False,
                        customer__in=_company_customers(connection.company))
                .filter(Q(next_retry_at__isnull=True) | Q(next_retry_at__lte=now))
                .order_by("created_at", "pk")
            )
            for job in jobs.iterator():
                findings = ledger_create_job_findings(job)
                if not findings:
                    break
                job.status = "VALIDATION_REQUIRED"
                job.error_code = "STALE_SNAPSHOT"
                job.error_message = ", ".join(findings)
                job.save(update_fields=["status", "error_code", "error_message", "updated_at"])
                TallyLedgerSyncAction.objects.create(job=job, company=connection.company, connection=connection,
                    action="SNAPSHOT_REVALIDATION", previous_status="QUEUED", new_status=job.status)
            else:
                return Response({"job": None})
            job.status = "CLAIMED"
            job.claimed_by = _claimant(request.auth)
            job.claim_expires_at = now + timedelta(minutes=15)
            job.attempt_count += 1
            job.last_attempt_at = now
            if self.fleet_state:
                job.reconciliation_details = {**job.reconciliation_details, "fleet_owner": self.fleet_owner}
            job.save(update_fields=[
                "status", "claimed_by", "claim_expires_at", "attempt_count",
                "last_attempt_at", "updated_at", "reconciliation_details",
            ])
        return Response({"job": TallyLedgerSyncJobSerializer(
            job, context={"request": request}
        ).data})


class ConnectorLedgerJobReportView(AccountingConnectorWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    @transaction.atomic
    def post(self, request, pk):
        connection = _connector_connection(
            request.auth, request.data.get("tally_company_identifier")
        )
        job = accounting(TallyLedgerSyncJob.objects.all(), connection.company).select_for_update(of=("self",)).filter(
            pk=pk, connection=connection, company_id=connection.company_id, operation="CREATE", job_type="STANDARD",
            customer__in=_company_customers(connection.company)
        ).first()
        if job is None:
            return Response({"error": "Ledger job not found or not claimed."}, status=status.HTTP_404_NOT_FOUND)
        new_status = request.data.get("status")
        if new_status not in ("SYNCED", "FAILED", "NEEDS_REVIEW", "VALIDATION_ONLY"):
            raise ValidationError({"status": "Invalid ledger job status."})
        if request.data.get("operation", "CREATE") != "CREATE":
            raise ValidationError("Only ledger CREATE validation reports are accepted.")
        if job.claimed_by != _claimant(request.auth):
            raise PermissionDenied("Only the connector holding this claim may report it.")
        fleet.require_owner(self.fleet_state, self.fleet_owner, job.reconciliation_details.get("fleet_owner"))
        _check_claim_attempt(request, job)
        if new_status == "SYNCED":
            raise ValidationError({"detail": "Connector ledger writes are held during Phase 0."})
        digest = request.data.get("snapshot_sha256")
        if digest is not None and digest != ledger_snapshot_digest(job.ledger_snapshot):
            raise ValidationError("The report does not match the approved ledger snapshot.")
        if request.data.get("tally_ledger_identifier"):
            raise ValidationError("Ledger validation reports cannot contain a verified ledger identity.")
        if new_status == job.status == job.tally_response_status:
            return Response(TallyLedgerSyncJobSerializer(job).data)
        if job.status != "CLAIMED" or not job.claim_expires_at or job.claim_expires_at <= timezone.now():
            raise ValidationError("Ledger claim is no longer active.")
        previous = job.status
        job.tally_response_status = new_status
        job.error_code = "OUTCOME_UNKNOWN" if new_status == "NEEDS_REVIEW" else ""
        job.error_message = _connector_failure(new_status)
        job.claim_expires_at = None
        job.status = new_status
        job.save(update_fields=[
            "status", "ledger", "tally_ledger_identifier", "tally_response_status",
            "reconciliation_details", "verified_at", "error_code", "error_message",
            "claim_expires_at", "updated_at",
        ])
        TallyLedgerSyncAction.objects.create(
            job=job, company=connection.company, connection=connection,
            action="CONNECTOR_RESULT", previous_status=previous,
            new_status=job.status, details={"ledger": job.tally_ledger_identifier},
        )
        return Response(TallyLedgerSyncJobSerializer(job).data)


class AdminOverviewView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        from .prepared_sync import prepared_scope
        from .workspace_switch import workspace_switch_enabled

        company = admin_company(request)
        connections = accounting(TallyCompanyConnection.objects.all(), company).filter(company=company).select_related(
            "agent"
        )
        prepared_connections = TallyCompanyConnection.objects.filter(
            company=company, is_enabled=True, retired_at__isnull=True, status="PENDING",
            dataset__brand=company, dataset__status="PREPARING", dataset__mode="TALLY",
            dataset_observed_guid=F("dataset__verified_tally_company_guid"),
            dataset_verified_at__isnull=False, dataset_verification_source="CONNECTOR_XML",
            dataset_verification_connector=F("agent__identifier"),
            agent__is_preparation_only=True, agent__is_active=True, agent__revoked_at__isnull=True,
        ).exclude(agent__token_hash="").values("id", "name")
        lines = current_outstanding(company)
        last_success = (
            connections.order_by("-last_successful_sync_at")
            .values_list("last_successful_sync_at", flat=True)
            .first()
        )
        is_stale = last_success is None or last_success < timezone.now() - stale_after()
        latest_runs = []
        for connection in connections:
            run = (
                accounting(TallySyncRun.objects.all(), company).filter(connection=connection)
                .select_related("snapshot")
                .order_by("-started_at")
                .first()
            )
            if run:
                latest_runs.append(TallySyncRunSerializer(run).data)
        stock_rows = accounting(TallyStockMaster.objects.all(), company).filter(company=company, connection__company=company)
        stock_count = stock_rows.count()
        unit_count = stock_rows.exclude(unit="").values("unit").distinct().count()
        context = operating_context(company.pk)
        active = operational_connections(company.pk, context=context).first()
        if active:
            if not stock_count and (checkpoint := _catalog_checkpoint(company, str(active.pk), "stock_masters", context=context)):
                stock_count = len(checkpoint.evidence["usable"])
            if not unit_count and (checkpoint := _catalog_checkpoint(company, str(active.pk), "units", context=context)):
                unit_count = len(checkpoint.evidence["usable"])
        return Response(
            {
                "company": {"id": company.id, "name": company.name},
                "workspace_switch_enabled": workspace_switch_enabled(company.pk),
                "company_workspaces_available": company.commercial_datasets.exists(),
                "prepared_connections": [
                    {**entry, **({"ledger_sync_enabled": True,
                                 "ledger_count": TallyLedger.objects.filter(connection_id=entry["id"], company=company).count()}
                                if prepared_scope(company.pk, entry["id"]) else {})}
                    for entry in prepared_connections
                ],
                "connections": [
                    {
                        "id": connection.id,
                        "name": connection.name or connection.external_id,
                        "external_id": connection.external_id,
                        "status": connection.status,
                        "is_enabled": connection.is_enabled,
                        "dataset_id": connection.dataset_id,
                        "auto_invoice_sync_enabled": connection.auto_invoice_sync_enabled,
                        "accounting_config": connection.accounting_config or {},
                        "accounting_config_state": connection.accounting_config_state,
                        "gst_registrations": _gst_registrations_payload(connection),
                        **_accounting_config_status(connection, connection.accounting_config),
                        "is_test_company": connection.is_test_company,
                        "verified_company_identifier": connection.verified_company_identifier,
                        "last_sync_at": connection.last_sync_at,
                        "last_successful_sync_at": connection.last_successful_sync_at,
                        "last_error": connection.last_error,
                        "agent": {
                            "name": connection.agent.name if hasattr(connection, "agent") else "",
                            "last_seen_at": (
                                connection.agent.last_seen_at
                                if hasattr(connection, "agent")
                                else None
                            ),
                        },
                    }
                    for connection in connections
                ],
                "latest_runs": latest_runs,
                "is_stale": is_stale,
                "stale_after_hours": stale_after().total_seconds() / 3600,
                **_outstanding_totals(lines),
                "customer_count": lines.count(),
                "group_count": accounting(TallyLedgerGroup.objects.all(), company).filter(company=company, connection__company=company).count(),
                "ledger_count": accounting(TallyLedger.objects.all(), company).filter(company=company, connection__company=company).count(),
                "linked_customer_count": accounting(TallyLedger.objects.all(), company).filter(
                    company=company, customer__isnull=False
                ).values("customer_id").distinct().count(),
                "unmatched_customer_count": accounting(TallyLedger.objects.all(), company).filter(
                    company=company, is_customer=True, customer__isnull=True
                ).count(),
                "voucher_count": _voucher_history(company).count(),
                "imported_customer_count": accounting(TallyLedger.objects.all(), company).filter(
                    company=company, is_customer=True
                ).count(),
                "stock_master_count": stock_count,
                "unit_count": unit_count,
                "outbound_writes_enabled": False,
                "test_import_enabled": bool(settings.TALLY_TEST_IMPORT_ENABLED),
            }
        )


class AdminIndianStatesView(APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        return Response(
            [
                {"code": code, "name": name}
                for code, (_, name) in sorted(gst.INDIAN_STATES.items())
            ]
        )


class AdminGroupListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        qs = accounting(TallyLedgerGroup.objects.all(), company, context=self.read_context(request, company)
            ).filter(company=company, connection__company=company).select_related("connection")
        query = request.query_params.get("search") or request.query_params.get("q")
        if query:
            qs = qs.filter(path__icontains=query)
        connection_id = request.query_params.get("connection")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        return _paginated_list_response(
            qs.order_by("path"), request, self, TallyGroupSerializer
        )


class GroupDetailView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, pk):
        company = admin_company(request)
        group = get_object_or_404(
            accounting(TallyLedgerGroup.objects.all(), company).select_related("connection"),
            pk=pk,
            company=company, connection__company=company,
        )
        assignments = _assignment_rows(company).filter(group=group)
        data = TallyGroupSerializer(group).data
        data["assignments"] = TallyGroupAssignmentSerializer(
            assignments, many=True
        ).data
        ledgers = accounting(group.ledgers.all(), company)
        data["ledger_count"] = ledgers.count()
        data["linked_customer_count"] = ledgers.filter(
            customer__isnull=False
        ).values("customer_id").distinct().count()
        return Response(data)


class AdminLedgerListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        qs = accounting(TallyLedger.objects.all(), company, context=self.read_context(request, company)
            ).filter(company=company, connection__company=company).select_related("customer", "parent_group")
        if request.query_params.get("prepared") == "true":
            from .prepared_sync import prepared_scope

            prepared = prepared_scope(company.pk, request.query_params.get("connection"))
            qs = (TallyLedger.objects.filter(company=company, connection=prepared[0], customer__isnull=True)
                  .select_related("customer", "parent_group") if prepared else qs.none())
        query = request.query_params.get("search") or request.query_params.get("q")
        if query:
            qs = qs.filter(name__icontains=query)
        if request.query_params.get("customers") == "true":
            qs = qs.filter(is_customer=True)
        purpose = request.query_params.get("purpose")
        if purpose in ("invoice_setup", "sales_rule", "tax_rule"):
            groups = Q()
            sales_terms = ("sales", "income")
            tax_terms = ("duties & taxes", "duties and taxes")
            terms = sales_terms if purpose == "sales_rule" else tax_terms if purpose == "tax_rule" else sales_terms + tax_terms
            for term in terms:
                groups |= Q(group_path__icontains=term) | Q(parent_group__name__icontains=term)
            qs = qs.filter(groups, is_customer=False, customer_id__isnull=True).exclude(
                Q(party_type="CUSTOMER") | Q(group_path__icontains="sundry debtors")
                | Q(parent_group__name__icontains="sundry debtors")
            )
        mapped = request.query_params.get("mapped")
        if mapped == "true":
            qs = qs.filter(customer__isnull=False)
        elif mapped == "false":
            qs = qs.filter(customer__isnull=True)
        group_id = request.query_params.get("group")
        if group_id:
            qs = qs.filter(parent_group_id=group_id)
        agent_id = request.query_params.get("agent")
        if agent_id:
            qs = qs.filter(
                parent_group__agent_assignments__agent_id=agent_id
            )
        connection_id = request.query_params.get("connection")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        return _paginated_list_response(
            qs.order_by("name", "pk"), request, self, TallyLedgerSerializer
        )


class AdminLedgerDetailView(FinancialReports, AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, pk):
        company = admin_company(request)
        if request.query_params.get("part") == "vouchers":
            return ledger_posted_vouchers(request, company, pk)
        ledger = get_object_or_404(
            accounting(TallyLedger.objects.all(), company).select_related("customer", "parent_group"),
            pk=pk,
            company=company, connection__company=company,
        )
        balances = financial_snapshots(company, "LEDGER_BALANCE").filter(reconciliation__verified=True)
        balance = financial_lines(company, balances.filter(status="COMPLETE", sync_run__status="COMPLETED")
                                  ).filter(ledger=ledger).first()
        opening = None
        if balance:
            opening = financial_lines(company, balances.filter(status__in=("COMPLETE", "SUPERSEDED"),
                snapshot_at__lte=balance.snapshot.snapshot_at)).filter(
                ledger=ledger, currency=balance.currency, source_evidence__opening_balance__isnull=False,
            ).order_by("-snapshot__snapshot_at", "-pk").first()
        hosted_review = getattr(request, "tally_hosted_review", False)
        serializer = TallyLedgerSerializer if hosted_review else TallyLedgerDetailSerializer
        data = serializer(ledger, context={"ledger_balance": balance, "opening_balance": opening}).data
        data["ledger_balance"] = None if balance is None else {
            **balance.source_evidence, "as_of": balance.snapshot.snapshot_at,
            "opening_as_of": opening.snapshot.snapshot_at if opening else None,
        }
        line = current_outstanding(company).filter(ledger=ledger).first()
        data["outstanding"] = TallyOutstandingLineSerializer(line).data if line else None
        bills = bill_history(company, ledger)
        data["bills"] = bills or None
        data["billwise_status"] = "VERIFIED" if bills else "UNAVAILABLE"
        data["latest_voucher_capture"] = _voucher_attempt(company, ledger.connection_id)
        return Response(data)


def _voucher_history(company):
    from .ledger_voucher_sync import BROWSING_SOURCE

    versions = voucher_versions(company).order_by().values("voucher_id")
    movements = published_movement_versions(company).order_by().values("voucher_id")
    return accounting(TallyVoucher.objects.exclude(source_transport=BROWSING_SOURCE), company).filter(company=company, connection__company=company).filter(
        Q(source_transport="SYNTHETIC") | Q(sync_run__isnull=True) |
        Q(sync_run__status__in=("COMPLETED", "SUPERSEDED"),
          sync_run__workspace_revision=operating_context(company.pk).provenance),
    ).filter(
        ~Q(source_transport=VERIFIED_SOURCE) | Q(pk__in=versions) | Q(pk__in=movements),
    )


def _movement_voucher_fields(row):
    evidence = row.evidence
    return {
        **{key: evidence[key] for key in ("alter_id", "voucher_date", "voucher_number", "voucher_type", "reference_number")},
        "is_cancelled": evidence["state"] == "CANCELLED", "is_optional": evidence["state"] == "OPTIONAL",
        "financial_verification": "VERIFIED_FINANCIAL", "financial_as_of": row.run.source_snapshot_at,
    }


def _voucher_attempt(company, connection_id=None):
    captures = financial_snapshots(company, HISTORY).select_related("sync_run").order_by("-sync_run__started_at", "-pk")
    if connection_id is not None:
        captures = captures.filter(connection_id=connection_id)
    return _financial_attempt(captures.first())


class AdminVoucherListView(FinancialReports, AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        qs = _voucher_history(company).select_related("connection")
        connection_id = request.query_params.get("connection")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        query = request.query_params.get("search") or request.query_params.get("q")
        if query:
            qs = qs.filter(
                Q(voucher_number__icontains=query)
                | Q(party_ledger_name__icontains=query)
                | Q(narration__icontains=query)
                | Q(reference_number__icontains=query)
            )
        ledger_id = request.query_params.get("ledger")
        if ledger_id:
            ledgers = accounting(TallyLedger.objects.all(), company).filter(pk=ledger_id)
            ledger = ledgers.first()
            matches = Q(entries__ledger_id__in=ledgers.filter(connection_id=OuterRef("connection_id"))) | Q(
                pk__in=voucher_versions(company).filter(party_ledger_id=ledger_id).order_by().values("voucher_id"))
            if ledger:
                movements = published_movement_versions(company).filter(
                    run__connection_id=ledger.connection_id, evidence__postings__contains=[{"ledger_guid": ledger.external_id.lower()}])
                matches |= Q(pk__in=movements.order_by().values("voucher_id"))
            qs = qs.filter(matches).distinct()
        voucher_type = request.query_params.get("type")
        if voucher_type:
            qs = qs.filter(voucher_type=voucher_type)
        response = _paginated_list_response(
            qs.order_by("-voucher_date", "voucher_number"),
            request,
            self,
            TallyVoucherSerializer,
        )
        rows = {row["id"]: row for row in response.data["results"]}
        for voucher_id, observed_at in voucher_versions(company).filter(voucher_id__in=rows).order_by(
            "voucher_id", "-run__source_snapshot_at", "-pk",
        ).distinct("voucher_id").values_list("voucher_id", "run__source_snapshot_at"):
            rows[voucher_id]["financial_as_of"] = observed_at
        for movement in published_movement_versions(company).filter(voucher_id__in=rows).select_related("run"):
            rows[movement.voucher_id].update(_movement_voucher_fields(movement))
        response.data["latest_voucher_capture"] = _voucher_attempt(company, connection_id or None)
        return response


class AdminVoucherDetailView(FinancialReports, AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, pk):
        company = admin_company(request)
        if request.query_params.get("part") == "postings":
            return posted_voucher_detail(request, company, pk)
        entries = TallyVoucherEntry.objects.filter(
            Q(ledger__isnull=True) | Q(ledger__company=company, ledger__connection_id=F("voucher__connection_id")),
        ).prefetch_related("bill_allocations")
        voucher = get_object_or_404(
            _voucher_history(company)
            .select_related("connection")
            .prefetch_related(Prefetch("entries", queryset=entries)),
            pk=pk,
        )
        versions = voucher_versions(company, retained=True).filter(voucher=voucher)
        legacy = voucher.versions.filter(disposition="LEGACY").filter(Q(run__isnull=True) |
            Q(run__connection_id=voucher.connection_id, run__company=company,
              run__workspace_revision=operating_context(company.pk).provenance, run__status__in=("COMPLETED", "SUPERSEDED")))
        selected = request.query_params.get("version")
        if selected is not None and (not selected.isascii() or not selected.isdigit() or len(selected) > 18):
            raise ValidationError({"version": "Choose an exact retained version."})
        version = voucher_versions(company).filter(voucher=voucher).first() if selected is None else versions.filter(pk=selected).first()
        if version and voucher.source_transport == "SYNTHETIC" and selected is None and TallyInvoiceSyncJob.objects.filter(
            company=company, connection_id=voucher.connection_id, reconciliation_details__voucher_id=voucher.pk,
        ).exclude(status__in=("SYNCED", "OPTIONAL_PENDING")).exists():
            version = None
        data = TallyVoucherDetailSerializer(voucher).data
        data["latest_voucher_capture"] = _voucher_attempt(company, voucher.connection_id)
        data["versions"] = [{"id": row.pk, "as_of": row.run.source_snapshot_at, "state": row.evidence["state"]}
                            for row in versions.select_related("run")[:100]]
        data["legacy_version_ids"] = list(legacy.order_by("-pk").values_list("pk", flat=True)[:100])
        if version:
            data.update(financial_verification="VERIFIED_FINANCIAL", financial_evidence=version.evidence,
                        financial_as_of=version.run.source_snapshot_at, entries=[], raw_xml="")
        elif selected is not None:
            old = get_object_or_404(legacy, pk=selected)
            data.update(financial_verification="UNVERIFIED_GENERIC", retained_legacy_version={
                key: value for key, value in old.evidence.items() if key != "raw_xml"
            }, raw_xml="")
        else:
            movement = published_movement_versions(company).filter(voucher=voucher).select_related("run__snapshot", "run__connection").first()
            if movement:
                data.update(_movement_voucher_fields(movement), **movement_voucher_payload(company, movement), entries=[], raw_xml="")
            elif voucher.source_transport == "SYNTHETIC":
                data.update(financial_verification="INVOICE_ASSOCIATION_ONLY", financial_as_of=None)
        if getattr(request, "tally_hosted_review", False):
            data.pop("raw_xml", None)
        return Response(data)


class AdminSyncHistoryView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        qs = accounting(TallySyncRun.objects.all(), company).filter(company=company, connection__company=company).select_related("connection", "connection__agent", "snapshot")
        connection_id = request.query_params.get("connection")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        status_filter = request.query_params.get("status")
        if status_filter:
            qs = qs.filter(status=status_filter)
        return _paginated_list_response(
            qs.order_by("-started_at"), request, self, TallySyncRunSerializer
        )


class AdminAgentListView(APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        qs = _company_agents(company).filter(
            is_active=True
        ).select_related("user")
        query = request.query_params.get("search") or request.query_params.get("q")
        if query:
            qs = qs.filter(
                user__username__icontains=query
            ) | qs.filter(user__display_name__icontains=query)
        return Response(
            TallyAgentOptionSerializer(qs.distinct().order_by("user__username"), many=True).data
        )


class TallyRegistrationKeyView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request):
        company = admin_company(request)
        serializer = TallyRegistrationKeyCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        with transaction.atomic():
            connection = pairing_connection(company, data["external_id"])
            if fleet.state_for(connection):
                raise scheduling.WorkBlocked("Use the positively drained fleet credential replacement endpoint.")
            if data.get("tally_company_name"):
                connection.name = data["tally_company_name"]
                connection.save(update_fields=["name", "updated_at"])

            agent, _ = TallyAgent.objects.get_or_create(connection=connection)
            if data.get("agent_name"):
                agent.name = data["agent_name"]
            if not agent.is_active or agent.revoked_at is not None or agent.is_preparation_only:
                raise PermissionDenied("Revoked connector registration requires an approved replacement.")
            raw_key = secrets.token_urlsafe(32)
            agent.set_registration_key(raw_key)
            agent.save()

        return Response(
            {
                "connection_id": connection.id,
                "external_id": connection.external_id,
                "tally_company_name": connection.name or connection.external_id,
                "agent_identifier": str(agent.identifier),
                "agent_name": agent.name,
                "registration_key": raw_key,
            },
            status=status.HTTP_201_CREATED,
        )


class ConnectorContextView(APIView):
    authentication_classes = [TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    def get(self, request):
        company = request.auth.company
        connections = operational_connections(company.pk)
        return Response(
            {
                "business": {"id": company.id, "name": company.name},
                "connections": [
                    {
                        "id": connection.id,
                        "external_id": connection.external_id,
                        "name": connection.name or connection.external_id,
                        "status": connection.status,
                        "is_enabled": connection.is_enabled,
                    }
                    for connection in connections
                ],
            }
        )


class ConnectorMapView(AccountingConnectorWriteMixin, APIView):
    fleet_admission = True
    authentication_classes = [TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    def post(self, request):
        serializer = TallyConnectorMapSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        company = request.auth.company
        if not operating_context(company.pk).legacy:
            raise PermissionDenied("Mapping requires a legacy accounting workspace.")
        with transaction.atomic():
            connection = pairing_connection(company, data["tally_company_identifier"])
            updated_fields = ["status", "updated_at"]
            if data.get("tally_company_name"):
                connection.name = data["tally_company_name"]
                updated_fields.append("name")
            if connection.status == "PENDING":
                connection.status = "CONNECTED"
            connection.save(update_fields=updated_fields)
        return Response(
            {
                "business": {"id": company.id, "name": company.name},
                "connection": {
                    "id": connection.id,
                    "external_id": connection.external_id,
                    "name": connection.name or connection.external_id,
                    "status": connection.status,
                    "is_enabled": connection.is_enabled,
                    "dataset_id": connection.dataset_id,
                },
            }
        )


def _admin_connector_key(request, pk):
    return get_object_or_404(
        TallyConnectorApiKey, pk=pk, company=admin_company(request)
    )


class AdminConnectorKeyView(APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        keys = TallyConnectorApiKey.objects.filter(company=company)
        return Response(TallyConnectorKeySerializer(keys, many=True).data)

    def post(self, request):
        company = admin_company(request)
        serializer = TallyConnectorKeyCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        api_key = TallyConnectorApiKey(
            company=company,
            name=data.get("name") or "",
            created_by=request.user,
        )
        if data.get("expires_in_days"):
            api_key.expires_at = timezone.now() + timedelta(
                days=data["expires_in_days"]
            )
        raw_key = api_key.issue_key()
        api_key.save()
        return Response(
            {**TallyConnectorKeySerializer(api_key).data, "api_key": raw_key},
            status=status.HTTP_201_CREATED,
        )


class AdminConnectorKeyRevokeView(APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request, pk):
        api_key = _admin_connector_key(request, pk)
        if api_key.revoked_at is None:
            api_key.revoked_at = timezone.now()
            api_key.save(update_fields=["revoked_at"])
        return Response(TallyConnectorKeySerializer(api_key).data)


class AdminConnectorKeyRotateView(APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request, pk):
        api_key = _admin_connector_key(request, pk)
        serializer = TallyConnectorKeyCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data

        expires_at = None
        if data.get("expires_in_days"):
            expires_at = timezone.now() + timedelta(days=data["expires_in_days"])
        elif api_key.expires_at:
            expires_at = timezone.now() + (api_key.expires_at - api_key.created_at)

        with transaction.atomic():
            api_key.revoked_at = timezone.now()
            api_key.save(update_fields=["revoked_at"])
            new_key = TallyConnectorApiKey(
                company=api_key.company,
                name=api_key.name,
                created_by=request.user,
                expires_at=expires_at,
            )
            raw_key = new_key.issue_key()
            new_key.save()
        return Response(
            {**TallyConnectorKeySerializer(new_key).data, "api_key": raw_key},
            status=status.HTTP_201_CREATED,
        )


class AdminConnectionListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        from .prepared_sync import active_test_scope

        company = admin_company(request)
        context = self.read_context(request, company)
        connections = context.scope(TallyCompanyConnection.objects.filter(company=company)).select_related("agent")
        from . import company_onboarding

        baseline = master_sync.active_actual_baseline() or active_test_scope(context)
        if company_onboarding.enabled() and (technical := operational_connections(company.pk, context=context).first()):
            baseline = company_onboarding.active_scope(technical) or {}
        return Response(
            [
                {
                    "id": connection.id,
                    "name": connection.name or connection.external_id,
                    "external_id": connection.external_id,
                    "status": connection.status,
                    "is_enabled": connection.is_enabled,
                    "retired_at": connection.retired_at,
                    "master_profile": baseline.get("profile") if (
                        connection.pk == baseline.get("connection") and connection.dataset_id == baseline.get("dataset")
                        and str(connection.dataset_observed_guid) == baseline.get("company_guid")
                    ) else None,
                    "accounting_config": connection.accounting_config or {},
                    "auto_invoice_sync_enabled": connection.auto_invoice_sync_enabled,
                    "gst_registrations": _gst_registrations_payload(connection),
                    **_accounting_config_status(connection, connection.accounting_config),
                    "is_test_company": connection.is_test_company,
                    "verified_company_identifier": connection.verified_company_identifier,
                    "last_sync_at": connection.last_sync_at,
                    "last_successful_sync_at": connection.last_successful_sync_at,
                    "last_error": connection.last_error,
                }
                for connection in connections
            ]
        )


class AdminConnectionDetailView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    @transaction.atomic
    def patch(self, request, pk):
        company = admin_company(request)
        connection = get_object_or_404(
            accounting(TallyCompanyConnection.objects.all(), company).select_for_update(of=("self",)), pk=pk, company=company
        )
        raw = request.data.get("accounting_config", request.data)
        if not isinstance(raw, dict):
            raise ValidationError({"accounting_config": "Expected an object."})
        previous_config = connection.accounting_config or {}
        hosted_draft = getattr(request, "tally_hosted_invoice_draft", False)
        if hosted_draft:
            profile = installed_optional_profile(connection)
            if not profile or profile.get("job_id"):
                raise PermissionDenied("This workspace does not allow invoice setup drafts.")
            allowed = {
                "invoice_representation", "voucher_mode", "voucher_type", "voucher_type_id",
                "sales_ledger", "sales_ledger_id", "unit", "unit_id", "party_ledger_required",
                "invoice_stock_master_id", "invoice_stock_catalog_id", "supplier_state", "supplier_state_code", "supplier_gstin",
                "tax_ledgers", "optional_voucher_enabled", "invoice_tax_mode", "gst_registration_id", "ledger_group_id",
            }
            if installed_optional_runtime(connection) and profile.get("verified_gst_item_profiles"):
                allowed.add("tally_stock_deduction_allowed")
            if raw.keys() - allowed:
                raise PermissionDenied("Hosted invoice setup accepts draft choices only.")
        if "tally_stock_deduction_allowed" in raw and type(raw["tally_stock_deduction_allowed"]) is not bool:
            raise ValidationError({"tally_stock_deduction_allowed": "An explicit JSON Boolean is required."})
        setup_fields = {"invoice_representation", "invoice_stock_master_id", "invoice_stock_catalog_id"}
        if raw.keys() == setup_fields or (hosted_draft and raw.keys() == (setup_fields | {"tally_stock_deduction_allowed"})):
            return self._save_invoice_setup(request, company, connection, raw, hosted_draft)
        auto_import = raw.get("auto_invoice_sync_enabled", connection.auto_invoice_sync_enabled)
        if type(auto_import) is not bool:
            raise ValidationError({"auto_invoice_sync_enabled": "An explicit JSON Boolean is required."})
        invoice_tax_mode = str(raw.get("invoice_tax_mode", previous_config.get("invoice_tax_mode")) or "NORMAL_GST").strip().upper()
        if invoice_tax_mode not in {"NORMAL_GST", "NO_GST_TEST"}:
            invoice_tax_mode = "NORMAL_GST"
        representation = str(
            raw.get("invoice_representation") or raw.get("voucher_mode") or ""
        ).strip().upper()
        if representation and representation not in {"ACCOUNTING", "INVENTORY"}:
            raise ValidationError({"invoice_representation": "Select ACCOUNTING or INVENTORY explicitly."})
        approval_policy = str(
            raw.get("invoice_approval_policy")
            or (connection.accounting_config or {}).get("invoice_approval_policy")
            or "MANUAL"
        ).upper()
        if approval_policy not in {"MANUAL", "AUTO"}:
            raise ValidationError({"invoice_approval_policy": "Select MANUAL or AUTO explicitly."})
        managed = connection.dataset_id is not None
        installed_optional = installed_optional_profile(connection)
        if installed_optional and (auto_import or approval_policy != "MANUAL"):
            raise ValidationError({"invoice_approval_policy": "Installed Optional Sales qualification uses manual approval and preparation."})
        config_sync_intent = str(raw.get("sync_intent") or ("OPTIONAL" if managed else "REGULAR")).upper()
        if config_sync_intent not in {"REGULAR", "OPTIONAL"}:
            raise ValidationError({"sync_intent": "Select REGULAR or OPTIONAL."})
        if managed and config_sync_intent != "OPTIONAL":
            raise ValidationError({"sync_intent": "Only Optional Sales can be prepared."})
        optional_enabled = raw.get("optional_voucher_enabled", previous_config.get("optional_voucher_enabled", False))
        if type(optional_enabled) is not bool:
            raise ValidationError({"optional_voucher_enabled": "An explicit JSON Boolean is required."})
        if (managed and (approval_policy == "AUTO" or auto_import) and not optional_enabled
            or not managed and (raw.get("auto_invoice_sync_enabled") is True or approval_policy == "AUTO")):
            raise ValidationError({"sync_intent": "Optional Sales requires an explicit Optional voucher policy."})
        config = {
            "invoice_representation": representation,
            "voucher_mode": representation,
            "invoice_tax_mode": invoice_tax_mode,
            "invoice_approval_policy": approval_policy,
            "sync_intent": config_sync_intent,
            "voucher_type": "",
            "voucher_type_id": None,
            "sales_ledger": "",
            "sales_ledger_id": None,
            "unit": "",
            "unit_id": None,
            "party_ledger_required": bool(raw.get("party_ledger_required", True)),
            "supplier_state": str(raw.get("supplier_state") or ""),
            "supplier_state_code": str(raw.get("supplier_state_code") or ""),
            "supplier_gstin": str(raw.get("supplier_gstin") or "").strip().upper(),
            "tally_stock_deduction_allowed": raw.get("tally_stock_deduction_allowed") is True,
            "optional_voucher_enabled": optional_enabled,
            "optional_voucher_type_id": None,
            "optional_voucher_name": "",
            "tax_ledgers": [],
        }
        for key in ("ledger_group", "ledger_group_id", "gst_registration_id"):
            if key in previous_config:
                config[key] = previous_config[key]
        if "gst_registration_id" not in raw and config["supplier_gstin"] != previous_config.get("supplier_gstin", ""):
            config.pop("gst_registration_id", None)
        if "ledger_group_id" in raw:
            selected = raw["ledger_group_id"]
            if selected is None:
                config.pop("ledger_group", None)
                config.pop("ledger_group_id", None)
            else:
                from .services import group_party_types

                group = get_object_or_404(accounting(TallyLedgerGroup.objects.all(), company), pk=selected,
                                          connection=connection)
                if group_party_types(company.pk, connection.pk).get(group.external_id) != "CUSTOMER":
                    raise ValidationError({"ledger_group_id": "Select a customer group under Sundry Debtors."})
                config.update(ledger_group_id=group.pk, ledger_group=group.name)
        if "gst_registration_id" in raw:
            selected = raw["gst_registration_id"]
            if selected is None:
                config.pop("gst_registration_id", None)
            else:
                registration = get_object_or_404(accounting(TallyGstRegistration.objects.all(), company), pk=selected,
                                                  connection=connection, is_active=True, verified_at__isnull=False)
                from .services import is_valid_gstin

                if not is_valid_gstin(registration.gstin):
                    raise ValidationError({"gst_registration_id": "Select a verified GST registration with a valid GSTIN."})
                config.update(gst_registration_id=registration.pk, supplier_gstin=registration.gstin,
                              supplier_state=registration.state, supplier_state_code=registration.gstin[:2])
        # Preserve stock neutrality verification flag if present
        if "stock_neutrality_verified" in raw:
            config["stock_neutrality_verified"] = bool(raw.get("stock_neutrality_verified"))
        elif connection.accounting_config:
            config["stock_neutrality_verified"] = bool(connection.accounting_config.get("stock_neutrality_verified", False))
        voucher_type_id = raw.get("voucher_type_id")
        voucher_name = str(raw.get("voucher_type") or "").strip()
        if voucher_type_id:
            voucher_type = accounting(TallyVoucherType.objects.all(), company).filter(
                pk=voucher_type_id, connection=connection, company=company
            ).first()
        elif voucher_name:
            voucher_matches = accounting(TallyVoucherType.objects.all(), company).filter(
                connection=connection, company=company, name=voucher_name
            )
            voucher_type = voucher_matches.first() if voucher_matches.count() == 1 else None
            if voucher_matches.count() > 1:
                raise ValidationError({"voucher_type_id": "Voucher type name is ambiguous; select its imported ID."})
        else:
            voucher_type = None
        if voucher_type_id and not voucher_type:
            raise ValidationError({"voucher_type_id": "Select a voucher type imported for this connection."})
        if voucher_type:
            config.update(voucher_type=voucher_type.name, voucher_type_id=voucher_type.pk)
        if config["optional_voucher_enabled"]:
            if installed_optional:
                optional_type = voucher_type if voucher_type and voucher_type.numbering_method.casefold() == "automatic" else None
            else:
                optional_type_id = raw.get("optional_voucher_type_id", previous_config.get("optional_voucher_type_id"))
                optional_type = accounting(TallyVoucherType.objects.all(), company).filter(
                    pk=optional_type_id, connection=connection, company=company
                ).first() if optional_type_id else None
            if optional_type is None:
                raise ValidationError({"optional_voucher_type_id": "Select a supported imported Sales voucher type for Optional Sales."})
            config["optional_voucher_type_id"] = optional_type.pk
            config["optional_voucher_name"] = optional_type.name

        sales_ledger_id = raw.get("sales_ledger_id")
        sales_ledger_name = str(raw.get("sales_ledger") or "").strip()
        if sales_ledger_id:
            sales_ledger = accounting(TallyLedger.objects.all(), company).filter(
                pk=sales_ledger_id, connection=connection, company=company
            ).select_related("parent_group").first()
        elif sales_ledger_name:
            matches = accounting(TallyLedger.objects.all(), company).filter(
                connection=connection, company=company, name=sales_ledger_name
            ).select_related("parent_group")
            sales_ledger = matches.first() if matches.count() == 1 else None
            if matches.count() > 1:
                raise ValidationError({"sales_ledger_id": "Ledger name is ambiguous; select its imported ID."})
        else:
            sales_ledger = None
        if (sales_ledger_id or sales_ledger_name) and not sales_ledger:
            raise ValidationError({"sales_ledger_id": "Select an imported ledger from this connection."})
        if sales_ledger and sales_ledger_classification(sales_ledger) != "eligible":
            raise ValidationError({"sales_ledger_id": "Select a non-customer Sales/Income ledger."})
        if sales_ledger:
            config.update(sales_ledger=sales_ledger.name, sales_ledger_id=sales_ledger.pk)

        unit_id = raw.get("unit_id")
        unit_name = str(raw.get("unit") or "").strip()
        if unit_id:
            unit = accounting(TallyUnitOfMeasure.objects.all(), company).filter(
                pk=unit_id, connection=connection, company=company
            ).first()
        elif unit_name:
            units = accounting(TallyUnitOfMeasure.objects.all(), company).filter(
                connection=connection, company=company, name=unit_name
            )
            unit = units.first() if units.count() == 1 else None
            if units.count() > 1:
                raise ValidationError({"unit_id": "Unit name is ambiguous; select its imported ID."})
        else:
            unit = None
        if (unit_id or unit_name) and not unit:
            raise ValidationError({"unit_id": "Select an imported unit from this connection."})
        if unit:
            config.update(unit=unit.name, unit_id=unit.pk)
        master_id = raw.get("invoice_stock_master_id")
        catalog_id = raw.get("invoice_stock_catalog_id",
                             previous_config.get("invoice_stock_catalog_id")
                             if master_id is None and (hosted_draft or representation == "INVENTORY") else None)
        if catalog_id is not None:
            if master_id is not None or not isinstance(catalog_id, str):
                raise ValidationError({"invoice_stock_catalog_id": "Select one stock item for this draft."})
            record = _invoice_catalog_record(company, connection, config, catalog_id, hosted_draft)
            if record.get("unit") and unit and unit.name != record["unit"]:
                raise ValidationError({"unit_id": "Select the imported stock item's unit."})
            config["invoice_stock_catalog_id"] = catalog_id
            if not unit:
                config["unit"] = record.get("unit") or ""
        if master_id is not None:
            master = get_object_or_404(accounting(TallyStockMaster.objects.all(), company), pk=master_id, connection=connection)
            config["invoice_stock_master_id"] = master.pk
            config["invoice_stock_master_name"] = master.name
            if master.unit:
                if unit and unit.name != master.unit:
                    raise ValidationError({"unit_id": "Select the imported stock item's unit."})
                config["unit"] = master.unit
                config["unit_id"] = unit.pk if unit else None
        if not config["party_ledger_required"]:
            raise ValidationError("Invoice sync requires a customer ledger.")
        if config["supplier_state_code"] and config["supplier_state_code"] not in gst.INDIAN_STATES:
            raise ValidationError({"supplier_state_code": "Unknown Indian state/UT code."})
        tax_ledgers = raw.get("tax_ledgers") or []
        if not isinstance(tax_ledgers, list):
            raise ValidationError({"tax_ledgers": "Expected a list."})
        for entry in tax_ledgers:
            if not isinstance(entry, dict) or not entry.get("ledger_id"):
                raise ValidationError({"tax_ledgers": "Each tax ledger must select an imported ledger ID."})
            try:
                rate = Decimal(str(entry.get("rate") or 0))
            except Exception:
                raise ValidationError({"tax_ledgers": "Tax rate must be a number."})
            if not rate.is_finite() or rate <= 0 or rate > 100:
                raise ValidationError({"tax_ledgers": "Tax rates must be between 0 and 100."})
            kind = str(entry.get("kind") or "").upper()
            if kind not in {"CGST", "SGST", "UTGST", "IGST", "CESS"}:
                raise ValidationError({"tax_ledgers": "Select CGST, SGST, UTGST, IGST or CESS explicitly."})
            tax_ledger = accounting(TallyLedger.objects.all(), company).filter(
                pk=entry["ledger_id"], connection=connection, company=company
            ).select_related("parent_group").first()
            if tax_ledger is None:
                raise ValidationError({"tax_ledgers": "Select an imported tax ledger from this connection."})
            if not tax_ledger_classification(tax_ledger):
                raise ValidationError({"tax_ledgers": "Selected ledger is not a non-customer Duties & Taxes ledger."})
            config["tax_ledgers"].append(
                {"ledger_id": tax_ledger.pk, "ledger": tax_ledger.name, "rate": str(rate), "kind": kind}
            )
        if config["invoice_tax_mode"] == "NO_GST_TEST" and not no_gst_invoice_test_allowed(connection):
            raise ValidationError({"invoice_tax_mode": "No-GST invoices require a verified test company or an approved isolated test workspace."})
        return self._persist_invoice_setup(request, company, connection, raw, config, hosted_draft, auto_import)

    def _persist_invoice_setup(self, request, company, connection, raw, config, hosted_draft, auto_import):
        connection.accounting_config = config
        if hosted_draft and raw.get("tally_stock_deduction_allowed") is True:
            if not installed_gst_item_pilot(connection, config):
                raise ValidationError({"invoice": ["stock_effect_approval_requires_verified_gst_setup"]})
            if not scheduling.active_request_administrator(request.user.pk, company.pk):
                raise PermissionDenied("A current workspace administrator must approve the Optional invoice stock-effect check.")
        # Stock deduction authorization is connection-scoped and requires explicit
        # tenant-admin action. It is never inferred from the config boolean alone.
        if "tally_stock_deduction_allowed" in raw:
            allowed = raw["tally_stock_deduction_allowed"]
            config["tally_stock_deduction_allowed"] = allowed
            TallyStockDeductionAuthorization.objects.update_or_create(
                company=company,
                connection=connection,
                defaults={
                    "is_authorized": allowed,
                    "authorized_by": request.user if allowed else None,
                    "authorized_at": timezone.now() if allowed else None,
                    "risk_acknowledged": allowed,
                    "authorization_reason": (
                        "Administrator authorized stock-effect checks for verified Optional GST test invoices."
                        if hosted_draft else raw.get("stock_deduction_reason", "")
                    ) if allowed else "",
                    "last_reviewed_at": timezone.now(),
                    "last_reviewed_by": request.user,
                },
            )
        connection.auto_invoice_sync_enabled = auto_import
        readiness = accounting_config_readiness(connection, config, for_setup=True)
        connection.accounting_config_state = "VERIFIED" if readiness["ready"] else "NEEDS_REVIEW"
        connection.save(update_fields=["accounting_config", "accounting_config_state", "auto_invoice_sync_enabled", "updated_at"])
        TallyManagementAudit.objects.create(
            company=company, connection=connection, action="ACCOUNTING_CONFIG_UPDATED", actor=request.user, details=config,
        )
        return Response(
            {
                "id": connection.id,
                "accounting_config": config,
                "accounting_config_state": connection.accounting_config_state,
                "saved": True,
                "ready": readiness["ready"],
                "blocking": [i for i in readiness["issues"] if i["invoice_blocking"]],
                "warnings": [i for i in readiness["issues"] if not i["invoice_blocking"]],
                **_accounting_config_status(connection, config, readiness=readiness),
            }
        )

    def _save_invoice_setup(self, request, company, connection, raw, hosted_draft):
        representation = raw["invoice_representation"]
        master_id = raw["invoice_stock_master_id"]
        catalog_id = raw["invoice_stock_catalog_id"]
        if representation not in ("ACCOUNTING", "INVENTORY"):
            raise ValidationError({"invoice_representation": "Select Accounting Invoice or Item Invoice."})
        if ((master_id is not None and (type(master_id) is not int or master_id <= 0))
                or (catalog_id is not None and not isinstance(catalog_id, str))
                or (master_id is not None and catalog_id is not None)):
            raise ValidationError({"invoice_stock_master_id": "Select one stock item from this company."})
        if representation == "INVENTORY" and master_id is None and catalog_id is None:
            raise ValidationError({"invoice_stock_master_id": "Select a stock item for the Item Invoice."})

        config = {**(connection.accounting_config or {}), "invoice_representation": representation, "voucher_mode": representation}
        config.setdefault("invoice_tax_mode", "NORMAL_GST")
        for field in ("invoice_stock_master_id", "invoice_stock_master_name", "invoice_stock_catalog_id"):
            config.pop(field, None)
        if master_id is not None:
            master = get_object_or_404(accounting(TallyStockMaster.objects.all(), company), pk=master_id, connection=connection)
            config.update(invoice_stock_master_id=master.pk, invoice_stock_master_name=master.name,
                          unit=master.unit, unit_id=None)
        elif catalog_id is not None:
            record = _invoice_catalog_record(company, connection, config, catalog_id, hosted_draft)
            unit_name = record.get("unit") or ""
            units = list(TallyUnitOfMeasure.objects.filter(
                connection=connection, company=company, name=unit_name,
            ).values_list("pk", flat=True)[:2]) if unit_name else []
            config.update(invoice_stock_catalog_id=catalog_id, unit=unit_name, unit_id=units[0] if len(units) == 1 else None)

        return self._persist_invoice_setup(
            request, company, connection, raw, config, hosted_draft, connection.auto_invoice_sync_enabled,
        )

    @transaction.atomic
    def delete(self, request, pk):
        company = admin_company(request)
        connection = get_object_or_404(
            TallyCompanyConnection.objects.select_for_update(), pk=pk, company=company
        )
        if connection.dataset_id is not None or connection.retired_at is not None:
            raise ValidationError({"detail": "A dataset-bound connection must be retained."})
        if connection.status == "SYNCING":
            raise ValidationError({"detail": "Cannot delete a connection that is currently syncing."})
        if TallyLedger.objects.filter(connection=connection).exists():
            raise ValidationError({"detail": "Cannot delete a connection with imported ledgers."})
        if connection.has_history():
            raise ValidationError({"detail": "A connection with accounting history or pairing evidence must be retained."})
        from apps.tally.models import TallyManagementAudit
        TallyManagementAudit.objects.create(
            company=company,
            action="CONNECTION_REMOVED",
            actor=request.user,
            details={"connection_id": connection.pk, "name": connection.name, "external_id": connection.external_id},
        )
        connection.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminTestCompanyAuthorizationView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def _connection(self, request, pk):
        return get_object_or_404(
            TallyCompanyConnection, pk=pk, company=admin_company(request)
        )

    def get(self, request, pk):
        connection = self._connection(request, pk)
        agents = TallyAgent.objects.filter(connection=connection, is_active=True).order_by("id")
        return Response({
            "connection_id": connection.pk,
            "is_test_company": connection.is_test_company,
            "verified_identity_matches": verified_company_identity_matches(connection),
            "verified_company_guid": (
                connection.verified_company_identifier
                if verified_company_identity_matches(connection)
                and connection.verified_company_identifier not in {connection.external_id, connection.name}
                else ""
            ),
            "test_import_enabled": test_connection_authorized(connection),
            "allowlisted_connector_suffix": connection.test_connector_identifier[-8:],
            "agents": [{"id": agent.pk, "name": agent.name, "identifier_suffix": str(agent.identifier)[-8:]}
                       for agent in agents],
        })

    @transaction.atomic
    def patch(self, request, pk):
        company = admin_company(request)
        connection = accounting(TallyCompanyConnection.objects.all(), company).select_for_update(of=("self",)).filter(
            pk=pk, company=company
        ).first()
        if connection is None:
            raise ValidationError({"connection": "Connection not found for this company."})
        is_test = request.data.get("is_test_company")
        if not isinstance(is_test, bool):
            raise ValidationError({"is_test_company": "Expected true or false."})
        previous = {
            "is_test_company": connection.is_test_company,
            "test_connector_identifier": connection.test_connector_identifier,
            "verified_company_identifier": connection.verified_company_identifier,
        }
        observed_name = str(request.data.get("observed_company_name") or "").strip()
        observed_guid = str(request.data.get("observed_company_guid") or "").strip()
        if observed_name or observed_guid:
            if request.data.get("confirmation") is not True:
                raise ValidationError({"confirmation": "Confirm the XML-exported company identity."})
            if observed_name.casefold() != str(connection.name or "").strip().casefold():
                raise ValidationError({"observed_company_name": "The exported name does not match this connection."})
            try:
                connection.verified_company_identifier = str(uuid.UUID(observed_guid))
            except (ValueError, AttributeError):
                raise ValidationError({"observed_company_guid": "Enter the GUID returned by the Tally XML company export."})
        if is_test:
            if request.data.get("confirmation") is not True:
                raise ValidationError({"confirmation": "Confirm this is the local Tally test company."})
            if not verified_company_identity_matches(connection):
                raise ValidationError({"detail": "Verify the imported Tally company identity first."})
            agent = TallyAgent.objects.filter(
                pk=request.data.get("agent"), connection=connection, is_active=True
            ).first()
            if agent is None:
                raise ValidationError({"agent": "Select an active agent registered to this connection."})
            connection.is_test_company = True
            connection.test_connector_identifier = str(agent.identifier)
        else:
            connection.is_test_company = False
            connection.test_connector_identifier = ""
        update_fields = ["is_test_company", "test_connector_identifier", "updated_at"]
        if observed_guid:
            update_fields.append("verified_company_identifier")
        connection.save(update_fields=update_fields)
        TallyManagementAudit.objects.create(
            company=company,
            connection=connection,
            actor=request.user,
            action="TEST_COMPANY_CONFIGURED",
            details={
                "before": previous,
                "after": {
                    "is_test_company": connection.is_test_company,
                    "verified_company_identifier": connection.verified_company_identifier,
                    "test_connector_identifier_suffix": connection.test_connector_identifier[-8:],
                },
            },
        )
        return self.get(request, pk)


class AdminAccountingReadinessView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, pk):
        from .dispatch_readiness import verified_item_invoice_setups

        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=pk, company=company)
        config = connection.accounting_config or {}
        result = accounting_config_readiness(connection, config, for_setup=True)
        if request.query_params.get("preview") != "true" and not getattr(request, "tally_hosted_review", False):
            if result["ready"] and connection.accounting_config_state != "VERIFIED":
                connection.accounting_config_state = "VERIFIED"
                connection.save(update_fields=["accounting_config_state", "updated_at"])
            TallyManagementAudit.objects.create(
                company=company,
                connection=connection,
                action="ACCOUNTING_VALIDATED",
                actor=request.user,
                details={"result": result},
            )
        return Response({
            "connection_id": connection.id,
            "state": connection.accounting_config_state,
            "verified_item_invoice_setups": verified_item_invoice_setups(operating_context(company.pk), connection),
            **result,
            **_accounting_config_status(connection, config, readiness=result),
        })


class AdminAccountingAutoConfigureView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request):
        company = admin_company(request)
        connection_id = request.data.get("connection")
        if not connection_id:
            return Response(
                {"detail": "connection is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        connection = get_object_or_404(
            accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company
        )
        from apps.tally.services import auto_configure_accounting
        result = auto_configure_accounting(connection, actor=request.user)
        return Response({
            "connection_id": connection.id,
            "accounting_config": result["config"],
            "state": result["state"],
            "ready": result["ready"],
            "issues": result["issues"],
        })


class AdminInvoiceReadinessView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, invoice_id):
        company = admin_company(request)
        invoice = get_object_or_404(
            operating_context(company.pk).scope(DispatchInvoice.objects.select_related("customer__tally_ledger__connection")),
            pk=invoice_id,
        )
        if not _company_customers(company).filter(pk=invoice.customer_id).exists():
            raise PermissionDenied("Invoice belongs to another company.")

        mapping_qs = accounting(TallyLedger.objects.all(), company).filter(
            company=company,
            connection__is_enabled=True,
        ).filter(Q(pk=invoice.customer.tally_ledger_id) | Q(customer=invoice.customer))
        connection_id = request.query_params.get("connection")
        if connection_id:
            connection = get_object_or_404(
                accounting(TallyCompanyConnection.objects.all(), company),
                pk=connection_id,
                company=company,
                is_enabled=True,
            )
            ledger = mapping_qs.filter(connection=connection).first()
            if ledger is None:
                return Response({
                    "invoice_id": invoice.id,
                    "connection_id": connection.id,
                    "ready": False,
                    "blocking": [{
                        "code": "customer_ledger_mapping",
                        "message": "Customer is not mapped to a ledger in this Tally connection.",
                        "severity": "error",
                        "action": "Create or confirm the customer-ledger mapping for this company.",
                    }],
                    "warnings": [],
                })
        else:
            ledger = mapping_qs.select_related("connection").first()
            if ledger is None:
                return Response({
                    "invoice_id": invoice.id,
                    "connection_id": None,
                    "ready": False,
                    "blocking": [{
                        "code": "customer_ledger_mapping",
                        "message": "Customer is not mapped to an enabled Tally ledger.",
                        "severity": "error",
                        "action": "Create or confirm a customer-ledger mapping for this company.",
                    }],
                    "warnings": [],
                })
            connection = ledger.connection

        from apps.tally.invoice_setup_verification import stored_shipment_preparation
        from apps.tally.services import _current_dispatch_approval, invoice_readiness
        from apps.tally.optional_execution_authority import business_review_draft
        frozen = stored_shipment_preparation(invoice)
        if (invoice.review_status == "AWAITING_REVIEW" and frozen.get("preparation_only")
                and frozen["connection_id"] == connection.pk):
            blocking = []
            try:
                business_review_draft(invoice, connection, operating_context(company.pk))
            except ValidationError as error:
                blocking = [{"code": "prepared_invoice_review_required", "severity": "error", "message": str(error.detail[0])}]
            return Response({
                "invoice_id": invoice.id, "connection_id": connection.id, "ready": not blocking, "warnings": [],
                "blocking": blocking,
                "grouped_lines": frozen["grouped_lines"], "ledger_name": frozen["ledger_name"],
                "total": frozen["total"], "tax_allocations": frozen["tax_allocations"],
            })
        if invoice.dataset_id is not None and invoice.review_status == "AWAITING_REVIEW":
            try:
                result = _current_dispatch_approval(invoice, connection, operating_context(company.pk))
            except ValidationError as error:
                result = {
                    "ready": False, "warnings": [], "grouped_lines": [], "ledger_name": ledger.name,
                    "total": str(invoice.total), "tax_allocations": [],
                    "blocking": error.detail.get("details") or [
                        {"code": code, "severity": "error", **(
                            {"message": "Invoice Setup changed after this shipment was dispatched.",
                             "action": "Use the current setup, then review the updated GST and total before approving."}
                            if code == "dispatch_evidence_config_changed" else
                            {"message": str(code).replace("_", " ").capitalize(),
                             "action": "Review the shipment accounting evidence."}
                        )}
                        for code in error.detail.get("invoice", [])
                    ],
                }
            else:
                result["ledger_name"] = ledger.name
                result = {key: result[key] for key in (
                    "ready", "warnings", "grouped_lines", "ledger_name", "total", "tax_allocations", "blocking",
                )}
        else:
            result = invoice_readiness(invoice, connection, ledger)
        TallyManagementAudit.objects.create(
            company=company,
            connection=connection,
            action="INVOICE_VALIDATED",
            actor=request.user,
            details={"invoice_id": invoice.id, "result": result},
        )
        return Response({
            "invoice_id": invoice.id,
            "connection_id": connection.id,
            "ready": result["ready"],
            "blocking": result["blocking"],
            "warnings": result["warnings"],
            "grouped_lines": result["grouped_lines"],
            "ledger_name": result["ledger_name"],
            "total": result["total"],
            "tax_allocations": result["tax_allocations"],
        })


class AdminStockMasterConfigurationView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        qs = accounting(TallyStockMasterConfiguration.objects.all(), company).filter(
            company=company
        ).select_related("connection", "item", "verified_stock_master")
        query = request.query_params.get("search")
        connection_id = request.query_params.get("connection")
        status_filter = request.query_params.get("status")
        if query:
            qs = qs.filter(Q(description__icontains=query) | Q(category__icontains=query))
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        if status_filter:
            qs = qs.filter(mapping_status=status_filter)
        return _paginated_list_response(
            qs, request, self, TallyStockMasterConfigurationSerializer
        )

    def post(self, request):
        company = admin_company(request)
        serializer = TallyStockMasterConfigurationSerializer(
            data=request.data, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        config = serializer.save(company=company, mapping_status="MAPPING_REQUIRED")
        return Response(
            TallyStockMasterConfigurationSerializer(config).data,
            status=status.HTTP_201_CREATED,
        )


class AdminStockMasterConfigurationDetailView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def _get(self, request, pk):
        company = admin_company(request)
        return get_object_or_404(
            accounting(TallyStockMasterConfiguration.objects.all(), company),
            pk=pk,
        )

    def get(self, request, pk):
        return Response(TallyStockMasterConfigurationSerializer(self._get(request, pk)).data)

    def patch(self, request, pk):
        config = self._get(request, pk)
        serializer = TallyStockMasterConfigurationSerializer(
            config, data=request.data, partial=True, context={"request": request}
        )
        serializer.is_valid(raise_exception=True)
        config = serializer.save(
            mapping_status="MAPPING_REQUIRED", verified_stock_master=None, verified_tally_identity="",
        )
        return Response(TallyStockMasterConfigurationSerializer(config).data)

    def delete(self, request, pk):
        config = self._get(request, pk)
        config.is_active = False
        config.mapping_status = "DISABLED"
        config.save(update_fields=["is_active", "mapping_status", "updated_at"])
        return Response(status=status.HTTP_204_NO_CONTENT)


def _catalog_checkpoint(company, connection_id, component, *, context=None):
    from . import company_onboarding
    from .master_sync import CATALOG_PROFILES, _rows
    from .prepared_sync import active_test_scope

    scope = master_sync.active_actual_baseline()
    context = context or operating_context(company.pk)
    if company_onboarding.enabled() and (technical := operational_connections(company.pk, context=context).filter(
            pk=connection_id).first()):
        scope = company_onboarding.active_scope(technical) or {}
    if not scope and (restored := active_test_scope(context)):
        scope = {**restored, "workspace_revision": context.provenance}
    if (scope.get("profile") in CATALOG_PROFILES and connection_id == str(scope.get("connection"))
            and scope.get("workspace_revision") == context.provenance
            and operational_connections(company.pk, context=context).filter(pk=connection_id,
                dataset_id=scope["dataset"], dataset_observed_guid=scope["company_guid"]).exists()):
        return _rows(connection_id, context.provenance).filter(
            component=component, source__version__in=CATALOG_PROFILES, source__epoch=scope["epoch"],
            recovery_reason="", publication__status="COMPLETED",
        ).first()


def _invoice_catalog_record(company, technical, config, catalog_id, hosted_draft):
    from . import company_onboarding

    scope = company_onboarding.active_scope(technical) if not hosted_draft and company_onboarding.enabled() else None
    if (not hosted_draft and (not scope or scope.get("profile") != master_sync.ACTUAL_SETUP)
            and not installed_gst_item_pilot(technical, {**config, "invoice_stock_catalog_id": catalog_id})):
        raise PermissionDenied("Catalog item selections need the approved invoice setup profile.")
    checkpoint = _catalog_checkpoint(company, str(technical.pk), "stock_masters")
    if (not checkpoint or catalog_id not in checkpoint.evidence["records"]
            or catalog_id.replace("-", "") not in checkpoint.evidence["usable"]):
        raise ValidationError({"invoice_stock_catalog_id": "Select a stock item from this company's current catalog."})
    return checkpoint.evidence["records"][catalog_id]


def _catalog_rows(request, view, company, component, fields, *, context=None):
    checkpoint = _catalog_checkpoint(company, request.query_params.get("connection"), component, context=context)
    rows = []
    if checkpoint:
        query = request.query_params.get("search", "").casefold()
        for identity, record in checkpoint.evidence["records"].items():
            if identity.replace("-", "") not in checkpoint.evidence["usable"]:
                continue
            row = {field: record.get(key) for field, key in fields.items()}
            if query in identity or any(query in str(value or "").casefold() for value in row.values()):
                rows.append({**row, "external_id": identity, "catalog_only": True})
    rows.sort(key=lambda row: (row["name"].casefold(), row["external_id"]))
    paginator = OutstandingPagination()
    return paginator.get_paginated_response(paginator.paginate_queryset(rows, request, view=view))


class AdminStockMasterListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        context = self.read_context(request, company)
        if request.query_params.get("catalog") == "true":
            return _catalog_rows(request, self, company, "stock_masters",
                                 {"name": "name", "unit": "unit", "parent_group": "parent"}, context=context)
        qs = accounting(TallyStockMaster.objects.all(), company, context=context).filter(
            company=company, connection__company=company,
        ).select_related("connection")
        query = request.query_params.get("search")
        if query:
            qs = qs.filter(Q(name__icontains=query) | Q(external_id__icontains=query))
        connection_id = request.query_params.get("connection")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        return _paginated_list_response(qs, request, self, TallyStockMasterSerializer)


class AdminStockGroupListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        if request.query_params.get("catalog") == "true":
            return _catalog_rows(request, self, company, "stock_groups", {"name": "name", "parent_external_id": "parent"})
        qs = accounting(TallyStockGroup.objects.all(), company).filter(company=company, connection__company=company).select_related("connection")
        query = request.query_params.get("search")
        if query:
            qs = qs.filter(Q(name__icontains=query) | Q(external_id__icontains=query))
        connection_id = request.query_params.get("connection")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        return _paginated_list_response(qs, request, self, TallyStockGroupSerializer)


class AdminUnitOfMeasureListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        context = self.read_context(request, company)
        if request.query_params.get("catalog") == "true":
            return _catalog_rows(request, self, company, "units", {
                "name": "name", "formal_name": "formal_name", "decimal_places": "decimal_places",
            }, context=context)
        qs = accounting(TallyUnitOfMeasure.objects.all(), company, context=context).filter(
            company=company, connection__company=company).select_related("connection")
        query = request.query_params.get("search")
        if query:
            qs = qs.filter(Q(name__icontains=query) | Q(external_id__icontains=query))
        connection_id = request.query_params.get("connection")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        return _paginated_list_response(qs, request, self, TallyUnitOfMeasureSerializer)


class AdminGstRegistrationListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        qs = accounting(TallyGstRegistration.objects.all(), company, context=self.read_context(request, company)
            ).filter(company=company, connection__company=company).select_related("connection")
        if search := request.query_params.get("search"):
            qs = qs.filter(Q(name__icontains=search) | Q(gstin__icontains=search))
        connection_id = request.query_params.get("connection")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        return _paginated_list_response(qs, request, self, TallyGstRegistrationSerializer)


class AdminVoucherTypeListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        from .voucher_classification import category, qualified_catalog

        company = admin_company(request)
        qs = accounting(TallyVoucherType.objects.all(), company, context=self.read_context(request, company)
            ).filter(company=company, connection__company=company).select_related("connection")
        query = request.query_params.get("search")
        if query:
            qs = qs.filter(Q(name__icontains=query) | Q(external_id__icontains=query))
        connection_id = request.query_params.get("connection")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        response = _paginated_list_response(qs, request, self, TallyVoucherTypeSerializer)
        rows = response.data["results"]
        connections = TallyCompanyConnection.objects.filter(company=company, pk__in={row["connection"] for row in rows})
        catalogs = {row.pk: qualified_catalog(row) for row in connections}
        for row in rows:
            catalog = catalogs.get(row["connection"], {})
            row["native_parent"] = catalog.get("parents", {}).get(row["external_id"], {}).get("parent")
            row["category"] = category(row["name"], catalog.get("categories", {}))
        return response


class AdminMasterSyncStatusView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        connection_id = request.query_params.get("connection")
        if not connection_id:
            return Response(
                {"detail": "connection query parameter is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        connection = get_object_or_404(
            accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company
        )
        run = (
            accounting(TallySyncRun.objects.all(), company).filter(connection=connection, status="COMPLETED")
            .order_by("-completed_at")
            .first()
        )
        verified_ids = accounting(TallyStockMasterConfiguration.objects.all(), company).filter(
            connection=connection, is_active=True, mapping_status="VERIFIED",
        ).values_list("verified_stock_master_id", flat=True)
        stock_masters = accounting(TallyStockMaster.objects.all(), company).filter(connection=connection)
        stock_total = stock_masters.count()
        stock_verified = stock_masters.filter(
            pk__in=[i for i in verified_ids if i]
        ).count()
        if run is None:
            return Response({
                "last_sync_at": None,
                "stock_groups": 0,
                "units": 0,
                "voucher_types": 0,
                "stock_masters": stock_total,
                "stock_masters_verified": stock_verified,
                "warnings": [],
            })
        groups = accounting(TallyStockGroup.objects.all(), company).filter(connection=connection).count()
        units = accounting(TallyUnitOfMeasure.objects.all(), company).filter(connection=connection).count()
        vtypes = accounting(TallyVoucherType.objects.all(), company).filter(connection=connection).count()
        warnings = []
        if groups == 0:
            warnings.append("No stock groups imported in last sync.")
        if units == 0:
            warnings.append("No units of measure imported in last sync.")
        if vtypes == 0:
            warnings.append("No voucher types imported in last sync.")
        if stock_total == 0:
            warnings.append("No stock masters imported in last sync.")
        elif stock_verified < stock_total:
            warnings.append(
                f"{stock_total - stock_verified} stock masters have no verified mapping."
            )
        return Response({
            "last_sync_at": run.completed_at,
            "stock_groups": groups,
            "units": units,
            "voucher_types": vtypes,
            "stock_masters": stock_total,
            "stock_masters_verified": stock_verified,
            "warnings": warnings,
        })


class AdminStockMasterVerifyView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request, pk):
        from apps.business.datasets import operating_context
        from .stock_mapping import (
            current_master_run, piece_unit, seen_in_master_run, stock_master_identity_issue, valid_hsn,
        )

        company = admin_company(request)
        config = get_object_or_404(
            accounting(TallyStockMasterConfiguration.objects.all(), company).select_related("connection"),
            pk=pk,
            company=company,
            is_active=True,
        )
        master = get_object_or_404(
            accounting(TallyStockMaster.objects.all(), company),
            pk=request.data.get("stock_master"),
            company=company,
            connection=config.connection,
        )
        context = operating_context(company.pk)
        if not context.legacy:
            issue = stock_master_identity_issue(master)
            if issue:
                raise ValidationError({"stock_master": issue})
            if not seen_in_master_run(master, current_master_run(config.connection, context)):
                raise ValidationError({"stock_master": "The stock master was not seen in the current completed sync."})
            if not piece_unit(master.unit):
                raise ValidationError({"stock_master": "A piece-compatible stock unit is required."})
            if not valid_hsn(master.hsn):
                raise ValidationError({"stock_master": "A valid imported HSN/SAC is required."})
        if not master.hsn:
            raise ValidationError({"stock_master": "Selected Tally stock master has no HSN."})
        if config.hsn and config.hsn != master.hsn:
            raise ValidationError({"stock_master": "HSN does not match the configured mapping."})
        if not master.unit:
            raise ValidationError({"stock_master": "Selected Tally stock master has no unit."})
        if config.unit and config.unit.lower() != master.unit.lower():
            raise ValidationError({"stock_master": "Unit does not match the configured mapping."})
        config.verified_stock_master = master
        config.verified_tally_identity = master.external_id
        config.description = master.name
        config.hsn = config.hsn or master.hsn
        config.unit = config.unit or master.unit
        config.mapping_status = "VERIFIED"
        config.save(update_fields=[
            "verified_stock_master", "verified_tally_identity", "description",
            "hsn", "unit", "mapping_status", "updated_at",
        ])
        master.verified_at = timezone.now()
        master.save(update_fields=["verified_at"])
        return Response(TallyStockMasterConfigurationSerializer(config).data)


class AdminStockMasterAutoMatchView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request):
        company = admin_company(request)
        connection_id = request.data.get("connection")
        if not connection_id:
            return Response(
                {"detail": "connection is required."},
                status=status.HTTP_400_BAD_REQUEST,
            )
        connection = get_object_or_404(
            accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company
        )
        apply = bool(request.data.get("apply", False))

        # Create category-level configurations from StockFlow item categories
        # so the Admin never has to map every individual garment design.
        created_configs = 0
        if request.data.get("create_categories", True):
            from apps.items.models import Item
            categories = (
                Item.objects.filter(brand=company, is_deleted=False)
                .exclude(category="")
                .values_list("category", flat=True)
                .distinct()
            )
            existing = set(
                accounting(TallyStockMasterConfiguration.objects.all(), company).filter(
                    connection=connection, item__isnull=True, is_active=True
                ).values_list("category", flat=True)
            )
            for category in sorted(set(categories) - existing):
                TallyStockMasterConfiguration.objects.create(
                    company=company,
                    connection=connection,
                    item=None,
                    category=category,
                    description=category,
                    hsn="",
                    unit="",
                    mapping_status="MAPPING_REQUIRED",
                )
                created_configs += 1

        configs = accounting(TallyStockMasterConfiguration.objects.all(), company).filter(
            company=company,
            connection=connection,
            is_active=True,
            mapping_status__in=["MAPPING_REQUIRED", "UNVERIFIED"],
        ).select_related("verified_stock_master")
        masters = accounting(TallyStockMaster.objects.all(), company).filter(
            company=company, connection=connection
        )

        # Build name -> master map (lowercase) and stock-group name set.
        name_to_masters = {}
        for master in masters:
            key = master.name.strip().lower()
            name_to_masters.setdefault(key, []).append(master)
        group_names = set(
            accounting(TallyStockGroup.objects.all(), company).filter(
                company=company, connection=connection
            ).values_list("name", flat=True)
        )
        group_names = {name.strip().lower() for name in group_names}

        results = {
            "suggested": 0,
            "applied": 0,
            "ambiguous": 0,
            "hsn_conflict": 0,
            "unit_conflict": 0,
            "created_configs": created_configs,
            "details": [],
        }

        for config in configs:
            key = (config.category or config.description).strip().lower()
            matches = name_to_masters.get(key, [])
            if not matches:
                status_value = (
                    "group_not_invoiceable"
                    if key in group_names
                    else "no_match"
                )
                results["details"].append({
                    "config_id": config.id,
                    "description": config.description,
                    "status": status_value,
                })
                continue
            if len(matches) > 1:
                results["ambiguous"] += 1
                results["details"].append({
                    "config_id": config.id,
                    "description": config.description,
                    "status": "ambiguous",
                    "candidate_count": len(matches),
                })
                continue

            master = matches[0]
            hsn_ok = not config.hsn or config.hsn == master.hsn
            unit_ok = not config.unit or config.unit.lower() == master.unit.lower()

            if not hsn_ok:
                results["hsn_conflict"] += 1
                results["details"].append({
                    "config_id": config.id,
                    "description": config.description,
                    "status": "hsn_conflict",
                    "config_hsn": config.hsn,
                    "master_hsn": master.hsn,
                })
                continue
            if not unit_ok:
                results["unit_conflict"] += 1
                results["details"].append({
                    "config_id": config.id,
                    "description": config.description,
                    "status": "unit_conflict",
                    "config_unit": config.unit,
                    "master_unit": master.unit,
                })
                continue
            if not master.hsn or not master.unit:
                # Never fabricate HSN/unit; verification needs both on the master.
                results["details"].append({
                    "config_id": config.id,
                    "description": config.description,
                    "status": "master_incomplete",
                    "master_id": master.id,
                    "master_name": master.name,
                })
                continue

            results["suggested"] += 1
            detail = {
                "config_id": config.id,
                "description": config.description,
                "status": "candidate",
                "master_id": master.id,
                "master_name": master.name,
                "master_hsn": master.hsn,
                "master_unit": master.unit,
            }

            if apply:
                config.verified_stock_master = master
                config.verified_tally_identity = master.external_id
                config.mapping_status = "UNVERIFIED"
                config.hsn = config.hsn or master.hsn
                config.unit = config.unit or master.unit
                config.save(update_fields=[
                    "verified_stock_master", "verified_tally_identity",
                    "mapping_status", "hsn", "unit", "updated_at",
                ])
                from apps.tally.models import TallyManagementAudit
                TallyManagementAudit.objects.create(
                    company=company,
                    connection=connection,
                    action="STOCK_MASTER_AUTO_MATCHED",
                    actor=request.user,
                    details={
                        "config_id": config.id,
                        "master_id": master.id,
                        "master_name": master.name,
                    },
                )
                results["applied"] += 1
                detail["applied"] = True

            results["details"].append(detail)

        return Response(results)


class AdminSyncRequestView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    @staticmethod
    def _expire_stale_claims(company, connection=None):
        if operating_context(company.pk).managed:
            return
        now = timezone.now()
        qs = TallySyncRequest.objects.filter(
            company=company, status="CLAIMED", claim_expires_at__lt=now
        )
        if connection is not None:
            qs = qs.filter(connection=connection)
        qs.update(
            status="FAILED",
            completed_at=now,
            error_message="Connector did not finish within the claim window.",
        )

    def get(self, request):
        from .prepared_sync import prepared_scope, requests_for

        company = admin_company(request)
        connection_id = request.query_params.get("connection")
        prepared = prepared_scope(company.pk, connection_id)
        if prepared:
            return _paginated_list_response(requests_for(prepared[0]).select_related("connection", "sync_run__snapshot")
                .order_by("-requested_at"), request, self, TallySyncRequestSerializer)
        qs = accounting(TallySyncRequest.objects.all(), company).filter(
            company=company, connection__company=company,
        ).select_related("connection", "sync_run__snapshot")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        self._expire_stale_claims(company, connection_id)
        response = _paginated_list_response(
            qs.order_by("-requested_at"), request, self, TallySyncRequestSerializer
        )
        context = operating_context(company.pk)
        if context.managed and connection_id and connection_id.isdecimal() and len(connection_id) < 19:
            connection = operational_connections(company.pk, context=context).filter(pk=connection_id).first()
            if connection:
                interval = scheduling.configured_intervals(context).get("master")
                response.data["scheduling"] = scheduling.master_diagnostics(connection, interval, timezone.now(),
                    lease=scheduling.claimed_work(connection))
                response.data["scheduling"].update(workspace=context.event_scope, connection=connection.pk)
                response.data["components"] = scheduling.component_diagnostics(connection, context, response.data["scheduling"])
                fleet_state = fleet.state_for(connection)
                if fleet_state:
                    response.data["fleet"] = fleet.status(fleet_state)
        return response

    @transaction.atomic
    def post(self, request):
        from .prepared_sync import expire_prepared_claim, prepared_scope, queue_prepared
        from .company_onboarding import active_scope, governed

        company = admin_company(request)
        if not scheduling.active_request_administrator(request.user.pk, company.pk):
            raise PermissionDenied("An active administrator must request the refresh.")
        connection_id = request.data.get("connection")
        prepared = prepared_scope(company.pk, connection_id)
        if prepared:
            expire_prepared_claim(prepared[0])
            job, created = queue_prepared(prepared[0], request.user)
            return Response(TallySyncRequestSerializer(job).data, status=201 if created else 200)
        connection = get_object_or_404(
            accounting(TallyCompanyConnection.objects.all(), company),
            pk=connection_id,
            company=company,
            is_enabled=True,
        )
        connection = accounting(TallyCompanyConnection.objects.all(), company).select_for_update(of=("self",)).get(pk=connection.pk)
        if governed(connection.pk) and not active_scope(connection):
            raise PermissionDenied("The current company needs an approved master scope before requesting a sync.")
        fleet.prevent_new(connection)
        self._expire_stale_claims(company, connection)
        active = accounting(TallySyncRequest.objects.all(), company).filter(
            connection=connection, status__in=("QUEUED", "CLAIMED")
        ).first()
        if active:
            return Response(TallySyncRequestSerializer(active).data, status=200)
        sync_request = TallySyncRequest.objects.create(
            workspace_revision=operating_context(company.pk).provenance,
            company=company,
            connection=connection,
            requested_by=request.user,
        )
        return Response(TallySyncRequestSerializer(sync_request).data, status=status.HTTP_201_CREATED)


class AdminInvoiceSyncJobView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        context = self.read_context(request, company)
        if request.query_params.get("view") == "pending":
            return self._pending_invoices(request, company, context)
        qs = accounting(TallyInvoiceSyncJob.objects.all(), company, context=context
            ).filter(company=company, connection__company=company,
            customer__in=_company_customers(company)).select_related(
            "connection", "customer", "ledger"
        ).prefetch_related("actions")
        status_filter = request.query_params.get("status")
        query = request.query_params.get("search")
        if status_filter:
            qs = qs.filter(status=status_filter)
        if query:
            qs = qs.filter(Q(invoice_number__icontains=query) | Q(customer__name__icontains=query))
        response = _paginated_list_response(
            qs.order_by("-created_at"), request, self, TallyInvoiceSyncJobSerializer
        )
        response.data["outbound_writes_enabled"] = False
        return response

    def _pending_invoices(self, request, company, context):
        from apps.orders.models import DispatchInvoiceAudit
        from .invoice_setup_verification import PREPARED
        from .optional_execution_authority import BUSINESS_APPROVED

        invoices = DispatchInvoice.objects.none()
        if context.available and context.managed and context.mode == "TALLY":
            customers = context.scope(_company_customers(company))
            orders = context.scope(Order.objects.filter(customer__in=customers)).filter(
                Q(agent__isnull=True) | Q(agent__user__brand_id=company.pk),
            )
            invoices = context.scope(DispatchInvoice.objects.filter(
                customer__in=customers, dispatch_order__in=orders, original_order__in=orders,
                dispatch_order__customer_id=F("customer_id"), tally_sync_jobs__isnull=True,
                review_status__in=("AWAITING_REVIEW", "APPROVED", "NEEDS_CORRECTION"),
            )).select_related("customer").prefetch_related(Prefetch(
                "audit_events", queryset=DispatchInvoiceAudit.objects.filter(action__in=(PREPARED, BUSINESS_APPROVED))
                .only("invoice_id", "action", "details").order_by("-pk"), to_attr="prepared_review_events",
            ))
            if query := (request.query_params.get("search") or "").strip():
                invoices = invoices.filter(Q(invoice_number__icontains=query) | Q(customer__name__icontains=query))
        return _paginated_list_response(invoices.order_by("-created_at", "-pk"), request, self,
                                        PendingTallyInvoiceSerializer)

    @transaction.atomic
    def post(self, request):
        company = admin_company(request)
        if (request.data.get("sync_intent") not in (None, "OPTIONAL")
            or request.data.get("operation") not in (None, "OPTIONAL_SALES")):
            raise ValidationError({"invoice": ["regular_sales_intent_rejected"]})
        execute = request.data.get("execute", False)
        if type(execute) is not bool:
            raise ValidationError({"execute": "Use an explicit Boolean to request an Optional send."})
        reviewed_draft = request.data.get("reviewed_draft")
        if reviewed_draft is not None and (not execute or not isinstance(reviewed_draft, str)
                                           or not fullmatch(r"[a-f0-9]{64}", reviewed_draft)):
            raise ValidationError("Refresh the invoice before approving and syncing it to Tally.")
        invoice = get_object_or_404(
            operating_context(company.pk).scope(DispatchInvoice.objects.select_for_update()),
            pk=request.data.get("invoice"),
            customer__in=_company_customers(company),
        )
        context = self._commercial_locked
        connection = operational_connections(context.brand_id, context=context).select_for_update(of=("self",)).first()
        if connection:
            fleet.prevent_new(connection)
            if execute and (message := fleet.invoice_connection_hold(connection)[1]):
                raise scheduling.WorkBlocked(message)
        if reviewed_draft is not None and invoice.review_status == "AWAITING_REVIEW" and not invoice.tally_sync_jobs.exists():
            from .optional_execution_authority import hold_send_request, ready

            if connection and not ready(invoice, connection, context):
                return Response(hold_send_request(invoice, context, request.user, reviewed_draft), status=202)
        job = prepare_invoice_sync_job(invoice, request.user, source="MANUAL", execute=execute,
                                       reviewed_draft=reviewed_draft)
        if job is None:
            raise ValidationError({"invoice": ["invoice_not_approved"]})
        if execute:
            job = queue_installed_optional_invoice(job, request.user)
        return Response(TallyInvoiceSyncJobSerializer(job).data)


class AdminInvoiceTestImportView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request, pk):
        admin_company(request)
        raise ValidationError({"detail": "Sales writes are held during Phase 0, including test imports."})


class AdminInvoiceReconcileView(AccountingAdminWriteMixin, APIView):
    subscription_recovery = True
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def _review_job(self, company, context, pk, *, locked=False):
        if not context.managed or context.mode != "TALLY":
            raise PermissionDenied("Invoice review requires the active Tally workspace.")
        jobs = accounting(TallyInvoiceSyncJob.objects.all(), company).select_related("invoice", "connection")
        if locked:
            jobs = jobs.select_for_update(of=("self", "invoice"))
        return get_object_or_404(jobs, pk=pk, company=company, connection__company=company,
                                 invoice__dataset_id=context.dataset_id, invoice_snapshot__operation="OPTIONAL_SALES",
                                 customer__in=_company_customers(company))

    def get(self, request, pk):
        company = admin_company(request)
        with commercial_operation(company.pk) as context:
            check_workspace(request, context)
            if not get_user_model().objects.filter(pk=request.user.pk, brand=company, is_active=True, role="ADMIN").exists():
                raise PermissionDenied("A current administrator of this Brand is required.")
            return Response(invoice_review_evidence(self._review_job(company, context, pk)))

    @transaction.atomic
    def post(self, request, pk):
        company = admin_company(request)
        if "decision" in request.data:
            serializer = InvoiceReviewDecisionSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            job = self._review_job(company, self._commercial_locked, pk, locked=True)
            return Response(record_invoice_review(job, request.user.pk, serializer.validated_data))
        job = get_object_or_404(
            accounting(TallyInvoiceSyncJob.objects.all(), company).select_for_update(of=("self",)).select_related("connection"),
            pk=pk,
            company=company, connection__company=company,
            customer__in=_company_customers(company), job_type="TEST_IMPORT",
        )
        if request.data.get("request_readback") is not True:
            raise ValidationError({"request_readback": "Confirm that the connector should perform a read-back-only check."})
        if managed_invoice_intent(job):
            raise ValidationError("The original rehearsal evidence remains held.")
        if job.reconciliation_only and job.status == "QUEUED":
            return Response(TallyInvoiceSyncJobSerializer(job).data)
        if job.status not in {"OPTIONAL_PENDING", "NEEDS_REVIEW", "FAILED"}:
            raise ValidationError({"detail": "Only pending or uncertain test vouchers can be reconciled."})
        previous = job.status
        job.status = "QUEUED"
        job.reconciliation_only = True
        job.error_code = ""
        job.error_message = ""
        job.save(update_fields=["status", "reconciliation_only", "error_code", "error_message", "updated_at"])
        TallyInvoiceSyncAction.objects.create(
            job=job,
            company=company,
            connection=job.connection,
            actor=request.user,
            action="RECONCILE_REQUESTED",
            previous_status=previous,
            new_status="QUEUED",
            details={"readback_only": True, "sync_intent": job.sync_intent},
        )
        return Response(TallyInvoiceSyncJobSerializer(job).data)


class AdminInvoiceSyncRetryView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request, pk):
        company = admin_company(request)
        with transaction.atomic():
            job = get_object_or_404(accounting(TallyInvoiceSyncJob.objects.all(), company).select_for_update(of=("self",)), pk=pk, company=company,
                                    connection__company=company, customer__in=_company_customers(company))
            reconcile_only = request.data.get("reconcile_only") is True
            if managed_invoice_intent(job):
                raise ValidationError("The original rehearsal evidence remains held.")
            if reconcile_only:
                if job.reconciliation_only and job.status == "QUEUED":
                    return Response(TallyInvoiceSyncJobSerializer(job).data)
                if job.status not in ("OPTIONAL_PENDING", "NEEDS_REVIEW", "FAILED"):
                    raise ValidationError("Only an uncertain or failed invoice needs a Tally read-back check.")
                job.reconciliation_only = True
            else:
                raise ValidationError("Sales write retries are held during Phase 0. Use read-back only.")
            previous = job.status
            job.status = "QUEUED"
            job.error_code = ""
            job.error_message = ""
            job.save(update_fields=["status", "error_code", "error_message", "reconciliation_only", "updated_at"])
            TallyInvoiceSyncAction.objects.create(
                job=job, company=company, connection=job.connection, actor=request.user,
                action="RECONCILE_REQUESTED",
                previous_status=previous, new_status="QUEUED",
            )
        return Response(TallyInvoiceSyncJobSerializer(job).data)


class AdminInvoiceSyncValidateView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request, pk):
        company = admin_company(request)
        job = get_object_or_404(
            accounting(TallyInvoiceSyncJob.objects.all(), company).select_related("connection"),
            pk=pk, company=company, connection__company=company,
            customer__in=_company_customers(company),
        )
        from .services import invoice_validation_errors
        missing = invoice_validation_errors(job.invoice_snapshot)
        status_value = "VALID" if not missing else "INVALID"
        TallyInvoiceSyncAction.objects.create(
            job=job,
            company=company,
            connection=job.connection,
            actor=request.user,
            action="VALIDATION_REQUESTED",
            previous_status=job.status,
            new_status=job.status,
            details={"result": status_value, "missing": missing},
        )
        return Response({
            "status": status_value,
            "missing": missing,
            "outbound_writes_enabled": False,
        })


class AdminLedgerSyncJobView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        qs = accounting(TallyLedgerSyncJob.objects.all(), company).filter(company=company, connection__company=company,
            customer__in=_company_customers(company)).select_related(
            "connection", "customer", "ledger"
        ).prefetch_related("actions")
        status_filter = request.query_params.get("status")
        query = request.query_params.get("search")
        if status_filter:
            qs = qs.filter(status=status_filter)
        if query:
            qs = qs.filter(Q(customer_name__icontains=query) | Q(gstin__icontains=query))
        response = _paginated_list_response(
            qs.order_by("-created_at"), request, self, TallyLedgerSyncJobSerializer
        )
        response.data["outbound_writes_enabled"] = False
        return response

    def post(self, request):
        company = admin_company(request)
        if request.data.get("operation", "CREATE") != "CREATE":
            raise ValidationError("Only ledger CREATE requests are supported.")
        customer = get_object_or_404(_company_customers(company), pk=request.data.get("customer"))
        connection = None
        if request.data.get("connection"):
            connection = get_object_or_404(
                accounting(TallyCompanyConnection.objects.all(), company),
                pk=request.data.get("connection"),
                company=company,
                is_enabled=True,
            )
        if request.data.get("test_import"):
            raise ValidationError({"detail": "Connector ledger writes are held during Phase 0."})
        from .services import enqueue_ledger_sync_job
        job = enqueue_ledger_sync_job(customer, request.user, connection=connection)
        if job is None:
            raise ValidationError({"detail": "No enabled Tally company connection is available."})
        return Response(TallyLedgerSyncJobSerializer(job).data, status=status.HTTP_200_OK)


class AdminLedgerSyncApproveView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    @transaction.atomic
    def post(self, request, pk):
        company = admin_company(request)
        job = get_object_or_404(
            accounting(TallyLedgerSyncJob.objects.all(), company).select_for_update(of=("self",)), pk=pk, company=company,
            connection__company=company, customer__in=_company_customers(company),
        )
        if job.status not in ("AWAITING_APPROVAL", "VALIDATION_REQUIRED"):
            raise ValidationError({"detail": "Only pending ledger jobs can be approved."})
        missing = ledger_create_job_findings(job)
        if missing:
            raise ValidationError(
                {"detail": "Resolve ledger validation errors first.", "missing": missing}
            )
        previous = job.status
        job.status = "QUEUED"
        job.error_message = ""
        job.approved_by = request.user
        job.approved_at = timezone.now()
        job.save(update_fields=[
            "status", "error_message", "approved_by", "approved_at", "updated_at",
        ])
        TallyLedgerSyncAction.objects.create(
            job=job, company=company, connection=job.connection, actor=request.user,
            action="APPROVED", previous_status=previous, new_status="QUEUED",
        )
        return Response(TallyLedgerSyncJobSerializer(job).data)


class AdminLedgerSyncRetryView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    @transaction.atomic
    def post(self, request, pk):
        company = admin_company(request)
        job = get_object_or_404(accounting(TallyLedgerSyncJob.objects.all(), company).select_for_update(of=("self",)), pk=pk, company=company, connection__company=company, customer__in=_company_customers(company))
        if job.status in ("NEEDS_REVIEW", "UNKNOWN_OUTCOME"):
            raise ValidationError("Unknown Tally outcome: reconcile the ledger before any retry.")
        if job.status == "FAILED" and job.error_code != "VALIDATION_FAILED":
            raise ValidationError("Failure may have reached Tally. Reconcile before retrying.")
        if job.status not in ("FAILED", "VALIDATION_ONLY"):
            raise ValidationError({"detail": "Only failed or validation-only jobs can be retried."})
        if not job.approved_at or not job.approved_by_id or ledger_create_job_findings(job):
            raise ValidationError("The current CREATE snapshot requires fresh approval.")
        previous = job.status
        job.status = "QUEUED"
        job.error_code = ""
        job.error_message = ""
        job.save(update_fields=["status", "error_code", "error_message", "updated_at"])
        TallyLedgerSyncAction.objects.create(
            job=job, company=company, connection=job.connection, actor=request.user,
            action="RETRY_REQUESTED", previous_status=previous, new_status="QUEUED",
        )
        return Response(TallyLedgerSyncJobSerializer(job).data)


class AdminLedgerSyncReconcileView(AccountingAdminWriteMixin, APIView):
    subscription_recovery = True
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    @transaction.atomic
    def post(self, request, pk):
        company = admin_company(request)
        job = get_object_or_404(
            accounting(TallyLedgerSyncJob.objects.all(), company).select_for_update(of=("self",)), pk=pk, company=company,
            connection__company=company, customer__in=_company_customers(company),
        )
        if job.status not in ("NEEDS_REVIEW", "UNKNOWN_OUTCOME"):
            raise ValidationError({"detail": "Only review jobs can be reconciled."})
        raise ValidationError("This outcome requires evidence tied to the original creation attempt. The ledger remains in review.")


def _assignment_input(request, company):
    agent_id = request.data.get("agent")
    group_id = request.data.get("group")
    include_nested = request.data.get("include_nested", True)
    if not agent_id or not group_id:
        raise ValidationError({"detail": "agent and group are required."})
    agent = get_object_or_404(
        Agent.objects.select_related("user"), pk=agent_id, is_active=True
    )
    group = get_object_or_404(accounting(TallyLedgerGroup.objects.all(), company), pk=group_id)
    if not _agent_can_assign_to_company(agent, company):
        raise PermissionDenied("The agent belongs to another company.")
    return agent, group, bool(include_nested)


def _assignment_rows(company):
    return accounting(TallyAgentGroupAssignment.objects.all(), company).filter(
        company=company, group__company=company, group__connection__company=company,
        agent__user__brand=company,
    ).select_related("agent__user", "group")


def _group_sync_in_progress(connection, workspace_revision):
    return TallySyncRun.objects.filter(
        company_id=connection.company_id, connection=connection, workspace_revision=workspace_revision, status="RUNNING",
    ).exclude(snapshot__reconciliation__has_key=FINANCIAL).exists()


class AdminAssignmentView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        qs = _assignment_rows(company)
        agent_id = request.query_params.get("agent")
        if agent_id:
            qs = qs.filter(agent_id=agent_id)
        return Response(TallyGroupAssignmentSerializer(qs, many=True).data)

    @transaction.atomic
    def post(self, request):
        company = admin_company(request)
        from apps.business.models import Brand
        from .customer_workflow import assignment_conflicts
        Brand.objects.select_for_update().get(pk=company.pk)
        agent, group, include_nested = _assignment_input(request, company)
        if _group_sync_in_progress(group.connection, self._commercial_locked.provenance):
            raise ValidationError("Wait for synchronization to finish before assigning groups.")
        existing = accounting(TallyAgentGroupAssignment.objects.all(), company).filter(group=group).first()
        replacing = existing.pk if existing else None
        conflicts = assignment_conflicts(company.pk, group, agent, include_nested, replacing)
        if existing and existing.agent_id != agent.pk and request.data.get("confirm_change") is not True:
            conflicts.append({"assignment": existing.pk, "agent": existing.agent_id, "group": group.pk})
        if conflicts:
            return Response({"detail": "Overlapping assignment. Resolve conflicts explicitly.", "conflicts": conflicts}, status=409)
        assignment, created = TallyAgentGroupAssignment.objects.update_or_create(
            group=group, defaults={"company": company, "agent": agent,
                "include_nested": include_nested, "created_by": request.user})
        TallyManagementAudit.objects.create(company=company, connection=group.connection,
            action="GROUP_AGENT_ASSIGNED", actor=request.user, group=group, agent=agent,
            details={"include_nested": include_nested, "created": created})
        sync_customers_from_ledgers(company.pk)
        return Response(TallyGroupAssignmentSerializer(assignment).data, status=201 if created else 200)


class AdminAssignmentDetailView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    @transaction.atomic
    def delete(self, request, pk):
        company = admin_company(request)
        from apps.business.models import Brand
        Brand.objects.select_for_update().get(pk=company.pk)
        assignment = get_object_or_404(
            accounting(TallyAgentGroupAssignment.objects.all(), company).select_related("group", "agent"),
            pk=pk,
            company=company,
        )
        TallyManagementAudit.objects.create(
            company=company,
            connection=assignment.group.connection,
            action="GROUP_AGENT_REMOVED",
            actor=request.user,
            group=assignment.group,
            agent=assignment.agent,
        )
        assignment.delete()
        sync_customers_from_ledgers(company.id)
        return Response(status=status.HTTP_204_NO_CONTENT)


class AdminAssignmentBulkView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    @transaction.atomic
    def post(self, request):
        company = admin_company(request)
        from apps.business.models import Brand
        Brand.objects.select_for_update().get(pk=company.pk)
        agent_id = request.data.get("agent")
        assignments = request.data.get("assignments")
        if not agent_id or not isinstance(assignments, list):
            raise ValidationError({"detail": "agent and assignments are required."})
        agent = get_object_or_404(
            Agent.objects.select_related("user"), pk=agent_id, is_active=True
        )
        if not _agent_can_assign_to_company(agent, company):
            raise PermissionDenied("The agent belongs to another company.")

        validated = []
        for item in assignments:
            group = get_object_or_404(
                accounting(TallyLedgerGroup.objects.all(), company),
                pk=item.get("group"),
                company=company, connection__company=company,
            )
            validated.append((group, bool(item.get("include_nested", True))))

        with transaction.atomic():
            existing = set(
                accounting(TallyAgentGroupAssignment.objects.all(), company).filter(
                    company=company, agent=agent
                ).values_list("group_id", flat=True)
            )
            wanted = {group.id for group, _ in validated}
            removed_groups = list(
                accounting(TallyAgentGroupAssignment.objects.all(), company).filter(
                    company=company, agent=agent
                ).exclude(group_id__in=wanted).select_related("group")
            )
            accounting(TallyAgentGroupAssignment.objects.all(), company).filter(
                company=company, agent=agent
            ).exclude(group_id__in=wanted).delete()
            for assignment in removed_groups:
                TallyManagementAudit.objects.create(
                    company=company,
                    connection=assignment.group.connection,
                    action="GROUP_AGENT_REMOVED",
                    actor=request.user,
                    group=assignment.group,
                    agent=agent,
                )
            from .customer_workflow import assignment_conflicts
            for group, include_nested in validated:
                if _group_sync_in_progress(group.connection, self._commercial_locked.provenance):
                    raise ValidationError("Wait for synchronization to finish.")
                conflicts = assignment_conflicts(company.pk, group, agent, include_nested)
                if conflicts:
                    raise ValidationError({"conflicts": conflicts})
                assignment, created = TallyAgentGroupAssignment.objects.update_or_create(
                    company=company,
                    agent=agent,
                    group=group,
                    defaults={
                        "include_nested": include_nested,
                        "created_by": request.user,
                    },
                )
                TallyManagementAudit.objects.create(
                    company=company,
                    connection=group.connection,
                    action="GROUP_AGENT_ASSIGNED",
                    actor=request.user,
                    group=group,
                    agent=agent,
                    details={"include_nested": include_nested, "created": created},
                )

        sync_customers_from_ledgers(company.id)
        return Response(
            TallyGroupAssignmentSerializer(
                _assignment_rows(company).filter(agent=agent), many=True
            ).data
        )


class AdminOutstandingSummaryView(FinancialReports, AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        if request.query_params.get("report") == "financial":
            return self.financial_report(request, administrator=True)
        if request.query_params.get("report") == "archive":
            return self.financial_report(request, administrator=True, archive=True)
        company = admin_company(request)
        connection = None
        connection_id = request.query_params.get("connection")
        if connection_id:
            connection = get_object_or_404(
                accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company
            )
        lines = current_outstanding(company, connection)
        snapshots = current_snapshots(company)
        attempts = financial_snapshots(company)
        if connection is not None:
            snapshots = snapshots.filter(connection=connection)
            attempts = attempts.filter(connection=connection)
        published = snapshots.order_by("-snapshot_at", "-pk").first()
        latest = attempts.select_related("sync_run").order_by("-sync_run__started_at", "-pk").first()
        freshness = getattr(settings, "TALLY_FINANCIAL_STALE_MINUTES", None)
        return Response(
            {
                **_outstanding_totals(lines),
                "availability": ("VERIFIED" if lines.exists() else "VERIFIED_EMPTY" if published
                                 and published.reconciliation.get("record_count") == 0 else "UNAVAILABLE"),
                "customer_count": lines.values("ledger_id").distinct().count(),
                "snapshots": TallySnapshotSummarySerializer(snapshots, many=True).data,
                "is_stale": published.snapshot_at < timezone.now() - timedelta(minutes=freshness)
                if published and freshness is not None else None,
                "has_current_snapshot": published is not None,
                "last_verified_as_of": published.snapshot_at if published else None,
                "latest_attempt": _financial_attempt(latest),
                "billwise_status": "UNAVAILABLE",
            }
        )


class OutstandingPagination(PageNumberPagination):
    page_size = 100
    page_size_query_param = "page_size"
    max_page_size = 500


class AdminCustomerOutstandingView(FinancialReports, AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]
    pagination_class = OutstandingPagination

    def get(self, request):
        company = admin_company(request)
        lines = current_outstanding(company)
        connection_id = request.query_params.get("connection")
        if connection_id:
            lines = lines.filter(snapshot__connection_id=connection_id)
        query = request.query_params.get("search") or request.query_params.get("q")
        if query:
            lines = lines.filter(ledger__name__icontains=query)
        if request.query_params.get("mapped") == "true":
            lines = lines.filter(ledger__customer__isnull=False)
        if request.query_params.get("mapped") == "false":
            lines = lines.filter(ledger__customer__isnull=True)
        lines = lines.order_by("-receivable_amount", "ledger__name")
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(lines, request, view=self)
        serializer = TallyOutstandingLineSerializer(page, many=True)
        return paginator.get_paginated_response(serializer.data)


def _financial_attempt(snapshot):
    if snapshot is None:
        return None
    capture = snapshot.reconciliation[FINANCIAL]
    run = snapshot.sync_run
    complete = (run.received_voucher_batches == run.expected_voucher_batches and run.received_voucher_count == run.total_voucher_count
                and snapshot.bills.count() == capture["bill_count"]
                if capture["capture_type"] == HISTORY
                else run.received_batches == run.expected_batches and run.received_ledger_count == run.total_ledger_count)
    return {**financial_attempt(snapshot),
            "transport_complete": complete,
            **({"held_count": snapshot.reconciliation.get("held_count"), "bill_count": snapshot.reconciliation.get("bill_count"),
                "held_reasons": snapshot.reconciliation.get("held_reasons", {})}
               if capture["capture_type"] == HISTORY else {})}


def _outstanding_totals(lines):
    groups = [{key: (format(value, ".2f") if isinstance(value, Decimal) else value) for key, value in group.items()}
              for group in financial_totals(lines)]
    only = groups[0] if len(groups) == 1 else {}
    return {"totals_by_currency": groups, "total_receivable": only.get("receivable"),
            "total_credit": only.get("credit"), "currency": only.get("currency")}


class AgentOutstandingView(FinancialReports, APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        if request.query_params.get("report") == "financial":
            return self.financial_report(request)
        if request.user.role == "AGENT":
            agent = getattr(request.user, "agent", None)
            if agent is None:
                raise PermissionDenied("No agent profile is linked to this account.")
            company = request.user.brand
            if company is None:
                return Response(
                    {
                        "agent": agent.id,
                        **_outstanding_totals(TallyCustomerOutstanding.objects.none()),
                        "ledger_count": 0,
                        "lines": [],
                    }
                )
            lines = agent_outstanding(agent, company)
            return Response(
                {
                    "agent": agent.id,
                    "agent_name": agent.user.username,
                    "company": company.id,
                    **_outstanding_totals(lines),
                    "ledger_count": lines.values("ledger_id").distinct().count(),
                    "lines": TallyOutstandingLineSerializer(lines, many=True).data,
                }
            )

        company = admin_company(request)
        agent_id = request.query_params.get("agent")
        if agent_id:
            agent = get_object_or_404(
                Agent.objects.select_related("user"),
                pk=agent_id,
                is_active=True,
            )
            if not _agent_can_assign_to_company(agent, company):
                raise PermissionDenied("The agent belongs to another company.")
            lines = agent_outstanding(agent, company)
            return Response(
                {
                    "agent": agent.id,
                    "agent_name": agent.user.username,
                    "company": company.id,
                    **_outstanding_totals(lines),
                    "ledger_count": lines.values("ledger_id").distinct().count(),
                    "lines": TallyOutstandingLineSerializer(lines, many=True).data,
                }
            )

        rows = []
        agents = _company_agents(company).filter(
            is_active=True,
            tally_group_assignments__in=_assignment_rows(company),
        ).select_related("user").distinct()
        for agent in agents:
            lines = agent_outstanding(agent, company)
            rows.append(
                {
                    "agent": agent.id,
                    "agent_name": agent.user.username,
                    "display_name": agent.user.display_name,
                    **_outstanding_totals(lines),
                    "ledger_count": lines.values("ledger_id").distinct().count(),
                }
            )
        rows.sort(key=lambda row: row["agent_name"])
        return Response({"company": company.id, "results": rows})


def _normalize_name(value):
    return "".join(
        character.lower()
        for character in (value or "")
        if character.isalnum()
    )


def _name_match_evidence(ledger_name, customer_name):
    ledger_norm = _normalize_name(ledger_name)
    customer_norm = _normalize_name(customer_name)
    if not ledger_norm or not customer_norm:
        return False
    if ledger_norm == customer_norm:
        return True
    shorter = min(len(ledger_norm), len(customer_norm))
    return shorter >= 6 and (
        ledger_norm in customer_norm or customer_norm in ledger_norm
    )


class CustomerMappingListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        connection_id = request.query_params.get("connection")
        connection = None
        if connection_id:
            connection = get_object_or_404(
                accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company
            )
        customer_query = request.query_params.get("customer_search")
        ledger_query = request.query_params.get("ledger_search")
        mapped = request.query_params.get("mapped")

        customers = _company_customers(company).filter(
            is_active=True
        ).select_related("agent__user")
        ledgers = accounting(TallyLedger.objects.all(), company).filter(
            company=company, is_customer=True
        ).select_related("connection", "parent_group", "customer")
        if connection is not None:
            ledgers = ledgers.filter(connection=connection)
        if customer_query:
            customers = customers.filter(name__icontains=customer_query)
        if ledger_query:
            ledgers = ledgers.filter(name__icontains=ledger_query)
        if mapped == "true":
            customers = customers.filter(tally_ledgers__connection=connection) if connection else customers.filter(tally_ledgers__isnull=False)
            ledgers = ledgers.filter(customer__isnull=False)
        elif mapped == "false":
            customers = customers.exclude(tally_ledgers__connection=connection) if connection else customers.filter(tally_ledgers__isnull=True)
            ledgers = ledgers.filter(customer__isnull=True)

        page_size = min(int(request.query_params.get("page_size", 50)), 200)
        page = max(int(request.query_params.get("page", 1)), 1)
        start = (page - 1) * page_size
        end = start + page_size
        return Response(
            {
                "customers": {
                    "count": customers.distinct().count(),
                    "results": TallyCustomerMappingSerializer(
                        customers.distinct().order_by("name")[start:end], many=True
                    ).data,
                },
                "ledgers": {
                    "count": ledgers.count(),
                    "results": TallyLedgerSerializer(
                        ledgers.order_by("name")[start:end], many=True
                    ).data,
                },
            }
        )


class CustomerMappingAutoMatchView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request):
        company = admin_company(request)
        connection = None
        connection_id = request.data.get("connection")
        if connection_id:
            connection = get_object_or_404(
                accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company
            )
        result = auto_link_ledgers(company.id, connection=connection)
        return Response(result)


class UnmatchedLedgersView(AccountingAdminWriteMixin, APIView):
    """GET /api/tally/ledgers/unmatched/
    Returns customer-type ledgers with no link, paginated, with up to 3 suggested customers.
    Permission: IsAuthenticated + IsTallyAdmin (scoped like other admin views).
    """
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        # Customer ledgers with no link (customer IS NULL and link_source is AUTO/default)
        ledgers = accounting(TallyLedger.objects.all(), company).filter(
            company=company,
            is_customer=True,
            customer__isnull=True,
        )
        query = request.query_params.get("search") or request.query_params.get("q")
        if query:
            ledgers = ledgers.filter(name__icontains=query)
        connection_id = request.query_params.get("connection")
        if connection_id:
            ledgers = ledgers.filter(
                connection_id=get_object_or_404(
                    accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company
                ).id
            )

        # Paginate. The default DRF page size is unset, which would skip the
        # suggestion loop entirely, so always give the paginator a page size.
        paginator = PageNumberPagination()
        paginator.page_size = min(
            int(request.query_params.get("page_size", 50)), 200
        )
        page = paginator.paginate_queryset(ledgers.order_by("name"), request, view=self)

        suggestions = []
        # Linking a second ledger to the same customer is rejected by the link
        # endpoint, so do not suggest those customers for review.
        linked_customer_ids = set(
            accounting(TallyLedger.objects.all(), company).filter(
                company=company, customer__isnull=False
            ).values_list("connection_id", "customer_id")
        )
        for ledger in page or []:
            customer_qs = _company_customers(company).filter(
                is_active=True, dataset_id=ledger.connection.dataset_id,
            )
            suggestions_for_ledger = []
            for customer in customer_qs:
                evidence = []
                if ledger.gstin and customer.gst and ledger.gstin.strip().upper() == customer.gst.strip().upper():
                    evidence.append("gstin")
                if _name_match_evidence(ledger.name, customer.name):
                    evidence.append("name")
                if not evidence:
                    continue
                if (ledger.connection_id, customer.id) in linked_customer_ids:
                    continue
                suggestions_for_ledger.append(
                    {"customer_id": customer.id, "customer_name": customer.name, "evidence": evidence}
                )
            suggestions_for_ledger.sort(key=lambda item: "gstin" not in item["evidence"])
            sugg = suggestions_for_ledger[:3]
            suggestions.append({
                "ledger_id": ledger.id,
                "ledger_name": ledger.name,
                "external_id": ledger.external_id,
                "suggestions": sugg,
                "mapping_status": ledger.mapping_status,
            })

        return Response({
            "count": ledgers.count(),
            "results": [
                {
                    "id": ledger.id,
                    "name": ledger.name,
                    "external_id": ledger.external_id,
                    "is_customer": ledger.is_customer,
                    "link_source": ledger.link_source,
                }
                for ledger in (page or ledgers.order_by("name"))
            ],
            "suggestions": suggestions,
        })


class LedgerLinkView(AccountingAdminWriteMixin, APIView):
    """POST /api/tally/ledgers/{id}/link/ with {customer_id}
    Sets a MANUAL link between a Tally ledger and a StockFlow customer.
    400 if the customer is already linked to another ledger in that connection.
    Permission: IsAuthenticated + IsTallyAdmin (scoped).
    """
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    @transaction.atomic
    def post(self, request, ledger_id):
        company = admin_company(request)
        from apps.business.models import Brand
        Brand.objects.select_for_update().get(pk=company.pk)
        ledger = get_object_or_404(
            accounting(TallyLedger.objects.all(), company).select_for_update(of=("self",)), pk=ledger_id, company=company, connection__company=company
        )
        customer_id = request.data.get("customer_id")
        if not customer_id:
            raise ValidationError({"detail": "customer_id is required."})
        try:
            customer = _company_customers(company).get(pk=customer_id)
        except Customer.DoesNotExist:
            raise ValidationError({"detail": "Customer not found in this company."})
        if customer.dataset_id != ledger.connection.dataset_id:
            raise ValidationError({"detail": "Customer and ledger must belong to the same dataset."})

        # Check customer is not already linked to another ledger in this connection
        if accounting(TallyLedger.objects.all(), company).filter(
            connection=ledger.connection, customer=customer
        ).exclude(pk=ledger.pk).exists():
            raise ValidationError(
                {"detail": "This customer is already linked to another ledger in this connection."}
            )

        # Check this ledger doesn't already have a MANUAL link (but AUTO is OK to overwrite)
        confirm_change = request.data.get("confirm_change") is True
        if ledger.customer_id and ledger.customer_id != customer.id and not confirm_change:
            raise ValidationError(
                {"detail": "This ledger is already mapped. Confirm the mapping change explicitly."}
            )
        old_customer = ledger.customer
        with transaction.atomic():
            ledger.customer = customer
            ledger.link_source = "MANUAL"
            ledger.mapping_method = "MANUAL"
            ledger.mapping_status = "MANUAL_LINKED"
            ledger.matched_gstin = (ledger.gstin or "").strip().upper()
            ledger.linked_by = request.user
            ledger.linked_at = timezone.now()
            ledger.save(
                update_fields=["customer", "link_source", "mapping_method", "mapping_status", "matched_gstin", "linked_by", "linked_at", "updated_at"]
            )
            TallyManagementAudit.objects.create(
                company=company,
                connection=ledger.connection,
                action="LEDGER_MAPPING_CHANGED" if old_customer else "LEDGER_LINKED",
                actor=request.user,
                ledger=ledger,
                old_customer=old_customer,
                new_customer=customer,
            )
        return Response(TallyLedgerSerializer(ledger).data)


class LedgerUnlinkView(AccountingAdminWriteMixin, APIView):
    """POST /api/tally/ledgers/{id}/unlink/
    Clears the manual or auto link on a ledger.
    Permission: IsAuthenticated + IsTallyAdmin (scoped).
    """
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    @transaction.atomic
    def post(self, request, ledger_id):
        company = admin_company(request)
        from apps.business.models import Brand
        Brand.objects.select_for_update().get(pk=company.pk)
        ledger = get_object_or_404(
            accounting(TallyLedger.objects.all(), company), pk=ledger_id, company=company
        )
        old_customer = ledger.customer
        with transaction.atomic():
            ledger.customer = None
            ledger.link_source = "AUTO"
            ledger.mapping_method = ""
            ledger.mapping_status = "UNMATCHED"
            ledger.matched_gstin = (ledger.gstin or "").strip().upper()
            ledger.linked_by = None
            ledger.linked_at = None
            ledger.save(
                update_fields=["customer", "link_source", "mapping_method", "mapping_status", "matched_gstin", "linked_by", "linked_at", "updated_at"]
            )
            TallyManagementAudit.objects.create(
                company=company,
                connection=ledger.connection,
                action="LEDGER_UNLINKED",
                actor=request.user,
                ledger=ledger,
                old_customer=old_customer,
            )
        return Response(TallyLedgerSerializer(ledger).data)


class TallyManagementAuditView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        qs = accounting(TallyManagementAudit.objects.all(), company).filter(company=company).select_related(
            "actor", "ledger", "group", "agent", "old_customer", "new_customer"
        )
        connection_id = request.query_params.get("connection")
        if connection_id:
            qs = qs.filter(connection_id=connection_id)
        return _paginated_list_response(
            qs.order_by("-created_at"), request, self, TallyManagementAuditSerializer
        )


class CustomerOutstandingView(FinancialReports, AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, customer_id):
        from .customer_workflow import authorized_customers

        if request.query_params.get("report") == "financial":
            return self.financial_report(request, customer_id=customer_id)
        if request.user.role == "ADMIN":
            company = admin_company(request)
            customers = _company_customers(company)
        elif request.user.role == "AGENT" and request.user.brand_id:
            company = request.user.brand
            customers = authorized_customers(request.user)
        else:
            raise PermissionDenied("An authorized commercial customer is required.")
        customer = get_object_or_404(customers.select_related("tally_ledger"), pk=customer_id)
        lines = current_outstanding(company).filter(customer=customer)
        line = lines.first()
        totals = _outstanding_totals(lines)
        ledger = customer.tally_ledger
        bills = bill_history(company, ledger) if ledger and ledger.customer_id == customer.pk else []
        candidates = voucher_versions(company).filter(customer=customer, party_ledger=ledger)
        versions, seen = [], set()
        for row in candidates.select_related("run").iterator():
            if row.voucher_id in seen:
                continue
            seen.add(row.voucher_id)
            evidence = voucher_observation(row)
            versions.append({key: evidence[key] for key in ("voucher_guid", "voucher_number", "voucher_date", "category",
                             "currency", "state", "customer_posting_amount", "source_voucher_amount")} |
                            {"amount": evidence["source_voucher_amount"], "as_of": row.run.source_snapshot_at})
            if len(versions) == 100:
                break
        return Response({
            "customer_id": customer.id,
            "customer_name": customer.name,
            "receivable_amount": totals["total_receivable"],
            "credit_amount": totals["total_credit"],
            "currency": totals["currency"],
            "availability": "VERIFIED" if line else "UNAVAILABLE",
            "as_of": line.snapshot.snapshot_at if line else None,
            "billwise_status": "VERIFIED" if bills else "UNAVAILABLE",
            "bills": bills or None,
            "financial_vouchers": versions,
            "lines": TallyOutstandingLineSerializer(lines, many=True).data,
        })


class CustomerListWithOutstandingView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request):
        company = admin_company(request)
        return Response(CustomerSerializer(_company_customers(company), many=True).data)


class MappingRuleListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, connection_id):
        company = admin_company(request)
        connection = get_object_or_404(operational_connections(company.pk, context=self.read_context(request, company)),
                                       pk=connection_id)
        rules = accounting(TallyMappingRule.objects.all(), company).filter(connection=connection).select_related(
            "ledger", "inventory_group", "stock_master"
        )
        return Response({"rules": TallyMappingRuleSerializer(
            rules, many=True, context={"connection": connection}
        ).data})


class MappingRuleDetailView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, connection_id, rule_id):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        rule = get_object_or_404(
            accounting(TallyMappingRule.objects.all(), company).select_related("ledger", "inventory_group", "stock_master"),
            id=rule_id, connection=connection,
        )
        return Response(TallyMappingRuleSerializer(rule, context={"connection": connection}).data)

    def patch(self, request, connection_id, rule_id):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        rule = get_object_or_404(accounting(TallyMappingRule.objects.all(), company), id=rule_id, connection=connection)
        before = {"rule_name": rule.rule_name, "action": rule.action, "match_condition": rule.match_condition}
        serializer = TallyMappingRuleSerializer(
            rule, data=request.data, partial=True, context={"connection": connection}
        )
        serializer.is_valid(raise_exception=True)
        rule = serializer.save()
        TallyManagementAudit.objects.create(
            company=company, connection=connection, actor=request.user,
            action="MAPPING_RULE_UPDATED",
            details={"rule_id": rule.pk, "before": before, "after": serializer.data},
        )
        return Response(serializer.data)

    def delete(self, request, connection_id, rule_id):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        rule = get_object_or_404(accounting(TallyMappingRule.objects.all(), company), id=rule_id, connection=connection)
        TallyManagementAudit.objects.create(
            company=company, connection=connection, actor=request.user,
            action="MAPPING_RULE_DELETED",
            details={"rule_id": rule.pk, "rule_name": rule.rule_name},
        )
        rule.delete()
        return Response({"deleted": True})


class MappingRuleCreateView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request, connection_id):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        serializer = TallyMappingRuleSerializer(data=request.data, context={"connection": connection})
        serializer.is_valid(raise_exception=True)
        rule = serializer.save(company=company, connection=connection)
        TallyManagementAudit.objects.create(
            company=company, connection=connection, actor=request.user,
            action="MAPPING_RULE_CREATED",
            details={"rule_id": rule.pk, "rule_name": rule.rule_name, "rule": serializer.data},
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class TaxLedgerRuleListView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, connection_id):
        from apps.tally.models import TallyTaxLedgerRule
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        rules = accounting(TallyTaxLedgerRule.objects.all(), company).filter(connection=connection).select_related("ledger")
        return Response({"rules": TallyTaxLedgerRuleSerializer(
            rules, many=True, context={"connection": connection}
        ).data})


class TaxLedgerRuleDetailView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, connection_id, rule_id):
        from apps.tally.models import TallyTaxLedgerRule
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        rule = get_object_or_404(accounting(TallyTaxLedgerRule.objects.all(), company).select_related("ledger"), id=rule_id, connection=connection)
        return Response(TallyTaxLedgerRuleSerializer(rule, context={"connection": connection}).data)

    def patch(self, request, connection_id, rule_id):
        from apps.tally.models import TallyTaxLedgerRule
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        rule = get_object_or_404(accounting(TallyTaxLedgerRule.objects.all(), company), id=rule_id, connection=connection)
        before = {"rule_name": rule.rule_name, "tax_kind": rule.tax_kind, "ledger_id": rule.ledger_id}
        serializer = TallyTaxLedgerRuleSerializer(
            rule, data=request.data, partial=True, context={"connection": connection}
        )
        serializer.is_valid(raise_exception=True)
        rule = serializer.save()
        TallyManagementAudit.objects.create(
            company=company, connection=connection, actor=request.user,
            action="TAX_LEDGER_RULE_UPDATED",
            details={"rule_id": rule.pk, "before": before, "after": serializer.data},
        )
        return Response(serializer.data)

    def delete(self, request, connection_id, rule_id):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        rule = get_object_or_404(accounting(TallyTaxLedgerRule.objects.all(), company), id=rule_id, connection=connection)
        TallyManagementAudit.objects.create(
            company=company, connection=connection, actor=request.user,
            action="TAX_LEDGER_RULE_DELETED",
            details={"rule_id": rule.pk, "rule_name": rule.rule_name, "ledger_id": rule.ledger_id},
        )
        rule.delete()
        return Response({"deleted": True})


class TaxLedgerRuleCreateView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request, connection_id):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        serializer = TallyTaxLedgerRuleSerializer(data=request.data, context={"connection": connection})
        serializer.is_valid(raise_exception=True)
        rule = serializer.save(company=company, connection=connection)
        TallyManagementAudit.objects.create(
            company=company, connection=connection, actor=request.user,
            action="TAX_LEDGER_RULE_CREATED",
            ledger=rule.ledger,
            details={"rule_id": rule.pk, "rule_name": rule.rule_name, "rule": serializer.data},
        )
        return Response(serializer.data, status=status.HTTP_201_CREATED)


class RuleResolverPreviewView(AccountingAdminWriteMixin, APIView):
    """GET /api/tally/connections/<id>/rule-resolver-preview/
    Returns diagnostic info without applying rules.
    """
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, connection_id):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        
        invoice_id = request.query_params.get("invoice")
        if invoice_id:
            from apps.orders.models import DispatchInvoice
            invoice = get_object_or_404(
                operating_context(company.pk).scope(DispatchInvoice.objects.all()),
                pk=invoice_id, dispatch_order__customer__company=company, dataset_id=connection.dataset_id,
            )
            result = resolve_mapping_rules(invoice, connection)
        else:
            result = {
                "snapshot": {},
                "matched_rules": [],
                "diagnostics": [{
                    "code": "no_invoice_provided",
                    "message": "Provide invoice ID to get resolution preview.",
                    "severity": "warning",
                    "action": "Add ?invoice=<id> to preview rules.",
                    "invoice_blocking": False,
                }]
            }
        
        return Response(result)


class OptionalVoucherPolicyView(AccountingAdminWriteMixin, APIView):
    """GET/PATCH /api/tally/connections/<id>/optional-voucher-policy/
    Retrieve or update the optional voucher configuration for a connection.
    """
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, connection_id):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        config = connection.accounting_config or {}
        return Response({
            "optional_voucher_enabled": config.get("optional_voucher_enabled", False),
            "optional_voucher_type_id": config.get("optional_voucher_type_id"),
            "optional_voucher_name": config.get("optional_voucher_name", ""),
            "settings": config.get("optional_voucher_settings", {}),
        })

    def patch(self, request, connection_id):
        company = admin_company(request)
        connection = get_object_or_404(accounting(TallyCompanyConnection.objects.all(), company), pk=connection_id, company=company)
        data = request.data
        config = dict(connection.accounting_config or {})
        enabled = data.get("optional_voucher_enabled", config.get("optional_voucher_enabled", False))
        if not isinstance(enabled, bool):
            raise ValidationError({"optional_voucher_enabled": "Expected true or false."})
        if enabled:
            if not test_company_allowlisted(connection):
                raise ValidationError({"detail": "Optional voucher policy is test-company-only and requires an allowlisted connector."})
            voucher_id = data.get("optional_voucher_type_id", config.get("optional_voucher_type_id"))
            voucher = accounting(TallyVoucherType.objects.all(), company).filter(
                pk=voucher_id, connection=connection, company=company
            ).first() if voucher_id else None
            if voucher is None:
                raise ValidationError({"optional_voucher_type_id": "Select an imported voucher type ID."})
            if voucher.is_inventory_voucher is not True:
                raise ValidationError({"optional_voucher_type_id": "The selected voucher's inventory capability is unverified or false."})
            config["optional_voucher_type_id"] = voucher.pk
            config["optional_voucher_name"] = voucher.name
        config["optional_voucher_enabled"] = enabled
        if connection.dataset_id is not None:
            config["sync_intent"] = "OPTIONAL"
            if not enabled:
                config["invoice_approval_policy"] = "MANUAL"
                connection.auto_invoice_sync_enabled = False
        if "optional_voucher_settings" in data:
            if not isinstance(data["optional_voucher_settings"], dict):
                raise ValidationError({"optional_voucher_settings": "Expected an object."})
            config["optional_voucher_settings"] = data["optional_voucher_settings"]
        
        connection.accounting_config = config
        connection.save(update_fields=["accounting_config", "auto_invoice_sync_enabled", "updated_at"])
        TallyManagementAudit.objects.create(
            company=company,
            connection=connection,
            actor=request.user,
            action="ACCOUNTING_CONFIG_UPDATED",
            details=config,
        )
        return Response(self.get(request, connection_id).data)
