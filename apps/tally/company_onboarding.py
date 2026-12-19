"""Durable authority for sealed master preparation and single-company activation."""

from json import dumps
from pathlib import PureWindowsPath
from re import fullmatch
from urllib.parse import urlsplit

from django.conf import settings
from django.db import IntegrityError, connection, connections
from django.db.models import Exists, F, OuterRef, Q, Sum
from django.db.models.fields.json import KeyTextTransform
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.business.datasets import operating_context
from apps.business.commercial_views import check_workspace

from . import fleet
from .connection_lifecycle import guid
from .models import (CompanyIdentityEvidence, TallyCompanyConnection, TallyFleetState, TallyLedger, TallyLedgerGroup,
                     TallyManagementAudit, TallySyncBatch, TallySyncRequest)
from .permissions import IsTallyAdmin
from . import source_reviews

REQUEST = "YEAR_AUTH_REQUEST"
PREPARE = "YEAR_AUTH_PREPARE"
ACTIVATE = "YEAR_AUTH_ACTIVATE"
REVOKE = "YEAR_AUTH_REVOKE"
REVIEW_DB = "tally_authority"


def enabled():
    return (getattr(settings, "TALLY_DURABLE_ONBOARDING_ENABLED", False)
            and not getattr(settings, "TALLY_ACTUAL_DOCKER_QUALIFICATION", False)
            and connection.vendor == "postgresql"
            and REVIEW_DB in connections.databases)


def _events(technical):
    return TallyManagementAudit.objects.filter(company_id=technical.company_id, connection_id=technical.pk)


def governed(connection_id):
    return governed_connections().filter(pk=connection_id).exists()


def governed_connections():
    governed = Q(successor_review__isnull=False)
    if enabled():
        governed |= Q(Exists(TallyManagementAudit.objects.filter(connection_id=OuterRef("pk"), action=PREPARE)))
    return TallyCompanyConnection.objects.filter(governed).order_by()


def installation(technical):
    states = list(TallyFleetState.objects.filter(connection=technical)[:2])
    if len(states) != 1:
        return None, None
    state = states[0]
    enrolled = [(key, entry) for key, entry in state.installations.items()
                if entry.get("secret") and not entry.get("revoked") and entry.get("protocol") == fleet.PROTOCOL]
    if len(enrolled) != 1:
        return None, None
    key, _ = enrolled[0]
    if state.scope != fleet.scope_for(technical, technical.agent, revision=state.workspace_revision):
        return None, None
    return state, key


def _technical(brand, dataset):
    rows = list(TallyCompanyConnection.objects.filter(company_id=brand, dataset_id=dataset, dataset__brand_id=brand,
        dataset__mode="TALLY", is_enabled=True, retired_at__isnull=True, dataset_verified_at__isnull=False,
        dataset_verification_source="CONNECTOR_XML", agent__registered_at__isnull=False,
        agent__is_active=True, agent__revoked_at__isnull=True,
    ).exclude(status="DISABLED").exclude(agent__token_hash="").select_related("dataset", "agent")[:2])
    if len(rows) != 1:
        return None
    row = rows[0]
    if (not row.dataset_observed_guid or row.dataset_observed_guid != row.dataset.verified_tally_company_guid
            or row.dataset_verification_connector != row.agent.identifier
            or CompanyIdentityEvidence.objects.filter(challenge__brand_id=brand, challenge__connection=row,
                decision=CompanyIdentityEvidence.Decision.MISMATCH, observed_at__gte=row.dataset_verified_at).exists()):
        return None
    return row


def preparation(technical):
    row = _latest_preparation(technical)
    if not row:
        return None
    scope = row.details["scope"]
    if technical.successor_review_id and (not source_reviews.qualified_successor(technical.successor_review)
            or scope.get("successor_review") != technical.successor_review_id):
        return None
    state, key = installation(technical)
    if (state is None or scope["credential"] != state.scope["credential"]
            or scope["manual_customer_refresh"]["installation"] != key
            or scope["company_guid"] != str(technical.dataset_observed_guid)
            or scope["dataset"] != technical.dataset_id or scope["agent"] != technical.agent.pk
            or scope["company"] != technical.name):
        return None
    return row


def _latest_preparation(technical):
    row = _events(technical).filter(action__in=(PREPARE, REVOKE)).order_by("-pk").first()
    return row if row and row.action == PREPARE else None


