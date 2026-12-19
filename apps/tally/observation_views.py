from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.business.commercial_views import CommercialWriteMixin, check_workspace
from apps.business.datasets import commercial_operation, operating_context

from .authentication import TallyApiKeyAuthentication, TallyObservationAuthentication, TallyWorkspaceAuthentication
from .company_observations import consume_challenge, issue_challenge, next_challenge
from .permissions import IsTallyAdmin, IsTallyAgent, IsTallyConnector, admin_company
from .models import TallyAgent, TallyCompanyConnection, TallyLedger
from .scheduling import configured_intervals
from . import fleet


class IssueCompanyIdentityChallengeView(CommercialWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def commercial_brand(self, request):
        return admin_company(request).pk

    def post(self, request, connection_id):
        challenge = issue_challenge(company=admin_company(request), connection_id=connection_id, actor=request.user)
        return Response({"challenge_id": challenge.pk, "expires_at": challenge.expires_at}, status=201)


class IdentityChallengeResponse(serializers.Serializer):
    observed_guid = serializers.UUIDField()
    observed_company = serializers.CharField(max_length=255)
    payload_sha256 = serializers.RegexField(r"\A[0-9a-f]{64}\Z")


class ConnectorIdentityChallengeView(APIView):
    authentication_classes = [TallyObservationAuthentication]
    permission_classes = [IsTallyAgent]

    def get(self, request):
        agent = request.auth
        if not agent.is_preparation_only and fleet.monitor_exists(agent.company.pk):
            with commercial_operation(agent.company.pk) as context:
                check_workspace(request, context)
                state, owner = fleet.connector_access(request)
                fleet.require_window(state, owner, request)
                pending = next_challenge(agent)
                if pending:
                    state.installations[owner]["window"]["identity"] = str(pending.pk)
                    state.save(update_fields=["installations"])
                return self._result(pending)
        pending = next_challenge(request.auth)
        return self._result(pending)

    @staticmethod
    def _result(pending):
        return Response({"challenge": None if pending is None else {
            "id": pending.pk,
            "company_selector": pending.company_selector,
        }})

    def post(self, request, challenge_id):
        serializer = IdentityChallengeResponse(data=request.data)
        serializer.is_valid(raise_exception=True)
        agent = request.auth
        if not agent.is_preparation_only and fleet.monitor_exists(agent.company.pk):
            with commercial_operation(agent.company.pk) as context:
                check_workspace(request, context)
                state, owner = fleet.connector_access(request)
                fleet.require_window(state, owner, request, admitted=True)
                if state.installations[owner]["window"].get("identity") != str(challenge_id):
                    raise serializers.ValidationError("This installation did not admit the identity observation.")
                evidence = consume_challenge(agent, challenge_id, **serializer.validated_data)
                return Response({"challenge_id": challenge_id, "decision": evidence.decision}, status=201)
        evidence = consume_challenge(request.auth, challenge_id, **serializer.validated_data)
        return Response({"challenge_id": challenge_id, "decision": evidence.decision}, status=201)


class ConnectorWorkspaceView(APIView):
    authentication_classes = [TallyWorkspaceAuthentication, TallyApiKeyAuthentication]
    permission_classes = [IsTallyConnector]

    def get(self, request):
        context = operating_context(request.auth.company.pk)
        body = context.metadata()
        if isinstance(request.auth, TallyAgent):
            body["business"] = request.auth.company.name
            body["connector_id"] = str(request.auth.identifier)
            body["company_guid"] = str(request.auth.connection.dataset_observed_guid or "")
            body["company_name"] = request.auth.connection.name
            if request.auth.connection.successor_review_id:
                from .source_reviews import qualified_successor

                body["successor"] = qualified_successor(request.auth.connection.successor_review)
            body["preparation_only"] = request.auth.is_preparation_only
            body["operational_company"] = context.available and request.auth.connection.dataset_id == context.dataset_id
            if not request.auth.is_preparation_only:
                body["poll_intervals"] = {operation: seconds for operation, seconds in configured_intervals(context).items()
                                          if operation in ("ledger_poll", "invoice_poll")}
        if request.query_params.get("sync_status") == "true" and isinstance(request.auth, TallyAgent):
            from .financial_capture import _registered_connector
            from .operating_scope import require_operational_connection
            from .scheduling import claimed_work, master_diagnostics, synchronization_status

            with commercial_operation(context.brand_id) as locked:
                check_workspace(request, locked)
                connection = require_operational_connection(request.auth.connection)
                _registered_connector(connection, request.auth)
                fleet.connector_access(request)
                master = master_diagnostics(connection, None, timezone.now(), lease=claimed_work(connection))
                return Response({**locked.metadata(), "synchronization_status": synchronization_status(connection, master),
                                 "sync_summary": {
                                     "ledger_count": TallyLedger.objects.filter(connection=connection, company_id=context.brand_id).count(),
                                     "last_sync": master["last_verified_success"],
                                     "request_state": master["request_state"],
                                 }},
                                headers={"Cache-Control": "private, no-store"})
        if fleet.monitor_exists(context.brand_id):
            body["managed_fleet"] = True
            state = fleet.state_for(request.auth.connection) if isinstance(request.auth, TallyAgent) else None
            body["fleet_pause"] = state.pause.get("id") if state else None
            from .company_onboarding import governed

            durable = bool(state and governed(state.connection_id))
            if state and (durable or getattr(settings, "TALLY_ACTUAL_MASTER_BASELINE", None)):
                from .master_sync import PARTIAL_ACTUAL, require_actual

                try:
                    approval = require_actual(request.auth.connection, request.auth)
                except APIException:
                    pass
                else:
                    body["approved_xml_master"] = True
                    body["master_profile"] = approval.get("profile", "TALLY_XML_FULL_V1")
                    from .services import installed_optional_profile, installed_optional_requests, installed_optional_runtime
                    from .invoice_setup_verification import pending, verification_runtime

                    optional = installed_optional_profile(request.auth.connection)
                    optional_installation = optional.get("installation") if optional else None
                    if (optional_installation and optional_installation in state.installations
                            and optional_installation == request.headers.get("X-Tally-Installation")
                            and optional.get("job_id") and optional.get("approval_sha256")
                            and optional.get("data_directory") and optional.get("provider_version")):
                        _, owner = fleet.connector_access(request)
                        body["installed_optional_sales"] = owner == optional_installation
                    read_runtime = verification_runtime(request.auth.connection)
                    if read_runtime and read_runtime["installation"] == request.headers.get("X-Tally-Installation"):
                        _, owner = fleet.connector_access(request)
                        body["invoice_setup_check_requested"] = pending(state, owner)
                        body["invoice_setup_check_waiting"] = pending(state, owner, include_busy=True)
                    invoice_runtime = installed_optional_runtime(request.auth.connection)
                    contract = request.headers.get("X-Tally-Optional-Contract")
                    if (invoice_runtime and invoice_runtime["installation"] == request.headers.get("X-Tally-Installation")
                            and (not invoice_runtime.get("controlled_review") or contract in {"1", "2", "3"})):
                        _, owner = fleet.connector_access(request)
                        if owner == invoice_runtime["installation"]:
                            from .installed_regularization import SLOT as REGULARIZATION_SLOT, due_jobs
                            body["installed_optional_sales"] = True
                            pending = installed_optional_requests(
                                request.auth.connection, state.workspace_revision, contract=contract,
                            ).filter(status__in=("QUEUED", "CLAIMED", "PROCESSING"))
                            from .optional_execution_authority import releasable_send_requests

                            body["installed_optional_requested"] = not state.pause and (
                                pending.exists() or contract in {"2", "3"} and releasable_send_requests(
                                    request.auth.connection, context, contract=contract,
                                ).exists()
                            )
                            body["installed_optional_observation_requested"] = (
                                not invoice_runtime.get("controlled_review") and not state.pause
                                and not any(item.get("window") for item in state.installations.values())
                                and due_jobs(state, owner, invoice_runtime).exists()
                            )
                            own_window = state.installations[owner].get("window") or {}
                            body["interrupted_optional_observation"] = not state.pause and bool(
                                own_window.get(REGULARIZATION_SLOT)
                            )
                    runtime = approval.get("manual_customer_refresh")
                    if (body["master_profile"] in PARTIAL_ACTUAL and isinstance(runtime, dict)
                            and (durable or getattr(settings, "TALLY_ACTUAL_HTTPS_HOST", "")) and not state.pause
                            and runtime.get("installation") and runtime["installation"] == request.headers.get("X-Tally-Installation")
                            and runtime.get("data_directory") and runtime.get("provider_version")):
                        from .scheduling import claimed_work, master_diagnostics, request_rows

                        _, owner = fleet.connector_access(request)
                        if owner == runtime["installation"]:
                            evidence = {key: runtime[key] for key in ("data_directory", "provider_version")}
                            if durable or type(runtime.get("desktop_requested_by")) is int:
                                body["manual_desktop_refresh"] = evidence
                            now = timezone.now()
                            TallyCompanyConnection.objects.filter(pk=state.connection_id).filter(
                                Q(connector_last_seen_at__isnull=True)
                                | Q(connector_last_seen_at__lt=now - timedelta(seconds=30)),
                            ).update(connector_last_seen_at=now)
                            if request_rows(state.connection).filter(
                                Q(scheduling__origin="manual") | ~Q(scheduling__has_key="origin"), status="QUEUED",
                            ).exists():
                                body["queued_customer_refresh"] = evidence
                            elif (body["operational_company"] and
                                  (interval := configured_intervals(context).get("master")) is not None and
                                  not claimed_work(state.connection)):
                                schedule = master_diagnostics(
                                    state.connection, interval, now, include_checkpoints=False,
                                )
                                if schedule["next_due_at"] is not None and schedule["next_due_at"] <= now:
                                    body["scheduled_master_refresh_due"] = True
        return Response(body)
