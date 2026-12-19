"""Read-only current and explicitly requested historical incident views."""

from collections import defaultdict
from uuid import NAMESPACE_URL, uuid5

from django.db import transaction
from django.db.models import Count, Exists, F, Max, OuterRef, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.business.commercial_views import check_workspace
from apps.business.datasets import operating_context
from apps.business.models import Brand

from .admin_health import FinancialPagination, diagnostic_admin_scope, request_filters
from .incident_models import DiagnosticAcknowledgment, DiagnosticDelivery, DiagnosticIncident, DiagnosticWork
from .incident_notices import scoped_policy
from .incidents import (
    PARTIAL_EVALUATIONS, SWEEP_LANES, active_incident_admins, incidents_enabled, require_incident_fixture,
)
from .operating_scope import operational_connections
from .permissions import IsTallyAdmin, admin_company


class IncidentConflict(APIException):
    status_code = 409


def current_incident_scope(company, context):
    return {
        "brand_id": company.pk, "dataset_id": context.dataset_id, "workspace_revision": context.revision,
        "connection_id__in": operational_connections(company.pk, context=context),
    }


def incident_overview(company, context, actor):
    active = DiagnosticIncident.objects.filter(**current_incident_scope(company, context))
    acknowledgments = DiagnosticAcknowledgment.objects.filter(
        revision__incident_id=OuterRef("pk"), revision__number=OuterRef("revision"), actor_id=actor.pk,
    )
    totals = active.annotate(acknowledged=Exists(acknowledgments)).aggregate(
        blocking=Count("pk", filter=Q(state="OPEN", severity="blocking")),
        warning=Count("pk", filter=Q(state="OPEN", severity="warning")),
        info=Count("pk", filter=Q(state="OPEN", severity="info")),
        acknowledged_open=Count("pk", filter=Q(state="OPEN", acknowledged=True)),
        unacknowledged_open=Count("pk", filter=Q(state="OPEN", acknowledged=False)),
        resolved=Count("pk", filter=Q(state="RESOLVED")),
    )
    superseded = DiagnosticIncident.objects.filter(brand=company, state="SUPERSEDED").count()
    work = DiagnosticWork.objects.filter(brand=company, workspace_revision=context.revision)
    sweep = work.filter(lane="sweep").values_list("cursor", flat=True).first() or {}
    work_stats = work.aggregate(
        pending=Count("pk", filter=~Q(lane="sweep")),
        due=Count("pk", filter=~Q(lane="sweep") & Q(available_at__lte=timezone.now())),
        last_failure_at=Max("last_failure_at"),
    )
    deliveries = DiagnosticDelivery.objects.filter(revision__incident__in=active,
                                                   revision__number=F("revision__incident__revision"))
    return {
        "incident_totals": {**totals, "superseded_history": superseded},
        "delivery_totals": deliveries.aggregate(
            outstanding=Count("pk", filter=Q(state__in=("PENDING", "PROCESSING", "RETRY"))),
            failures=Count("pk", filter=Q(state__in=("EXHAUSTED", "PERMANENT"))),
            uncertain=Count("pk", filter=Q(ambiguous=True)),
        ),
        "processing": "ENABLED" if incidents_enabled() else "DISABLED",
        "notice_policy": scoped_policy(company.pk, context.revision)[0],
        "discovery": {
            **work_stats, "lane": SWEEP_LANES[sweep.get("lane", 0)] if sweep else None,
            "cycles": sweep.get("cycles", 0), "last_complete": sweep.get("last_complete"),
            "last_evaluation": sweep.get("last_evaluation"), "last_evaluated_at": sweep.get("last_evaluated_at"),
            "unavailable_lanes": sorted(lane for lane, outcome in sweep.get("evaluations", {}).items()
                                        if outcome in PARTIAL_EVALUATIONS),
        },
    }


def occurrence(row):
    return {
        "id": str(row.pk), "diagnostic_id": row.identity, "occurrence": row.occurrence, "state": row.state,
        "reason": row.reason, "severity": row.severity, "feature": row.feature,
        "entity_type": row.entity_type, "entity_id": row.entity_key,
        "brand_id": row.brand_id, "dataset_id": row.dataset_id, "connection_id": row.connection_id,
        "workspace_revision": row.workspace_revision, "revision": row.revision,
        "first_detected_at": row.first_detected_at, "last_observed_at": row.last_observed_at,
    }


