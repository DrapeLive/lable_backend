"""Authoritative diagnostic evaluation and transactional incident lifecycle."""

import json
import os
from datetime import timedelta
from itertools import islice

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.serializers.json import DjangoJSONEncoder
from django.db import transaction
from django.db.models import BooleanField, Case, Exists, F, Max, OuterRef, Q, Value, When
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.business.datasets import operating_context
from apps.business.historical_ownership import canonical_digest
from apps.business.models import Brand, CommercialDataset
from apps.items.models import Item
from apps.notification.models import DeviceToken, PushSubscription
from apps.orders.models import DispatchInvoice, Order

from . import fleet
from .admin_health import HealthProjection
from .customer_workflow import company_customers
from .financial_capture import FINANCIAL, financial_snapshots
from .incident_models import DiagnosticDelivery, DiagnosticIncident, DiagnosticNotice, DiagnosticRevision, DiagnosticWork
from .invoice_reconciliation import SETTLEMENT_ACTION
from .models import TallyInvoiceSyncAction, TallyInvoiceSyncJob, TallyLedgerSyncJob, TallySyncRequest, TallySyncRun
from .operating_scope import operational_connections
from .voucher_history import HISTORY


WORK_SIZE = 12
WORK_PASS = 20
SWEEP_PAUSE = timedelta(minutes=2)
PARTIAL_EVALUATIONS = ("PARTIAL", "UNAVAILABLE", "UNAUTHORIZED", "INCOMPLETE")
ENTITY_LANES = {
    "item": ("accounting", "item"),
    "customer": ("accounting", "customer"),
    "invoice": ("invoice", "invoice"),
    "order": ("switching", "order"),
}
FLEET_LANES = {
    "fleet_request": ("master_request", TallySyncRequest, Q(status="CLAIMED")),
    "fleet_run": ("sync_run", TallySyncRun, Q(status="RUNNING")),
    "fleet_ledger": ("ledger_job", TallyLedgerSyncJob, fleet.HOLD),
    "fleet_invoice": ("invoice_job", TallyInvoiceSyncJob, fleet.HOLD | Q(reconciliation_details__has_key="observation_window")),
}
SWEEP_LANES = ("accounting", "connector", "financial", "financial_periods", "fleet", "switching",
               *ENTITY_LANES, "invoice_jobs", *FLEET_LANES)
ACCOUNTING_CLEARABLE = {
    "accounting_config_invalid", "accounting_config_unverified", "sales_ledger_unverified",
    "tax_ledger_unverified", "voucher_type_unverified", "voucher_numbering_unverified", "voucher_numbering_invalid",
    "tally_stock_deduction_not_allowed",
}
FINANCIAL_CLEARABLE = {
    "no_capture", "capture_failed", "unsupported_transport", "currency_unverified", "sign_unverified",
    "allocation_unverified", "allocation_unsupported", "held_evidence", "aging_unavailable",
    "incomplete_coverage", "unverified_period",
}


