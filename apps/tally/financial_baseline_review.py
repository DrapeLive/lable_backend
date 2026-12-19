"""Record independent financial decisions for an enrolled company."""

import json
from dataclasses import dataclass
from re import fullmatch

from django.conf import settings
from django.db import IntegrityError, connections, transaction
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from . import actual_financial as finance
from . import company_onboarding as authority
from .models import TallyFleetState, TallyManagementAudit
from .serializers import SyncStartSerializer


ACTION = "FINANCIAL_BASELINE_REVIEW"
COMPONENTS = (finance.POSTED_MOVEMENTS, finance.LEDGER_BALANCE, finance.OUTSTANDING)
ROUTINE = "TALLY_XML_MOVEMENT_DELTA_V1"


@dataclass(frozen=True)
class ConnectedVerifierAuthority:
    pk: int
    details: dict


def _binding(scope):
    return {"onboarding": scope["onboarding_decision"], "epoch": scope["epoch"],
            "credential": scope["credential"], "workspace_revision": scope["workspace_revision"]}


def routine_scope(scope):
    fields = ("brand", "dataset", "connection", "company_guid", "provider_version", "provider_edition")
    runtime = scope.get("manual_customer_refresh") or {}
    if (not all(scope.get(key) for key in fields)
            or not all(runtime.get(key) for key in ("installation", "provider_version", "data_directory"))
            or runtime["provider_version"] != scope["provider_version"]):
        return None
    return {**{key: scope[key] for key in fields}, "installation": runtime["installation"],
            "runtime": runtime["data_directory"]}


def last_routine_decision(technical, scope):
    return TallyManagementAudit.objects.filter(company_id=technical.company_id, connection=technical,
        action=ACTION, details__binding=_binding(scope), details__component=ROUTINE).order_by("-pk").first()


def routine_authority(technical, scope):
    context = routine_scope(scope) if scope else None
    if not context:
        return None
    decision = last_routine_decision(technical, scope)
    if decision:
        return decision if decision.details.get("scope") == context and decision.details.get("decision") == "authorize" else None

    qualified = getattr(settings, "TALLY_QUALIFIED_FINANCIAL_VERIFIERS", [])
    if not isinstance(qualified, list):
        return None
    matches = [entry for entry in qualified if isinstance(entry, dict)
               and entry.get("scope") == context and entry.get("epoch") == scope["epoch"]]
    if len(matches) != 1:
        return None
    trusted = matches[0]
    if any(not isinstance(trusted.get(field), str) or not fullmatch(r"[0-9a-f]{64}", trusted[field])
           for field in ("verifier_public_key", "qualification_sha256")):
        return None

    from .routine_financial import registered_key

    state = TallyFleetState.objects.filter(connection=technical, workspace_revision=scope["workspace_revision"]).first()
    owner = state.installations.get(context["installation"], {}) if state else {}
    if (not owner.get("secret") or owner.get("revoked")
            or registered_key(state, context["installation"], scope) != trusted["verifier_public_key"]):
        return None
    return ConnectedVerifierAuthority(scope["onboarding_decision"], {
        **trusted, "binding": _binding(scope), "authorization": "company_connection",
    })


def review_routine(technical, actor, scope, evidence):
    from uuid import uuid4

    if not scope or not actor.is_staff or not actor.is_superuser or actor.pk == authority.requesting_admin(scope):
        raise PermissionDenied("Use the independent reviewer for the current enrolled company.")
    context = routine_scope(scope)
    if not context or not isinstance(evidence, dict):
        raise ValidationError("Routine finance requires an exact enrolled provider and a supported decision.")
    operation = evidence.get("decision")
    if operation == "revoke":
        if set(evidence) != {"decision"}:
            raise ValidationError("Choose the current financial authorization to revoke.")
    elif operation == "authorize":
        if (set(evidence) != {"decision", "verifier_public_key", "qualification_sha256"}
                or any(not isinstance(evidence[key], str) or not fullmatch(r"[0-9a-f]{64}", evidence[key])
                       for key in ("verifier_public_key", "qualification_sha256"))):
            raise ValidationError("Supply the independent verifier's public key and provider qualification digest.")
    else:
        raise ValidationError("Choose authorize or revoke for routine finance.")
    record_reviews(technical, actor, ({**evidence, "run": str(uuid4()), "binding": _binding(scope),
        "component": ROUTINE, "scope": context, "reviewed_at": timezone.now().isoformat()},))


def approved_baseline(technical, scope, component, sync_id):
    if component not in COMPONENTS or not sync_id:
        return None
    decision = TallyManagementAudit.objects.filter(
        company_id=technical.company_id, connection=technical, action=ACTION,
        details__binding=_binding(scope), details__component=component, details__run=str(sync_id),
    ).first()
    return decision.details["approval"] if decision else None


def record_reviews(technical, actor, decisions):
    database = authority.REVIEW_DB
    try:
        with transaction.atomic(using=database), connections[database].cursor() as cursor:
            for details in decisions:
                previous = TallyManagementAudit.objects.filter(connection=technical, company_id=technical.company_id,
                    action=ACTION, details__run=details["run"]).values_list("details", flat=True).first()
                if previous and {key: value for key, value in previous.items() if key != "review_login"} == details:
                    continue
                cursor.execute("SELECT public.sf_tally_record_financial_baseline(%s,%s,%s,%s::jsonb)",
                               [technical.company_id, technical.pk, actor.pk, json.dumps(details)])
    except IntegrityError as exc:
        raise PermissionDenied("The current source or independent financial review could not be recorded.") from exc


def review(technical, actor, scope, packages):
    if not scope or not actor.is_staff or not actor.is_superuser or actor.pk == authority.requesting_admin(scope):
        raise PermissionDenied("Use the independent reviewer for the current enrolled company.")
    if not isinstance(packages, list) or not 1 <= len(packages) <= len(COMPONENTS):
        raise ValidationError("Supply the independently verified financial component packages.")
    decisions = {}
    for package in packages:
        if not isinstance(package, dict) or set(package) != {"start", "approval"}:
            raise ValidationError("Supply the exact start manifest and financial approval.")
        serializer = SyncStartSerializer(data=package["start"])
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        capture = data.get("financial_capture", {})
        component = capture.get("voucher_scope") or capture.get("capture_type")
        approval = package["approval"]
        if (component not in COMPONENTS or component in decisions or capture.get("protocol") != finance.PROTOCOL
                or str(capture.get("company_guid")) != scope["company_guid"]
                or data.get("tally_company_identifier") != scope["company_guid"] or not finance.valid_approval(approval)):
            raise ValidationError("The financial review requires a distinct component and this exact enrolled source.")
        finance.check_manifest(data, capture, approval)
        decisions[component] = {"binding": _binding(scope), "component": component, "run": str(data["sync_id"]),
                                "approval": approval}

    record_reviews(technical, actor, decisions.values())
