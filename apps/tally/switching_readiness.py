"""Read-only planning for company switching and restoration."""

from django.db.models import Q
from django.utils import timezone

from apps.business.datasets import VerifiedTallyCompanyIdentity, get_dataset_by_verified_identity, operating_context
from apps.business.historical_ownership import (
    ARCHIVABLE_ORDER_FINDINGS, ORDER_SWITCH_REASONS, _authorized_historical_snapshot, _manifest_in_snapshot, canonical_digest,
)
from apps.business.models import Brand, CommercialDataset
from apps.customers.models import Customer
from apps.orders.models import Order, OrderItem

from .connection_lifecycle import eligible_technical_rows
from .models import (
    CompanyIdentityEvidence, TallyCompanyConnection, TallyInvoiceSyncJob, TallyLedgerSyncJob, TallySyncRequest,
)
from .operating_scope import operational_connections


def _finding(code, record=None):
    return {"code": code, "record": record}


def _unresolved_drafts(draft_ids):
    stocked = set(OrderItem.objects.filter(order_id__in=draft_ids)
                  .filter(Q(quantity__gt=0) | Q(stock_reserved=True)).values_list("order_id", flat=True))
    stocked.update(Order.objects.filter(pk__in=draft_ids).exclude(reservation_snapshot=[]).values_list("pk", flat=True))
    return stocked


def _switch_work(findings, mode):
    stocked = _unresolved_drafts([item["record"][1] for item in findings if item["code"] == "DRAFT_ORDER"])
    blockers, informational = [], []
    for finding in findings:
        if finding["code"] == "DRAFT_ORDER" and finding["record"][1] not in stocked:
            informational.append(_finding("EMPTY_DRAFT_RETAINED", finding["record"]))
        elif finding["code"] == "UNAPPROVED_INVOICE" and mode == "STANDALONE":
            informational.append(_finding("STANDALONE_INVOICE_WITHOUT_TALLY_APPROVAL", finding["record"]))
        else:
            blockers.append(finding)
    return blockers, informational


def current_order_switch_findings(context, *, limit, order_id=None, order_ids=None):
    """Preview current operational orders without evaluating the attribution manifest."""
    orders = context.scope(Order.objects.filter(customer__company_id=context.brand_id,
                                                status__in=ORDER_SWITCH_REASONS))
    if order_id is not None:
        orders = orders.filter(pk=order_id)
    if order_ids is not None:
        orders = orders.filter(pk__in=order_ids)
    values = list(orders.order_by("pk").values_list("pk", "status")[:limit + 1])
    rows = [_finding(ORDER_SWITCH_REASONS[status], ["orders.Order", pk]) for pk, status in values[:limit]]
    return _switch_work(rows, context.mode)[0], len(values) > limit


def fleet_drain_required(connection, fleet_status):
    from . import fleet

    return bool(connection and fleet.monitor_exists(connection.company_id)
                and (not fleet_status or fleet_status["state"] != "DRAINED" or fleet_status["purpose"] != "RETIREMENT"))


def switching_readiness(*, actor_id, brand_id):
    """An advisory result for the authorized Brand admin, without mutation."""
    with _authorized_historical_snapshot(actor_id=actor_id, brand_id=brand_id):
        return _readiness_in_snapshot(brand_id)