def preparation_scopes(brand):
    if not enabled():
        return []
    context = operating_context(brand)
    identifiers = TallyManagementAudit.objects.filter(
        company_id=brand, action=PREPARE,
    ).values_list("connection__dataset_id", flat=True).distinct()
    scopes = []
    for dataset in identifiers:
        technical = _technical(brand, dataset)
        decision = preparation(technical) if technical else None
        if decision and (technical.dataset.status != "PREPARING"
                         or decision.details["source_revision"] == context.revision):
            scopes.append({**decision.details["scope"], "workspace": context.event_scope,
                           "preparation_decision": decision.pk})
    return scopes


def activation_scope(brand, dataset, revision):
    if not enabled() or not dataset or not revision:
        return None
    technical = _technical(brand, dataset)
    approved = preparation(technical) if technical else None
    if not approved:
        return None
    decision = _events(technical).filter(action=ACTIVATE, details__preparation=approved.pk,
        details__target_revision=revision).order_by("-pk").first()
    if not decision:
        return None
    return {**approved.details["scope"], "workspace_revision": revision,
            "onboarding_decision": decision.pk, "onboarding_request": decision.details["request"],
            "onboarding_adopted": decision.details.get("adopt_active") is True}


def requesting_admin(scope):
    return TallyManagementAudit.objects.filter(pk=scope["onboarding_request"], action=REQUEST,
        company_id=scope["brand"], connection_id=scope["connection"]).values_list("actor_id", flat=True).first()


def active_scope(technical):
    context = operating_context(technical.company_id)
    if context.mode == "TALLY" and context.dataset_id == technical.dataset_id:
        scope = activation_scope(context.brand_id, context.dataset_id, context.provenance)
        if scope and scope["connection"] == technical.pk:
            if scope["onboarding_adopted"]:
                state = fleet.state_for(technical)
                if state and fleet.current_credential(state):
                    return scope
            elif _events(technical).filter(action="MOBILE_WORKSPACE_SWITCHED",
                    details__workspace_revision=context.provenance,
                    details__proof__destination_enrollment__decision=scope["onboarding_decision"]).exists():
                return scope
    return None


def _scope(technical, body, state, key):
    from .master_sync import ACTUAL_CUSTOMERS, ACTUAL_SETUP, complete_actual_components

    successor = source_reviews.qualified_successor(technical.successor_review) if technical.successor_review_id else None
    identity = guid(body.get("company_guid"))
    epoch = guid(body.get("epoch", successor["epoch"] if successor else None))
    endpoint = body.get("endpoint")
    folder = body.get("data_directory")
    provider = body.get("provider_version")
    edition = body.get("provider_edition")
    evidence = body.get("evidence_digest")
    profile = body.get("profile")
    components = body.get("components")
    if (identity != technical.dataset_observed_guid or not epoch or not epoch.int
            or not isinstance(endpoint, str) or len(endpoint) > 100
            or not isinstance(folder, str) or not 0 < len(folder) <= 500 or "\x00" in folder
            or not isinstance(provider, str) or not 0 < len(provider.strip()) <= 120
            or not isinstance(edition, str) or not 0 < len(edition.strip()) <= 120
            or not isinstance(evidence, str) or not fullmatch(r"[a-f0-9]{64}", evidence)
            or profile not in (ACTUAL_CUSTOMERS, ACTUAL_SETUP) or not isinstance(components, dict)
            or not complete_actual_components(profile, components.keys())):
        raise ValidationError("Submit the independently verified company, provider and complete master manifest.")
    try:
        url = urlsplit(endpoint)
        valid_endpoint = (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"}
            and url.port and not (url.username or url.password or url.query or url.fragment) and url.path in ("", "/"))
    except ValueError:
        valid_endpoint = False
    path = PureWindowsPath(folder)
    if not valid_endpoint or not path.is_absolute() or not fullmatch(r"[A-Za-z]:", path.drive) or ".." in path.parts:
        raise ValidationError("The approved runtime must use a loopback XML endpoint and an exact local data directory.")
    for item in components.values():
        if (not isinstance(item, dict) or item.keys() != {"count", "digest"}
                or type(item["count"]) is not int or not 0 <= item["count"] <= 2**31 - 1
                or not isinstance(item["digest"], str) or not fullmatch(r"[a-f0-9]{64}", item["digest"])):
            raise ValidationError("Each component needs its independent count and SHA-256 digest.")
    if technical.successor_review_id and (not successor or any(successor[key] != value for key, value in {
            "company": technical.name, "epoch": str(epoch), "endpoint": endpoint, "data_directory": folder,
            "provider_version": provider, "provider_edition": edition,
    }.items())):
        raise ValidationError("Master approval must match the verified successor runtime and source generation.")
    return {"brand": technical.company_id, "dataset": technical.dataset_id, "connection": technical.pk,
            "company_guid": str(identity), "company": technical.name, "epoch": str(epoch),
            "agent": technical.agent.pk, "credential": state.scope["credential"], "profile": profile,
            "components": components, "endpoint": endpoint, "data_directory": folder,
            "provider_version": provider, "provider_edition": edition, "evidence_digest": evidence,
            "manual_customer_refresh": {"installation": key, "data_directory": folder, "provider_version": provider},
            **({"successor_review": technical.successor_review_id, "books_from": successor["books_from"],
                "starting_from": successor["starting_from"]}
               if successor else {})}