class DiagnosticIncidentView(APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, incident_id=None):
        with diagnostic_admin_scope(request) as (company, context):
            current = current_incident_scope(company, context)
            history_mode = request.query_params.get("history") == "true"
            rows = DiagnosticIncident.objects.filter(brand=company)
            if not history_mode:
                rows = rows.filter(**current)
            fields = request_filters(request.query_params)
            for input_name, output_name in (("feature", "feature"), ("severity", "severity"),
                                            ("entity_type", "entity_type"), ("entity_id", "entity_key")):
                if fields[input_name] is not None:
                    rows = rows.filter(**{output_name: fields[input_name]})
            state = request.query_params.get("state")
            if state is not None:
                if state not in ("OPEN", "RESOLVED", "SUPERSEDED"):
                    raise ValidationError("Choose a supported incident state.")
                rows = rows.filter(state=state)
            paginator = FinancialPagination()
            paginator.page_size = 25
            paginator.max_page_size = 50
            if incident_id:
                incident = get_object_or_404(rows, pk=incident_id)
                historical = not DiagnosticIncident.objects.filter(pk=incident.pk, **current).exists()
                revisions = paginator.paginate_queryset(incident.revisions.order_by("-number"), request)
                statuses = defaultdict(list)
                numbers = {incident.revision, *(row.number for row in revisions)}
                for delivery in DiagnosticDelivery.objects.filter(revision__incident=incident, revision__number__in=numbers
                    ).values("revision__number", "notice__stage", "notice__sequence", "channel", "state", "failure", "ambiguous"
                    ).annotate(count=Count("pk")).order_by("revision__number", "notice__stage", "notice__sequence", "channel", "state"):
                    statuses[delivery.pop("revision__number")].append(delivery)
                own_ack = {
                    row.revision.number: acknowledgment(row)
                    for row in DiagnosticAcknowledgment.objects.filter(revision__incident=incident,
                        revision__number__in=numbers, actor_id=request.user.pk).select_related("revision")
                }
                ack_counts = dict(DiagnosticAcknowledgment.objects.filter(
                    revision__incident=incident, revision__number__in=numbers,
                ).values_list("revision__number").annotate(total=Count("pk")))
                plans = defaultdict(list)
                for row in incident.revisions.filter(number__in=numbers, notices__isnull=False).values(
                    "number", "notices__stage", "notices__sequence", "notices__policy_version",
                    "notices__ready_at", "notices__state",
                ).order_by("number", "notices__ready_at"):
                    plans[row.pop("number")].append({key.removeprefix("notices__"): value for key, value in row.items()})
                response = paginator.get_paginated_response([{
                    "number": row.number, "transition": row.transition, "fingerprint": row.fingerprint,
                    "observed_at": row.observed_at, "finding": row.finding, "delivery_status": statuses[row.number],
                    "acknowledgment": own_ack.get(row.number), "acknowledged_admins": ack_counts.get(row.number, 0),
                    "notices": plans[row.number],
                } for row in revisions])
                latest = incident.revisions.get(number=incident.revision).finding
                evidence_is_current = incident.state == "OPEN" and not historical and not history_mode
                can_ack = evidence_is_current and not request.user.is_superuser and incidents_enabled()
                endpoint_paginator = FinancialPagination()
                endpoint_paginator.page_size = 25
                endpoint_paginator.page_query_param = "endpoint_page"
                endpoints = endpoint_paginator.paginate_queryset(DiagnosticDelivery.objects.filter(
                    revision__incident=incident, revision__number=incident.revision,
                ).order_by("pk").values("pk", "channel", "state", "failure", "attempts", "ambiguous",
                                      "notice__stage", "notice__sequence"), request)
                response.data.update({
                    "incident": {**occurrence(incident), "historical": historical},
                    "finding": latest if evidence_is_current else {**latest, "destination": None},
                    "resolution": latest.get("transition_evidence") if incident.state == "RESOLVED" else None,
                    "acknowledgment": own_ack.get(incident.revision), "can_acknowledge": can_ack,
                    "acknowledged_admins": ack_counts.get(incident.revision, 0), "notices": plans[incident.revision],
                    "delivery_status": statuses[incident.revision],
                    "endpoint_outcomes": endpoint_paginator.get_paginated_response(endpoints).data,
                })
            else:
                own = DiagnosticAcknowledgment.objects.filter(
                    revision__incident_id=OuterRef("pk"), revision__number=OuterRef("revision"), actor_id=request.user.pk,
                )
                page = paginator.paginate_queryset(rows.annotate(acknowledged=Exists(own)).order_by("-first_detected_at", "pk"), request)
                response = paginator.get_paginated_response([{**occurrence(row), "acknowledged": row.acknowledged} for row in page])
            response.data["workspace"] = context.metadata()
            response["Cache-Control"] = "private, no-store"
            return response


def acknowledgment(row):
    return {"revision": row.revision.number, "operation": str(row.operation), "acknowledged_at": row.acknowledged_at}


class DiagnosticAcknowledgmentView(APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def post(self, request, incident_id):
        require_incident_fixture()
        if request.user.is_superuser or request.query_params.get("history") == "true":
            raise PermissionDenied("Acknowledgment requires a current tenant administrator.")
        if (not isinstance(request.data, dict) or request.data.keys() != {"revision"}
                or type(request.data["revision"]) is not int or request.data["revision"] < 1):
            raise ValidationError({"revision": "Provide the material incident revision."})
        company = admin_company(request)
        with transaction.atomic():
            company = Brand.objects.select_for_update().get(pk=company.pk)
            actor = active_incident_admins(company.pk).select_for_update().filter(pk=request.user.pk).first()
            if actor is None or not company.is_active:
                raise PermissionDenied("An active tenant administrator is required.")
            context = operating_context(company.pk)
            check_workspace(request, context)
            incident = get_object_or_404(DiagnosticIncident, pk=incident_id, **current_incident_scope(company, context))
            if incident.state != "OPEN" or incident.revision != request.data["revision"]:
                raise IncidentConflict("This revision is no longer an open current incident.")
            revision = incident.revisions.get(number=incident.revision)
            operation = uuid5(NAMESPACE_URL, f"stockflow:incident:{incident.pk}:{revision.number}:{actor.pk}")
            row, _ = DiagnosticAcknowledgment.objects.get_or_create(revision=revision, actor_id=actor.pk,
                defaults={"operation": operation, "acknowledged_at": timezone.now()})
            return Response(acknowledgment(row), headers={"Cache-Control": "private, no-store"})
