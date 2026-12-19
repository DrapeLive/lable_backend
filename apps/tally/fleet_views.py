from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.business.datasets import commercial_operation

from . import company_onboarding, fleet, ledger_outstandings
from .authentication import TallyAgentAuthentication
from .models import TallyAgent, TallyCompanyConnection, TallyFleetState
from .operating_scope import AccountingAdminWriteMixin, AccountingConnectorWriteMixin, operational_connections
from .permissions import IsTallyAdmin, IsTallyAgent, admin_company
from .scheduling import WorkBlocked, active_request_administrator


class AdminFleetView(AccountingAdminWriteMixin, APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def commercial_write(self, request):
        return True

    def post(self, request, pk):
        company = admin_company(request)
        actor = request.user
        if not active_request_administrator(actor.pk, company.pk):
            raise PermissionDenied("An active administrator of this Brand is required.")
        connection = operational_connections(company.pk).filter(pk=pk).first()
        if not connection or not connection.dataset_id or not connection.dataset_observed_guid:
            raise NotFound("The verified current Tally connection is unavailable.")
        governed = company_onboarding.governed(connection.pk)
        if not governed:
            fleet.require_synthetic()
        state = fleet.state_for(connection)
        action = request.data.get("action")
        if governed and action in ("initialize", "invite", "approve_replacement"):
            raise PermissionDenied("Use the reviewed company enrollment to change this fleet.")
        if action == "initialize":
            if state:
                return Response(fleet.status(state))
            if request.data.get("isolated_fixture") is not True:
                raise ValidationError("Explicit synthetic installation isolation evidence is required.")
            auth = TallyAgent.objects.filter(connection=connection, is_active=True,
                revoked_at__isnull=True, is_preparation_only=False).exclude(token_hash="").first()
            if not auth:
                raise ValidationError("Register the exact company first.")
            scope = fleet.scope_for(connection, auth)
            state = TallyFleetState.objects.create(connection=connection, workspace_revision=scope["revision"], scope=scope)
            fleet.audit(state, "FLEET_INITIALIZED", actor, isolated_fixture=True)
        elif not state:
            raise NotFound("The current generation has no fleet inventory.")
        elif action == "invite":
            return Response(fleet.enrollment(state, actor), status=201, headers={"Cache-Control": "private, no-store"})
        elif action == "pause":
            return Response(fleet.open_pause(state, actor, request.data.get("purpose")))
        elif action == "resume":
            if not state.pause or request.data.get("pause") != state.pause["id"] or not fleet.current_credential(state):
                raise WorkBlocked("Choose the exact current pause.")
            fleet.audit(state, "FLEET_RESUMED", actor, evidence=state.pause)
            state.pause = {}
            state.save(update_fields=["pause"])
        elif action == "recover_unstarted":
            return Response(fleet.recover_unstarted(state, actor, request.data), headers={"Cache-Control": "private, no-store"})
        elif action == "approve_replacement":
            return Response(fleet.approve_replacement(state, actor, request.data.get("pause")),
                            headers={"Cache-Control": "private, no-store"})
        elif action != "status":
            raise ValidationError("Unknown administrator fleet action.")
        return Response(fleet.status(state))


class ConnectorFleetView(AccountingConnectorWriteMixin, APIView):
    authentication_classes = [TallyAgentAuthentication]
    permission_classes = [IsTallyAgent]
    fleet_exempt = True

    def commercial_scope(self, request):
        if request.data.get("action") in (ledger_outstandings.PLAN, ledger_outstandings.SUBMIT):
            return commercial_operation(self.commercial_brand(request), lane="accounting")
        return super().commercial_scope(request)

    def post(self, request):
        connection = operational_connections(request.auth.company.pk).filter(pk=request.auth.connection_id).first()
        governed = bool(connection and company_onboarding.governed(connection.pk))
        if not governed:
            fleet.require_synthetic()
        state = fleet.state_for(connection) if connection else None
        if not state:
            raise NotFound("This connection has no active fleet inventory.")
        from .invoice_setup_verification import ACTIONS, SLOT, connector_action
        from .optional_execution_authority import ACTIONS as OPTIONAL_ACTIONS, refresh_queued
        from . import routine_financial

        action = request.data.get("action")
        if action in (ledger_outstandings.PLAN, ledger_outstandings.SUBMIT):
            state = TallyFleetState.objects.select_for_update().get(pk=state.pk)
        if governed and (not isinstance(action, str) or action not in ACTIONS | OPTIONAL_ACTIONS | routine_financial.LIVE_ACTIONS | {
            "status", "open", "close", "ack", "recover_published", "actual_master_scope",
            "start_master", "recover_actual_master", "queue_actual_master",
        }):
            raise PermissionDenied("This onboarding approval covers verified reads and fleet handoff.")
        if action == "enroll":
            if getattr(request, "tally_paired_installation", False):
                raise PermissionDenied("This installation cannot enroll another device.")
            return Response({**fleet.enroll(state, request.auth, request.data), "company_guid": state.scope["company_guid"]},
                            status=201, headers={"Cache-Control": "private, no-store"})
        owner = fleet.authenticate(state, request.auth, request)
        if governed and action in ("open", "actual_master_scope", "start_master", "queue_actual_master"):
            approved = company_onboarding.active_scope(connection)
            if not approved or approved["manual_customer_refresh"]["installation"] != owner:
                raise PermissionDenied("The current company approval does not authorize new provider work.")
        from . import installed_regularization
        from . import ledger_voucher_sync

        window = state.installations[owner].get("window", {})
        if installed_regularization.SLOT in window and action not in (
            "status", "close", "ack", installed_regularization.REPORT,
        ):
            raise WorkBlocked("The original read-only invoice window must close first.")
        if isinstance(action, str) and action in ACTIONS:
            return Response(connector_action(state, owner, request), headers={"Cache-Control": "private, no-store"})
        if isinstance(action, str) and action in installed_regularization.ACTIONS:
            return Response(installed_regularization.connector_action(state, owner, request),
                            headers={"Cache-Control": "private, no-store"})
        if isinstance(action, str) and action in ledger_voucher_sync.ACTIONS:
            return Response(ledger_voucher_sync.connector_action(state, owner, request),
                            headers={"Cache-Control": "private, no-store"})
        if isinstance(action, str) and action in routine_financial.LIVE_ACTIONS:
            return Response(routine_financial.connector_action(state, owner, request),
                            headers={"Cache-Control": "private, no-store"})
        if action == "queue_actual_master":
            from .master_sync import PARTIAL_ACTUAL, require_actual
            from .scheduling import active_provider_work, claimed_work, request_rows

            if not governed and not getattr(request, "tally_hosted_desktop_sync", False):
                raise PermissionDenied("Desktop Sync Now is unavailable on this service.")
            approved = require_actual(connection, request.auth)
            runtime = approved.get("manual_customer_refresh") or {}
            actor_id = runtime.get("desktop_requested_by")
            if governed:
                actor_id = company_onboarding.requesting_admin(approved)
            if (approved.get("profile") not in PARTIAL_ACTUAL or runtime.get("installation") != owner
                    or not runtime.get("data_directory") or not runtime.get("provider_version")
                    or type(actor_id) is not int or not active_request_administrator(actor_id, connection.company_id)):
                raise PermissionDenied("This installation is not approved to request a master refresh.")
            TallyCompanyConnection.objects.select_for_update(of=("self",)).get(pk=connection.pk)
            fleet.prevent_new(connection)
            if claimed_work(connection) or active_provider_work(connection):
                raise WorkBlocked("Resolve the current provider work before starting a master refresh.")
            rows = request_rows(connection)
            row = rows.filter(status="QUEUED").order_by("requested_at", "pk").first()
            if not row:
                row = rows.create(company_id=connection.company_id, connection=connection,
                                  workspace_revision=state.workspace_revision, requested_by_id=actor_id,
                                  scheduling={"origin": "manual", "requested_installation": owner})
            return Response({"request": row.pk}, headers={"Cache-Control": "private, no-store"})
        if action == "status":
            from .financial_baseline_review import routine_authority
            from .models import TallyInvoiceSyncJob
            from .services import installed_optional_profile, installed_optional_runtime
            from .invoice_setup_verification import verification_runtime

            result = {**fleet.status(state), "publication_recovery_available": bool(fleet.published_window(state, owner))}
            if governed:
                active = company_onboarding.active_scope(connection)
                if active and active["manual_customer_refresh"]["installation"] == owner:
                    key = routine_financial.registered_key(state, owner, active)
                    grant = routine_authority(connection, active)
                    result["financial_verifier_key"] = key
                    result["financial_verifier"] = (
                        ("authorized" if routine_financial._checkpoint(connection, active) else "baseline_required")
                        if key and grant and key == grant.details["verifier_public_key"]
                        else "review_pending" if key else "registration_required")
            profile = installed_optional_profile(connection) or {}
            window = state.installations[owner].get("window")
            if governed and window and set(window) == {"id", "opened_at"}:
                approved = company_onboarding.active_scope(connection) or {}
                runtime_scope = approved.get("manual_customer_refresh") or {}
                if runtime_scope.get("installation") == owner:
                    result["unassigned_provider_window"] = {"window": window["id"],
                        **{key: runtime_scope[key] for key in ("data_directory", "provider_version")}}
            runtime = installed_optional_runtime(connection)
            check_runtime = verification_runtime(connection)
            if check_runtime and check_runtime["installation"] == owner and window and window.get(SLOT):
                result["unclosed_invoice_setup_window"] = {"window": window["id"],
                    **{key: check_runtime[key] for key in ("data_directory", "provider_version")}}
            if runtime and runtime["installation"] == owner and window and window.get(installed_regularization.SLOT):
                result["unclosed_optional_regularization_window"] = {"window": window["id"],
                    **{key: runtime[key] for key in ("data_directory", "provider_version")}}
            if (not state.pause and window and (runtime or profile).get("installation") == owner
                    and (job_id := window.get("optional_invoice")) and (runtime or job_id == profile.get("job_id"))
                    and TallyInvoiceSyncJob.objects.filter(pk=job_id, connection=connection, status="CLAIMED").exists()):
                result["unstarted_optional_window"] = window["id"]
            return Response(result)
        if action == "actual_master_scope":
            from .master_sync import require_actual

            fleet.require_window(state, owner, request)
            approved = require_actual(connection, request.auth)
            return Response({key: approved[key] for key in ("endpoint", "company", "company_guid")},
                            headers={"Cache-Control": "private, no-store"})
        if action == "start_master":
            return Response(fleet.start_master(state, owner, request))
        if action == "recover_master_capture":
            return Response(fleet.recover_master_capture(state, owner, request))
        if action == "recover_actual_master":
            return Response(fleet.recover_master_capture(state, owner, request, actual=True))
        if action == "recover_accounting_capture":
            return Response(fleet.recover_master_capture(state, owner, request, accounting=True))
        if action in {"claim_optional_invoice", "recheck_optional_invoice", "report_optional_invoice",
                      "recover_optional_readback"}:
            from .invoice_rehearsal import (
                claim_installed_optional_readback, claim_optional_invoice, recheck_optional_invoice, report_optional_invoice,
            )
            from .master_sync import require_actual
            from .scheduling import claimed_work
            from .services import installed_optional_profile, installed_optional_requests, installed_optional_runtime

            profile = installed_optional_profile(connection)
            runtime = installed_optional_runtime(connection)
            contract = request.headers.get("X-Tally-Optional-Contract")
            if runtime and runtime.get("controlled_review") and contract not in {"1", "2", "3"}:
                raise PermissionDenied("Update the Windows connector to use the reviewed Optional invoice contract.")
            target = runtime or profile or {}
            job_id = profile.get("job_id") if profile else None
            if (not (runtime or type(job_id) is int and job_id > 0) or not target.get("data_directory")
                    or not target.get("provider_version") or target.get("installation") != owner):
                if action == "claim_optional_invoice":
                    return Response({"claim": None}, headers={"Cache-Control": "private, no-store"})
                raise PermissionDenied("The isolated invoice approval does not authorize this installation.")
            approved = require_actual(connection, request.auth)
            proof = request.data.get("proof")
            fleet.require_window(state, owner, request, admitted=action == "report_optional_invoice"
                                 or action == "recover_optional_readback" and proof is not None)
            entry = state.installations[owner]
            window = entry["window"]
            installed = {"installation": owner, "window": window["id"],
                         "data_directory": target["data_directory"], "provider_version": target["provider_version"]}
            if action == "recover_optional_readback":
                recovery_job = request.data.get("job")
                if type(recovery_job) is not int or not 0 < recovery_job < 2**63 or (not runtime and recovery_job != job_id):
                    raise ValidationError("Choose the original held Optional invoice.")
                if proof is not None:
                    if not isinstance(proof, dict) or not window.get("readback_only") or window.get("optional_invoice") != recovery_job:
                        raise PermissionDenied("This window did not admit the original invoice readback.")
                    job = report_optional_invoice(job_id=recovery_job, connector=request.auth, report=proof,
                                                  installed=installed, recovering=True)
                    return Response({"status": job.status})
                if (window.get("master_request") or window.get("optional_invoice") or window.get(SLOT) or claimed_work(connection)
                        or any(item.get("window") for key, item in state.installations.items() if key != owner)):
                    raise WorkBlocked("The original readback requires an idle provider and a new window.")
                claim = claim_installed_optional_readback(job_id=recovery_job, connector=request.auth, installed=installed)
                window.update(optional_invoice=recovery_job, readback_only=True)
                state.save(update_fields=["installations"])
                return Response({"claim": claim, "endpoint": approved["endpoint"], "data_directory": target["data_directory"],
                                 "provider_version": target["provider_version"]}, headers={"Cache-Control": "private, no-store"})
            if window.get("readback_only"):
                raise PermissionDenied("The provider window only authorizes readback of the original invoice.")
            if runtime:
                job_id = window.get("optional_invoice")
                if job_id is None and action == "claim_optional_invoice":
                    jobs = installed_optional_requests(connection, state.workspace_revision, contract=contract).filter(
                        status="QUEUED", attempt_count=0)
                    job_id = jobs.order_by("test_import_confirmed_at", "pk").values_list("pk", flat=True).first()
                    if (job_id is None and contract in {"2", "3"} and not window.get(SLOT) and not claimed_work(connection)
                            and not any(item.get("window") for key, item in state.installations.items() if key != owner)):
                        from .optional_execution_authority import release_send_request

                        released = release_send_request(connection, self._commercial_locked, contract=contract)
                        job_id = released.pk if released else None
                    if job_id is None:
                        return Response({"claim": None}, headers={"Cache-Control": "private, no-store"})
                if job_id is None:
                    raise PermissionDenied("This provider window did not admit an Optional Sales job.")
            if action == "claim_optional_invoice":
                from .models import TallyInvoiceSyncJob

                if (window.get(SLOT) or claimed_work(connection)
                        or any(item.get("window") for key, item in state.installations.items() if key != owner)):
                    raise WorkBlocked("The invoice requires an idle provider with no other admitted work.")

                original_window = entry["window"].get("optional_invoice") == job_id
                expected_status, expected_attempts = ("CLAIMED", 1) if original_window else (
                    "QUEUED" if runtime else "VALIDATION_ONLY", 0,
                )
                if not TallyInvoiceSyncJob.objects.filter(pk=job_id, connection=connection,
                        status=expected_status, attempt_count=expected_attempts).exists():
                    if original_window and TallyInvoiceSyncJob.objects.filter(
                            pk=job_id, connection=connection, status__in=("PROCESSING", "NEEDS_REVIEW")).exists():
                        raise WorkBlocked("The original invoice attempt requires recovery.")
                    return Response({"claim": None}, headers={"Cache-Control": "private, no-store"})
                if runtime and not original_window:
                    from apps.business.datasets import operating_context

                    TallyCompanyConnection.objects.select_for_update(of=("self",)).get(pk=connection.pk)
                    queued = TallyInvoiceSyncJob.objects.select_for_update(of=("self",)).get(pk=job_id)
                    if queued.invoice_snapshot.get("operation_profile"):
                        try:
                            verified = refresh_queued(queued, connection, operating_context(connection.company_id))
                        except (PermissionDenied, ValidationError) as error:
                            queued.status, queued.error_code = "NEEDS_REVIEW", "OPTIONAL_VERIFICATION_REQUIRED"
                            queued.error_message = str(error.detail[0] if isinstance(error.detail, list) else error.detail)
                            queued.save(update_fields=["status", "error_code", "error_message", "updated_at"])
                            verified = False
                        if not verified:
                            return Response({"claim": None}, headers={"Cache-Control": "private, no-store"})
                claim = claim_optional_invoice(job_id=job_id, connector=request.auth,
                    installation_id=entry["installation"], installed=installed)
                entry["window"]["optional_invoice"] = job_id
                state.save(update_fields=["installations"])
                return Response({"claim": claim, "endpoint": approved["endpoint"], "data_directory": target["data_directory"],
                                 "provider_version": target["provider_version"]},
                                headers={"Cache-Control": "private, no-store"})
            if entry["window"].get("optional_invoice") != job_id:
                raise PermissionDenied("This provider window did not admit the approved Optional Sales job.")
            if not isinstance(proof, dict):
                raise ValidationError("The original invoice attestation is required.")
            if action == "recheck_optional_invoice":
                recheck_optional_invoice(job_id=job_id, connector=request.auth, scope=proof, installed=installed)
                return Response({"authorized": True})
            job = report_optional_invoice(job_id=job_id, connector=request.auth, report=proof, installed=installed)
            return Response({"status": job.status})
        return Response(fleet.operate(state, owner, action, request.data))