def initial_sync_status(brand_id, connection_id, decision):
    sync = TallySyncRequest.objects.filter(company_id=brand_id, connection_id=connection_id,
        sync_run__snapshot__reconciliation__preparation_only=True,
        sync_run__snapshot__reconciliation__master_capture__preparation_decision=decision).order_by("-pk").values(
            "status", "error_message", "sync_run_id", "sync_run__received_batches", "sync_run__expected_batches",
            "sync_run__snapshot__reconciliation").first()
    if sync:
        expected = sync["sync_run__snapshot__reconciliation"]["master_capture"]["components"]
        pages = TallySyncBatch.objects.filter(run_id=sync["sync_run_id"], master_page__isnull=False)
        totals = dict(pages.annotate(component=KeyTextTransform("component", "master_page")).order_by()
                      .values("component").annotate(count=Sum("record_count")).values_list("component", "count"))
        return {"status": sync["status"], "error": sync["error_message"],
                "received_batches": sync["sync_run__received_batches"],
                "expected_batches": sync["sync_run__expected_batches"],
                "current_component": (pages.order_by("-pk").values_list("master_page__component", flat=True).first()
                                      if sync["status"] == "CLAIMED" else None),
                "components": {name: {"processed": totals.get(name, 0), "expected": spec["records"],
                                      "staged": name in totals and totals[name] == spec["records"]}
                               for name, spec in expected.items()}}
    return None