def _readiness_in_snapshot(brand_id, *, own_pause_id=None, archive_open_orders=False):
    """Evaluate the same findings inside an authorized snapshot or a locked lifecycle."""
    context = operating_context(brand_id)
    manifest = _manifest_in_snapshot(brand_id)
    brand = Brand.objects.get(pk=brand_id)
    connection = operational_connections(brand_id, context=context).first()
    technical_rows = context.scope(TallyCompanyConnection.objects.filter(company=brand))
    candidates = eligible_technical_rows(technical_rows)
    candidate_ids = list(candidates.order_by("pk").values_list("pk", flat=True))
    operational, identity, informational = [], [], []
    if not context.available:
        identity.append(_finding("NO_OPERATIONAL_WORKSPACE"))
    if len(candidate_ids) > 1:
        identity.append(_finding("AMBIGUOUS_OPERATIONAL_CONNECTION"))
    elif context.mode == "TALLY" and connection is None:
        identity.append(_finding("NO_VERIFIED_OPERATIONAL_CONNECTION"))
    if brand.commercial_pause_id is not None and brand.commercial_pause_id != own_pause_id:
        operational.append(_finding("COMMERCIAL_MAINTENANCE"))

    scoped = {(row["model"], row["id"]) for row in manifest["records"]
              if context.available and row["existing_dataset_id"] == context.dataset_id}
    active = [row for row in manifest["readiness"]["company_switch"] if tuple(row["record"]) in scoped]
    retained = set()
    if archive_open_orders:
        retained = {row["record"][1] for row in active if row["code"] in ORDER_SWITCH_REASONS.values()}
        active = [row for row in active if row["code"] not in ARCHIVABLE_ORDER_FINDINGS]
    blockers, settled = _switch_work(active, context.mode)
    operational.extend(blockers)
    informational.extend(settled)
    if context.available:
        for pk in context.scope(Customer.objects.filter(company=brand, source="TALLY", import_status="REVIEW")
                                ).order_by("pk").values_list("pk", flat=True):
            operational.append(_finding("CUSTOMER_SYNC_REVIEW_REQUIRED", ["customers.Customer", pk]))
    informational.extend(row for row in manifest["readiness"]["informational"]
                         if tuple(row["record"]) in scoped)
    evidence = list(CompanyIdentityEvidence.objects.filter(
        challenge__brand=brand, challenge__connection_id__in=candidate_ids,
    ).order_by("pk").values("pk", "decision", "observed_at", "observed_guid"))
    if connection:
        newest = CompanyIdentityEvidence.objects.filter(challenge__brand=brand, challenge__connection=connection
                                                       ).order_by("-observed_at", "-pk").first()
        if newest and newest.decision == CompanyIdentityEvidence.Decision.MISMATCH:
            identity.append(_finding("CONNECTION_IDENTITY_CONFLICT"))
    claims = {}
    for model in (TallySyncRequest, TallyInvoiceSyncJob, TallyLedgerSyncJob):
        pending_ids = [pk for label, pk in scoped if label == model._meta.label]
        fields = ["pk", "claimed_by", "claim_expires_at"]
        if model is TallySyncRequest:
            fields.append("claimed_at")
        else:
            fields += ["attempt_count", "last_attempt_at"]
        claims[model._meta.label] = list(model.objects.filter(
            pk__in=pending_ids, company=brand, status__in=["CLAIMED", "PROCESSING"],
        ).order_by("pk").values(*fields))

    from . import fleet

    fleet_state = fleet.state_for(connection) if connection else None
    fleet_status = fleet.status(fleet_state) if fleet_state else None
    if fleet_drain_required(connection, fleet_status):
        operational.append(_finding("FLEET_DRAIN_REQUIRED"))
    result = {
        "workspace": {**context.metadata(), "commercial_maintenance": context.paused and own_pause_id is None},
        "mode": context.mode or "CLOSED",
        "connection_id": connection.pk if connection else None,
        "lifecycle": "OPERATIONAL" if connection else "UNAVAILABLE" if identity else "NONE",
        "operational": operational, "identity": identity,
        "historical": manifest["readiness"]["attribution"], "informational": informational,
        "production": [*manifest["readiness"]["production"],
                       _finding("SCHEDULER_AND_CONNECTOR_DRAIN_UNVERIFIED")],
        "eligible": not (operational or identity),
        "connection_verified_at": connection.dataset_verified_at.isoformat()
        if connection and connection.dataset_verified_at else None,
        "latest_observation_at": max((row["observed_at"].isoformat() for row in evidence), default=None),
    }
    if fleet_status:
        result["fleet"] = fleet_status
    if archive_open_orders:
        result["retained_open_order_ids"] = sorted(retained)
    result["fingerprint"] = canonical_digest({
        "readiness": result, "ownership_digest": manifest["manifest_digest"], "observations": evidence,
        "claims": claims, "technical_rows": list(technical_rows.order_by("pk").values(
            "pk", "retired_at", "is_enabled",
        )),
    })
    return result


def resolve_switch_destination(*, actor_id, brand_id, challenge_id):
    """Resolve retained evidence against the bound dataset or an unambiguous Brand/GUID."""
    with _authorized_historical_snapshot(actor_id=actor_id, brand_id=brand_id):
        tenant = Brand.objects.get(pk=brand_id)
        result, _ = _resolve_destination_in_snapshot(tenant, challenge_id)
        return result


def _resolve_destination_in_snapshot(tenant, challenge_id):
    proof_status, proof = _trusted_switch_evidence(tenant, challenge_id)
    if proof is None:
        return {"resolution": proof_status}, None
    identity = VerifiedTallyCompanyIdentity(tenant.pk, proof.observed_guid, proof.observed_at)
    try:
        technical = proof.challenge.connection
        if technical.dataset_id:
            dataset = CommercialDataset.objects.get(pk=technical.dataset_id, brand=tenant, mode="TALLY",
                verified_tally_company_guid=identity.guid, tally_successor_review_id=technical.successor_review_id)
        else:
            dataset = get_dataset_by_verified_identity(tenant=tenant, identity=identity)
    except CommercialDataset.DoesNotExist:
        if proof.challenge.connection.dataset_id:
            return {"resolution": "CONFLICTING_IDENTITY_EVIDENCE"}, None
        return {"resolution": "NO_DATASET", "verified_guid": str(identity.guid)}, proof
    except CommercialDataset.MultipleObjectsReturned:
        return {"resolution": "AMBIGUOUS_SOURCE_GENERATION"}, None
    return {"resolution": dataset.status, "dataset_id": dataset.pk, "verified_guid": str(identity.guid),
            "requires_activation_revalidation": True}, proof


def _trusted_switch_evidence(tenant, challenge_id):
    proof = CompanyIdentityEvidence.objects.select_related("challenge__connection").filter(
        challenge_id=challenge_id, challenge__brand=tenant, challenge__connection__company=tenant,
        challenge__consumed_at__isnull=False,
    ).first()
    if proof is None or proof.decision == CompanyIdentityEvidence.Decision.REVIEW:
        return "MISSING_TRUSTED_EVIDENCE", None
    challenge = proof.challenge
    if (proof.decision != CompanyIdentityEvidence.Decision.VERIFIED
            or not proof.observed_guid.int or challenge.expected_guid != proof.observed_guid
            or proof.source != "COMPANY_XML_EXPORT" or challenge.consumed_at != proof.observed_at
            or not challenge.created_at <= proof.observed_at <= min(timezone.now(), challenge.expires_at)
            or CompanyIdentityEvidence.objects.filter(
                challenge__brand=tenant, challenge__connection=challenge.connection,
                decision=CompanyIdentityEvidence.Decision.MISMATCH, observed_at__gte=proof.observed_at,
            ).exists()):
        return "CONFLICTING_IDENTITY_EVIDENCE", None
    return "VERIFIED", proof