def incidents_enabled():
    return bool(settings.TALLY_SYNTHETIC_INCIDENTS_ENABLED and os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY"))


def require_incident_fixture():
    from .invoice_rehearsal import _require_disposable_database

    if not incidents_enabled():
        raise PermissionDenied("Synthetic incident processing is disabled.")
    _require_disposable_database(financial=True)


def enqueue_work(brand_id, lane, entity_key="", *, context=None):
    """Persist the obligation in the source transaction; a broker kick is optional."""
    if not incidents_enabled():
        return False
    context = context or operating_context(brand_id)
    if not context.managed or context.mode != "TALLY" or context.dataset_id is None:
        return False
    if not transaction.get_connection().in_atomic_block:
        # The sweep covers sources that publish invalidation after an autocommit save.
        return False
    now = timezone.now()
    work, created = DiagnosticWork.objects.get_or_create(
        brand_id=brand_id, workspace_revision=context.revision, lane=lane, entity_key=str(entity_key),
        defaults={"available_at": now},
    )
    if not created:
        updates = {"version": F("version") + 1, "available_at": now}
        # A category invalidation wakes the sweep without rewinding its coverage.
        if lane != "sweep":
            updates["cursor"] = {}
        DiagnosticWork.objects.filter(pk=work.pk).update(**updates)
    else:
        from apps.notification.utils import queue_safely
        from .tasks import evaluate_diagnostic_work

        transaction.on_commit(lambda: queue_safely(evaluate_diagnostic_work, (work.pk,), {}), robust=True)
    return True


def note_sync_change(brand_id, entity, entity_id, dataset_id):
    lane = {"item": "item", "customer": "customer", "invoice": "invoice",
            "order": "order", "financial": "financial"}.get(entity)
    if lane and incidents_enabled():
        context = operating_context(brand_id)
        if dataset_id is None or dataset_id == context.dataset_id:
            enqueue_work(brand_id, lane, entity_id if lane in ENTITY_LANES and entity_id else "", context=context)


def selected_scope(brand_id, context):
    return operational_connections(brand_id, context=context).select_related("dataset").first()


def target_rows(company, context, connection, lane):
    if lane == "item":
        return Item.objects.filter(brand=company, is_deleted=False)
    if lane == "customer":
        return context.scope(company_customers(company.pk).filter(is_active=True))
    if lane == "invoice":
        return context.scope(DispatchInvoice.objects.filter(customer__company=company))
    if lane == "order":
        from apps.business.historical_ownership import ORDER_SWITCH_REASONS
        return context.scope(Order.objects.filter(customer__company=company, status__in=ORDER_SWITCH_REASONS))
    if lane == "financial_periods":
        return financial_snapshots(company, HISTORY)
    if lane == "invoice_jobs":
        return TallyInvoiceSyncJob.objects.filter(company=company, connection=connection, workspace_revision=context.revision,
            invoice__dataset_id=context.dataset_id, invoice__customer__company=company)
    if lane in FLEET_LANES:
        _, entity, state = FLEET_LANES[lane]
        return entity.objects.filter(state, company=company, connection=connection)
    return None


def current_scope(context, connection):
    return {
        "brand_id": context.brand_id, "dataset_id": context.dataset_id,
        "connection_id": connection.pk, "workspace_revision": context.revision,
    }


def active_incident_admins(brand_id):
    return get_user_model().objects.filter(is_active=True, role="ADMIN", is_superuser=False, brand_id=brand_id)


def synthetic_alerts(revisions, now):
    eligible = [revision for revision in revisions if revision.finding["severity"] == "blocking"
                and revision.finding["reason"] in settings.TALLY_SYNTHETIC_INCIDENT_ALERT_REASONS]
    if not eligible:
        return
    users = active_incident_admins(eligible[0].incident.brand_id)
    for channel, model in (("FCM", DeviceToken), ("WEB", PushSubscription)):
        endpoints = model.objects.filter(user__in=users).values_list("pk", "user_id", "updated_at").iterator(chunk_size=300)
        intents = (
            DiagnosticDelivery(revision=revision, recipient_id=user_id, channel=channel, endpoint_id=pk,
                               endpoint_version=version, ready_at=now)
            for pk, user_id, version in endpoints for revision in eligible
        )
        while batch := list(islice(intents, 300)):
            DiagnosticDelivery.objects.bulk_create(batch)


def revise(incident, transition, finding, fingerprint, now):
    from .incident_notices import plan_notices

    row = DiagnosticRevision.objects.create(
        incident=incident, number=incident.revision, transition=transition,
        fingerprint=fingerprint, observed_at=now, finding=finding,
    )
    plan_notices(row)
    if incident.revision > 1:
        DiagnosticNotice.objects.filter(revision__incident=incident, revision__number__lt=incident.revision,
                                        state="PENDING").update(state="SUPERSEDED")
        DiagnosticDelivery.objects.filter(revision__incident=incident, revision__number__lt=incident.revision,
            state__in=("PENDING", "PROCESSING", "RETRY")).update(
                state="SUPERSEDED", claim=None, finished_at=now, failure="incident_changed",
                ambiguous=Case(When(Q(state="PROCESSING", send_started=True), then=Value(True)),
                               default=F("ambiguous"), output_field=BooleanField()),
            )
    return row


def material_fingerprint(finding):
    evidence = finding["evidence"]
    reference = evidence["reference"]
    # Re-observing a catalog defect in a later successful master run is not a new alert.
    if finding["feature"] == "accounting":
        reference = {key: value for key, value in reference.items() if key not in ("run_id", "mapping_as_of")}
        evidence = {**evidence, "as_of": None, "reference": reference}
    return canonical_digest([evidence, finding["severity"], finding["operational_effect"], finding.get("source_assessment")])


def observe_findings(scope, findings, now):
    """Record only new occurrences or material revisions while the Brand lock is held."""
    if not findings:
        return
    existing = {
        row.identity: row for row in DiagnosticIncident.objects.filter(identity__in=findings, **scope)
        .order_by("identity", "-occurrence").distinct("identity")
    }
    untouched, changed = [], []
    for key, finding in findings.items():
        normalized = json.loads(json.dumps(finding, cls=DjangoJSONEncoder))
        fingerprint = material_fingerprint(normalized)
        previous = existing.get(key)
        if previous and previous.state == "OPEN":
            if previous.evidence_fingerprint == fingerprint:
                untouched.append(previous.pk)
                continue
            previous.revision += 1
            previous.last_observed_at = now
            previous.evidence_fingerprint = fingerprint
            previous.severity = finding["severity"]
            previous.save(update_fields=["revision", "last_observed_at", "evidence_fingerprint", "severity"])
            changed.append(revise(previous, "CHANGED", normalized, fingerprint, now))
        else:
            row = DiagnosticIncident.objects.create(**scope, identity=key,
                occurrence=previous.occurrence + 1 if previous else 1, feature=finding["feature"],
                entity_type=finding["entity_type"], entity_key=str(finding["entity_id"]), reason=finding["reason"],
                severity=finding["severity"], first_detected_at=now, last_observed_at=now, evidence_fingerprint=fingerprint)
            changed.append(revise(row, "OPENED", normalized, fingerprint, now))
    if changed:
        synthetic_alerts(changed, now)
    if untouched:
        DiagnosticIncident.objects.filter(pk__in=untouched).update(last_observed_at=now)


def close_incident(incident, state, proof, now):
    previous = incident.revisions.get(number=incident.revision).finding
    proof = json.loads(json.dumps({
        **proof, "condition": incident.reason, "entity_type": incident.entity_type, "entity_id": incident.entity_key,
        "brand_id": incident.brand_id, "dataset_id": incident.dataset_id, "connection_id": incident.connection_id,
        "workspace_revision": incident.workspace_revision, "company_guid": previous.get("company_guid"),
        "evaluated_at": now, "outcome": "CLEARED" if state == "RESOLVED" else "SUPERSEDED",
    }, cls=DjangoJSONEncoder))
    incident.state = state
    incident.revision += 1
    incident.last_observed_at = now
    incident.evidence_fingerprint = canonical_digest([incident.evidence_fingerprint, state, proof])
    incident.save(update_fields=["state", "revision", "last_observed_at", "evidence_fingerprint"])
    revise(incident, state, {**previous, "transition_evidence": proof}, incident.evidence_fingerprint, now)


def observed_settlement(projection, incident, finding):
    """Use the retained, scoped settlement action for this exact invoice review cycle."""
    reference = finding["evidence"]["reference"]
    job_id = reference.get("job_id")
    cycle = finding.get("cycle")
    if not job_id or not cycle:
        return None
    job = TallyInvoiceSyncJob.objects.filter(pk=job_id, company=projection.company,
        connection=projection.connection, workspace_revision=projection.context.revision,
        invoice_id=incident.entity_key, invoice__dataset_id=projection.context.dataset_id).first()
    if not job or job.attempt_count != reference.get("attempt"):
        return None
    settled = job.reconciliation_details.get("last_settlement_id")
    if not settled or settled == reference.get("last_settlement_id"):
        return None
    audit = TallyInvoiceSyncAction.objects.filter(pk=settled, job=job, company=projection.company,
        connection=projection.connection, action=SETTLEMENT_ACTION).first()
    evidence = audit.details.get("evidence", {}) if audit else {}
    if (evidence.get("finding_audit_id") != reference.get("observation_audit_id")
            or evidence.get("job_id") != job.pk or not evidence.get("observation_sha256")):
        return None
    return {"settlement_audit_id": audit.pk, "finding_audit_id": evidence["finding_audit_id"]}


def evaluate_absence(projection, incident, previous):
    """Return an explicit outcome and positive proof for the exact former condition."""
    if not projection.connection:
        return "UNAVAILABLE", {}
    if incident.identity in projection.rows:
        return "PRESENT", {}
    subject = (incident.feature, incident.entity_type, incident.entity_key)
    if corrected := projection.positive.get(subject):
        if (incident.feature == "accounting" and (
            incident.entity_type in ("item", "customer") and not incident.reason.startswith("verification_")
            or incident.entity_type == "connection" and incident.reason in ACCOUNTING_CLEARABLE
        )) or (incident.feature == "financial" and incident.reason in FINANCIAL_CLEARABLE):
            return "CLEARED", {"source_evaluated": True, "source": corrected}
    if incident.feature == "invoice" and incident.reason in ("ACCOUNTING_DISCREPANCY", "correction_evidence_reported"):
        if (proof := observed_settlement(projection, incident, previous)):
            return "CLEARED", proof
    if incident.feature == "fleet" and projection.fleet_evaluation is not None and previous.get("cycle"):
        status = projection.fleet_evaluation
        if previous["cycle"] != status["pause"]:
            return "SUPERSEDED", {"pause": previous["cycle"], "current_pause": status["pause"]}
        if status["state"] == "DRAINED" and incident.reason != "DRAINED":
            return "CLEARED", {"pause": status["pause"], "provider_drain": "DRAINED"}
    if (incident.feature == "fleet" and incident.reason == "UNACCOUNTED_INSTALLATION"
            and projection.fleet_evaluation and not previous.get("cycle")):
        installations = projection.fleet_evaluation["installations"]
        if installations and ((incident.entity_type == "connection" and all(row["enrolled"] for row in installations))
                or any(row["enrolled"] and row["id"] == incident.entity_key for row in installations)):
            return "CLEARED", {"installation_enrollment_verified": True}
    same_source = [row for row in projection.rows.values() if (
        row["feature"], row["entity_type"], str(row["entity_id"]),
    ) == subject]
    if any(row["evidence"]["availability"] == "UNSUPPORTED" for row in same_source):
        return "UNSUPPORTED", {}
    return "INCOMPLETE", {}


def evaluate_lane(company, context, connection, lane, entity_ids=None, period=None, job_ids=None, recheck_after=None):
    feature, kind = ENTITY_LANES.get(lane, (lane, "connection" if lane == "accounting" else None))
    if lane in FLEET_LANES:
        feature, kind = "fleet", FLEET_LANES[lane][0]
    if lane == "invoice_jobs":
        feature, kind = "invoice", "invoice"
    projection = HealthProjection(company, context, {
        "feature": feature, "entity_type": kind, "entity_id": connection.pk if lane == "accounting" else None,
        "entity_ids": entity_ids, "severity": None, "selected_sets": None, "period": period, "exact_period": bool(period),
        "job_ids": job_ids, "fleet_records": lane in FLEET_LANES,
    }, verify_detail=feature == "invoice")
    try:
        # The caller selected this exact connection under the current Brand lock.
        projection.collect(scoped_connection=connection)
    except PermissionDenied:
        return "UNAUTHORIZED", None
    except NotFound:
        return "UNAVAILABLE", None
    except ValidationError:
        return "INCOMPLETE", None
    if not projection.connection or projection.connection.pk != connection.pk:
        return "UNAVAILABLE", None
    scope = current_scope(context, connection)
    now = timezone.now()
    if period:
        projection.rows = {key: row for key, row in projection.rows.items() if row.get("period")}
    observe_findings(scope, projection.rows, now)
    incidents = DiagnosticIncident.objects.filter(**scope, feature=feature, state="OPEN")
    if kind:
        incidents = incidents.filter(entity_type=kind)
    if entity_ids is not None:
        incidents = incidents.filter(entity_key__in=[str(pk) for pk in entity_ids])
    if lane == "accounting":
        incidents = incidents.filter(entity_key=str(connection.pk))
    if feature == "financial":
        # Other periods and the unperiodized dashboard stream must not use slots
        # in this exact-period recheck.
        period_filter = ({"revisions__finding__period": list(period)} if period else
                         {"revisions__finding__period__isnull": True})
        incidents = incidents.filter(revisions__number=F("revision"), **period_filter)
    # Continue through prior open conditions without letting an incomplete proof
    # on one page displace the rest of this source batch on every pass.
    if recheck_after:
        incidents = incidents.filter(pk__gt=recheck_after)
    candidates = list(incidents.exclude(identity__in=projection.rows).order_by("pk")[:WORK_SIZE + 1])
    examined = candidates[:WORK_SIZE]
    revisions = {(row.incident_id, row.number): row.finding for row in DiagnosticRevision.objects.filter(
        incident_id__in=[row.pk for row in examined], number=F("incident__revision"),
    )}
    for incident in examined:
        prior = revisions[(incident.pk, incident.revision)]
        outcome, proof = evaluate_absence(projection, incident, prior)
        if outcome in ("CLEARED", "SUPERSEDED"):
            close_incident(incident, "RESOLVED" if outcome == "CLEARED" else "SUPERSEDED", proof, now)
    next_page = str(examined[-1].pk) if len(candidates) > WORK_SIZE else None
    partial = any(row["evidence"]["availability"] in ("UNAVAILABLE", "UNSUPPORTED")
                  for row in projection.rows.values())
    return "PARTIAL" if partial else "EVALUATED", next_page


def consume_work(pk):
    require_incident_fixture()
    candidate = DiagnosticWork.objects.filter(pk=pk).values("brand_id").first()
    if not candidate:
        return False
    with transaction.atomic():
        # Commercial writers fence workspace and source changes at the same Brand row.
        company = Brand.objects.select_for_update().get(pk=candidate["brand_id"])
        work = DiagnosticWork.objects.select_for_update().filter(pk=pk, available_at__lte=timezone.now()).first()
        if not work:
            return False
        context = operating_context(company.pk)
        connection = selected_scope(company.pk, context) if context.mode == "TALLY" else None
        now = timezone.now()
        historical = DiagnosticIncident.objects.filter(brand=company, state="OPEN").exclude(
            workspace_revision=context.revision,
        )
        historical_rows = list(historical.order_by("pk")[:WORK_SIZE])
        for incident in historical_rows:
            close_incident(incident, "SUPERSEDED", {"current_workspace_revision": context.revision}, now)
        if len(historical_rows) == WORK_SIZE:
            work.available_at = now + timedelta(seconds=1)
            work.save(update_fields=["available_at"])
            return True
        if work.workspace_revision != context.revision:
            work.delete()
            return True
        if not connection:
            if work.lane == "sweep" and context.available and context.mode == "TALLY":
                work.cursor = {**work.cursor, "last_evaluation": "UNAVAILABLE", "last_evaluated_at": now.isoformat()}
                work.available_at = now + SWEEP_PAUSE
                work.save(update_fields=["cursor", "available_at"])
            else:
                work.delete()
            return True
        if work.lane == "sweep":
            sweep_step(company, context, connection, work)
        else:
            lane, period = work.lane, None
            if lane == "financial_period":
                lane, period = "financial", tuple(work.entity_key.split("/", 1))
            next_page = None
            if lane in SWEEP_LANES:
                ids = [int(work.entity_key)] if lane in ENTITY_LANES and work.entity_key else None
                _, next_page = evaluate_lane(company, context, connection, lane, ids, period=period,
                                             recheck_after=work.cursor.get("recheck_after"))
            if next_page:
                work.cursor = {"recheck_after": next_page}
                work.available_at = now + timedelta(seconds=1)
                work.save(update_fields=["cursor", "available_at"])
            else:
                work.delete()
        return True


def sweep_step(company, context, connection, work):
    cursor = work.cursor
    index = cursor.get("lane", 0)
    lane = SWEEP_LANES[index]
    query = target_rows(company, context, connection, lane)
    next_page = None
    outcome = "NO_CANDIDATES"
    if query is None:
        outcome, next_page = evaluate_lane(company, context, connection, lane, recheck_after=cursor.get("recheck_after"))
        finished = next_page is None
    else:
        upper = cursor.get("upper")
        if upper is None:
            upper = query.aggregate(maximum=Max("pk"))["maximum"] or 0
        ids = list(query.filter(pk__gt=cursor.get("after", 0), pk__lte=upper).order_by("pk").values_list("pk", flat=True)[:WORK_SIZE])
        if ids:
            if lane == "financial_periods":
                manifests = query.filter(pk__in=ids).values_list("reconciliation__financial_capture", flat=True)
                keys = {f"{capture['period_start']}/{capture['period_end']}" for capture in manifests
                        if capture.get("period_start") and capture.get("period_end")}
                for period in sorted(keys):
                    enqueue_work(company.pk, "financial_period", period, context=context)
                outcome = "QUEUED"
            elif lane == "invoice_jobs":
                invoice_ids = list(query.filter(pk__in=ids).values_list("invoice_id", flat=True).distinct())
                outcome, next_page = evaluate_lane(company, context, connection, lane, invoice_ids, job_ids=ids,
                                                   recheck_after=cursor.get("recheck_after"))
            else:
                outcome, next_page = evaluate_lane(company, context, connection, lane, ids,
                                                   recheck_after=cursor.get("recheck_after"))
        finished = not next_page and len(ids) < WORK_SIZE
        cursor["upper"] = upper
        if not next_page:
            cursor["after"] = ids[-1] if ids else upper
    if next_page:
        cursor["recheck_after"] = next_page
    else:
        cursor.pop("recheck_after", None)
    earlier = cursor.get("lane_evaluation")
    lane_evaluation = earlier if earlier and (earlier in PARTIAL_EVALUATIONS or outcome == "NO_CANDIDATES") else outcome
    if finished:
        index += 1
        cursor = {key: cursor[key] for key in ("cycles", "last_complete", "evaluations") if key in cursor}
        cursor.update(lane=index % len(SWEEP_LANES), cycles=cursor.get("cycles", 0))
        if index == len(SWEEP_LANES):
            cursor["cycles"] += 1
            cursor["last_complete"] = timezone.now().isoformat()
    else:
        cursor["lane_evaluation"] = lane_evaluation
    cursor["last_evaluation"] = outcome
    cursor["last_evaluated_at"] = timezone.now().isoformat()
    cursor.setdefault("evaluations", {})[lane] = lane_evaluation
    work.cursor = cursor
    work.available_at = timezone.now() + (SWEEP_PAUSE if finished and index == len(SWEEP_LANES) else timedelta(seconds=1))
    work.save(update_fields=["cursor", "available_at"])


def seed_sweeps():
    active = CommercialDataset.objects.filter(brand_id=OuterRef("pk"), status="ACTIVE", mode="TALLY")
    pending = DiagnosticWork.objects.filter(brand_id=OuterRef("pk"), workspace_revision=OuterRef("workspace_revision"), lane="sweep")
    candidates = Brand.objects.filter(is_active=True, workspace_revision__gt=0).filter(
        Exists(active) | Exists(DiagnosticIncident.objects.filter(brand_id=OuterRef("pk"), state="OPEN")),
        ~Exists(pending),
    ).order_by("pk").values_list("pk", "workspace_revision")[:WORK_PASS]
    DiagnosticWork.objects.bulk_create(
        [DiagnosticWork(brand_id=pk, workspace_revision=revision, lane="sweep") for pk, revision in candidates],
        ignore_conflicts=True,
    )