class CompanyOnboardingView(APIView):
    permission_classes = [IsTallyAdmin]

    def _company(self, request, dataset_id):
        brand = request.user.brand_id
        if not enabled() or not brand or not request.user.is_active:
            raise PermissionDenied("Company onboarding is unavailable.")
        technical = _technical(brand, dataset_id)
        if not technical:
            raise NotFound("Connect this exact company in the Windows connector.")
        return technical, operating_context(brand)

    def get(self, request, dataset_id):
        from .automatic_onboarding import registry_for
        from . import routine_financial
        from .workspace_switch import _financial_coverage

        technical, context = self._company(request, dataset_id)
        requested = _events(technical).filter(action=REQUEST, details__source_revision=context.revision).order_by("-pk").first()
        approved = preparation(technical)
        revision = 1 if context.legacy else context.revision + 2
        live = technical.dataset.status == "ACTIVE"
        activation = active_scope(technical) if live else activation_scope(technical.company_id, dataset_id, revision)
        state, owner = installation(technical)
        reviewer = self._reviewer(request.user, requested.actor_id if requested else None)
        key = routine_financial.registered_key(state, owner, activation) if live and state and owner else None
        grant = routine_financial.routine_authority(technical, activation) if live else None
        masters = None
        if approved:
            ledgers = TallyLedger.objects.filter(connection=technical, company_id=context.brand_id)
            masters = {
                "groups": TallyLedgerGroup.objects.filter(connection=technical, company_id=context.brand_id).count(),
                "ledgers": ledgers.count(),
                "customer_ledgers": ledgers.filter(is_customer=True).count(),
                "suppliers": ledgers.filter(party_type="SUPPLIER").count(),
                "customers": ledgers.filter(is_customer=True, customer__dataset_id=dataset_id,
                                            customer__tally_ledger_id=F("pk")).count(),
            }
        return Response({
            "workspace": context.metadata(),
            "requested": bool(requested), "prepared": bool(approved),
            "activation_approved": bool(activation),
            "can_request": not live or not activation,
            "reviewer": reviewer,
            "financial_verifier": {"registered": bool(key),
                "authorized": bool(key and grant and grant.details["verifier_public_key"] == key),
                **({"public_key": key} if reviewer and key else {})},
            "revocable": bool(_latest_preparation(technical)),
            "company_guid": str(technical.dataset_observed_guid),
            "connection": technical.pk,
            "device_enrolled": state is not None,
            "sync_pause": state.pause.get("purpose") if live and state else None,
            "last_successful_sync": technical.last_successful_sync_at if approved else None,
            "masters": masters,
            "financial_coverage": _financial_coverage(technical, approved=approved) if approved else None,
            "automatic": bool(approved and approved.details["scope"].get("automatic_contract")),
            "initial_automatic": approved is not None,
            "automatic_pending": bool(not approved and technical.dataset.status == "PREPARING"
                                      and (registry_for(technical.agent) or requested and state and (
                                          not technical.successor_review_id or source_reviews.successor_for_invitation(
                                              context.brand_id, context, technical.dataset_observed_guid,
                                              technical.name, technical.successor_review_id)))
                                      and not _events(technical).filter(action=REVOKE).exists()),
            "initial_sync": initial_sync_status(context.brand_id, technical.pk, approved.pk) if approved else None,
            "source_reviews": source_reviews.list_reviews(technical, context, request.user),
            "successor": source_reviews.qualified_successor(technical.successor_review)
                         if technical.successor_review_id else None,
        }, headers={"Cache-Control": "private, no-store"})

    @staticmethod
    def _reviewer(user, requested_by):
        return user.is_superuser and user.is_staff and user.pk != requested_by

    def post(self, request, dataset_id):
        technical, context = self._company(request, dataset_id)
        check_workspace(request, context)
        if not isinstance(request.data, dict) or not context.available or context.paused:
            raise ValidationError("Use the current available workspace to review the company.")
        action = request.data.get("action")
        if action == "request_source_review":
            return source_reviews.request_review(request, technical)
        if action == "record_source_review":
            return source_reviews.record_review(request, technical, context, REVIEW_DB)
        events = _events(technical)
        details = {"source_revision": context.revision}
        requested = events.filter(action=REQUEST, details=details).order_by("-pk").first()
        approved = preparation(technical)
        live = technical.dataset.status == "ACTIVE"
        if live and technical.dataset_id != context.dataset_id:
            raise PermissionDenied("Review only the current operational company.")
        if action == "request":
            if live and active_scope(technical):
                raise ValidationError("This company already has a current onboarding decision.")
            if not requested:
                events.create(company_id=context.brand_id, connection=technical, actor=request.user,
                              action=REQUEST, details=details)
            return Response(status=204)

        if not self._reviewer(request.user, requested.actor_id if requested else None):
            raise PermissionDenied("An independent company onboarding reviewer is required.")
        if action == "review_financial_baselines":
            from .financial_baseline_review import review

            review(technical, request.user, active_scope(technical) if live else None, request.data.get("packages"))
            return Response(status=204)
        if action == "review_routine_finance":
            from .financial_baseline_review import review_routine
            from .routine_financial import registered_key

            scope = active_scope(technical) if live else None
            evidence = request.data.get("evidence")
            if isinstance(evidence, dict) and evidence.get("decision") == "authorize" and evidence.get("use_registered_key") is True:
                state, owner = installation(technical)
                key = registered_key(state, owner, scope) if state and owner else None
                if not key or evidence.get("expected_public_key") != key:
                    raise ValidationError("The registered verifier changed. Refresh company review and verify the installation.")
                evidence = {"decision": "authorize", "verifier_public_key": key,
                            "qualification_sha256": evidence.get("qualification_sha256")}
            review_routine(technical, request.user, scope, evidence)
            return Response(status=204)
        if action == "review_voucher_type_parents":
            from .voucher_classification import review

            review(technical, request.user, request.data.get("evidence"))
            return Response(status=204)
        if action == "review_invoice_class":
            from .invoice_class_qualification import review

            scope = active_scope(technical) if live else None
            if not scope or request.user.pk == requesting_admin(scope):
                raise PermissionDenied("Use the independent reviewer of the active company.")
            review(technical, context, scope, request.user, request.data.get("evidence"))
            return Response(status=204)
        if action in ("review_invoice_allocation", "review_optional_execution", "review_optional_operation_profile",
                      "promote_optional_operation_profile"):
            from apps.business.datasets import commercial_operation
            from .invoice_stock_allocation import revise_invoice
            from .master_sync import ACTUAL_SETUP
            from .optional_execution_authority import review as review_execution
            from .optional_execution_authority import promote_profile, review_profile

            with commercial_operation(context.brand_id, lane="accounting", shared_lane=True) as current:
                check_workspace(request, current)
                scope = active_scope(technical) if live else None
                state = TallyFleetState.objects.select_for_update().filter(
                    connection=technical, workspace_revision=current.provenance).first() if scope else None
                if (not state or scope["profile"] != ACTUAL_SETUP
                        or request.user.pk == requesting_admin(scope) or state.pause
                        or any(entry.get("window") for entry in state.installations.values())):
                    raise PermissionDenied("Use the independent reviewer and idle enrolled company to verify allocation.")
                if action == "review_optional_execution":
                    return Response({"approval": review_execution(technical, current, request.user, request.data)})
                if action == "review_optional_operation_profile":
                    return Response({"approval": review_profile(technical, current, request.user, request.data)})
                if action == "promote_optional_operation_profile":
                    return Response({"approval": promote_profile(technical, current, request.user, request.data)})
                return Response(revise_invoice(technical, current, scope, request.user, request.data))
        if action == "review_shipment_preparation":
            from apps.business.datasets import commercial_operation
            from .invoice_setup_verification import SHIPMENT_EVIDENCE, revise_shipment_tax_split, seal_shipment_preparation

            with commercial_operation(context.brand_id) as current:
                check_workspace(request, current)
                scope = active_scope(technical) if live else None
                state = TallyFleetState.objects.select_for_update().filter(
                    connection=technical, workspace_revision=current.provenance).first() if scope else None
                if not state or state.pause or any(entry.get("window") for entry in state.installations.values()):
                    raise ValidationError("Confirm the approved company and enrolled provider are idle before reviewing shipment evidence.")
                proof = seal_shipment_preparation(technical, scope, request.data.get("evidence"))
                if "replace_sha256" in request.data:
                    revise_shipment_tax_split(technical, scope, proof, request.data["replace_sha256"], request.user)
                events.create(company_id=context.brand_id, connection=technical, actor=request.user,
                              action=SHIPMENT_EVIDENCE, details={"onboarding": scope["onboarding_decision"], "proof": proof})
            return Response(status=204)
        if action == "prepare" and requested and technical.dataset.status in ("PREPARING", "ACTIVE"):
            if approved:
                raise ValidationError("Revoke the current preparation decision before sealing a new manifest.")
            state, key = installation(technical)
            if (state is None or state.pause or (live and not fleet.current_credential(state))
                    or (not live and not technical.agent.is_preparation_only)
                    or any(entry.get("window") for entry in state.installations.values())):
                raise ValidationError("Confirm the enrolled provider is idle before approving its manifest.")
            details.update(request=requested.pk, scope=_scope(technical, request.data, state, key))
            kind = PREPARE
        elif action == "activate" and requested and approved:
            if live and active_scope(technical):
                raise ValidationError("This company already has a current onboarding decision.")
            details.update(request=requested.pk, preparation=approved.pk,
                           target_revision=(context.revision if live else 1 if context.legacy else context.revision + 2),
                           adopt_active=live)
            kind = ACTIVATE
        elif action == "revoke" and (latest := _latest_preparation(technical)):
            details.update(preparation=latest.pk)
            kind = REVOKE
        else:
            raise ValidationError("The selected company has no matching onboarding decision to review.")
        record_decision(context.brand_id, technical.pk, request.user.pk, kind, details)
        return Response(status=204)


def record_decision(brand, connection_id, reviewer, kind, details):
    try:
        with connections[REVIEW_DB].cursor() as cursor:
            cursor.execute("SELECT public.sf_tally_record_year_decision(%s,%s,%s,%s,%s::jsonb)",
                           [brand, connection_id, reviewer, kind, dumps(details)])
    except IntegrityError as exc:
        raise PermissionDenied("The independent decision could not be recorded for the current company and workspace.") from exc
