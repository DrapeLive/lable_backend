"""Review the sealed invoice and the retained observation without changing either."""

from decimal import Decimal, InvalidOperation

from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from apps.orders.models import DispatchInvoiceAudit
from apps.business.datasets import commercial_operation
from .company_observations import credential_fingerprint
from .connection_lifecycle import guid
from .models import CompanyIdentityEvidence, TallyAgent, TallyInvoiceSyncAction, TallyInvoiceSyncJob, TallyVoucher
from .operating_scope import operational_connections
from .services import SyncConflict, canonical_hash


OBSERVATION_ACTIONS = ("SYNTHETIC_VOUCHER_OBSERVATION", "SYNTHETIC_OBSERVATION_CONFLICT")
REVIEW_ACTION = "INVOICE_REVIEW_DECISION"
SETTLEMENT_ACTION = "INVOICE_CORRECTION_SETTLED"
SETTLEMENT_PURPOSE = "SETTLE_VERIFIED_INVOICE_CORRECTION"
REVIEW_CHOICES = ("KEEP_INVESTIGATING", "REQUEST_TALLY_CORRECTION", "ACCEPT_ACCOUNTING_DIFFERENCE", "RESOLVE_VERIFIED_CORRECTION")
REVIEW_INSTRUCTIONS = {
    "ACCOUNTING_DISCREPANCY": "Review the approved and observed values with the accountant.",
    "INCOMPLETE_VOUCHER_EVIDENCE": "Obtain a complete read-only observation before any resolution.",
    "INCOMPLETE_CAPTURE": "Wait for a complete capture. Partial absence has no accounting effect.",
    "DUPLICATE_VOUCHER": "Identify the original voucher and investigate conflicting candidates.",
    "VOUCHER_IDENTITY_UNVERIFIED": "Verify the original voucher GUID and its company.",
    "MASTER_ID_UNVERIFIED": "Investigate the changed or unavailable voucher master identity.",
    "VOUCHER_MISSING": "Investigate the missing voucher using the original receipt and identity.",
    "VOUCHER_CANCELLED": "Review the cancellation in Tally with the accountant.",
    "VOUCHER_DELETED": "Review the explicit deletion evidence with the accountant.",
    "UNEXPECTED_OPTIONAL": "Review why the verified Regular voucher returned to Optional.",
    "CONFLICTING_OBSERVATION": "Obtain fresh read-only evidence for the conflicting capture.",
    "OUTCOME_UNKNOWN": "Preserve the original attempt and verify the external outcome through authorized readback.",
    "NUMBER_UNVERIFIED": "Verify the provider number separately from the verified voucher identity.",
}


class InvoiceReviewDecisionSerializer(serializers.Serializer):
    decision = serializers.ChoiceField(choices=REVIEW_CHOICES)
    reason = serializers.CharField(min_length=1, max_length=500, trim_whitespace=True)
    finding_audit_id = serializers.IntegerField(min_value=1, max_value=9223372036854775807)
    approval_sha256 = serializers.RegexField(r"\A[0-9a-f]{64}\Z")
    observation_id = serializers.UUIDField(format="hex_verbose")
    observation_sha256 = serializers.RegexField(r"\A[0-9a-f]{64}\Z")
    authorization = serializers.CharField(max_length=4096, required=False, write_only=True)


def managed_invoice_intent(job):
    return job.invoice_snapshot.get("operation") == "OPTIONAL_SALES" or "synthetic_claim" in job.reconciliation_details


def _audit_rows(job):
    return job.actions.filter(company_id=job.company_id, connection_id=job.connection_id)


def _finding(job):
    detail = job.reconciliation_details
    rows = _audit_rows(job)
    settled = rows.filter(action=SETTLEMENT_ACTION).order_by("-pk").values_list("pk", flat=True).first()
    observations = rows.filter(action__in=OBSERVATION_ACTIONS).exclude(details__result__outcome="INCOMPLETE_CAPTURE")
    active = observations.filter(pk__gt=settled or 0).exclude(
        details__result__outcome__in=("OPTIONAL_VERIFIED", "REGULAR_VERIFIED"),
    ).order_by("-pk").first()
    if (detail.get("review_observation") != (active.details["result"] if active else None)
        or (detail.get("review_observation_audit_id") is not None
            and (not active or detail["review_observation_audit_id"] != active.pk))):
        raise SyncConflict("The current finding does not match the latest retained review evidence.")
    audit = active or observations.order_by("-pk").first()
    if not audit:
        return None
    return _observation_reference(job, audit)


def _observation_reference(job, audit):
    from .invoice_rehearsal import OBSERVE_OPTIONAL, RECOVER_OPTIONAL, RECOVERY_WINDOW, _verify_creation_receipt

    detail = job.reconciliation_details
    report = audit.details.get("observation") if audit else None
    if not isinstance(report, dict) or canonical_hash(report) != audit.details.get("report_sha256"):
        raise SyncConflict("The retained observation cannot be verified for review.")
    scope = report.get("scope") or {}
    result = audit.details["result"]
    snapshot = job.invoice.approved_tally_snapshot
    approval = snapshot.get("approval_sha256")
    claim = detail.get("synthetic_claim") or {}
    _verify_creation_receipt(job, claim)
    recovery = scope.get("operation") == RECOVER_OPTIONAL
    if recovery and not _audit_rows(job).filter(action=RECOVERY_WINDOW, details__window=scope,
            details__authorization__original_report_sha256=detail.get("report_sha256"),
            details__authorization__original_claim_sha256=canonical_hash(claim)).exists():
        raise SyncConflict("The recovery observation lacks its scoped authorization.")
    excluded = {"operation", "connector_id", "installation_id"} if recovery else {"operation"}
    expected = {"brand_id": job.company_id, "dataset_id": job.invoice.dataset_id, "connection_id": job.connection_id,
                "company_guid": str(job.connection.dataset_observed_guid), "workspace_revision": job.workspace_revision,
                "invoice_id": job.invoice_id, "shipment_id": job.order_id, "job_id": job.pk, "approval_sha256": approval,
                "operation": RECOVER_OPTIONAL if recovery else OBSERVE_OPTIONAL, "observation_id": result.get("observation_id"),
                "voucher_guid": job.tally_voucher_identifier, "master_id": detail.get("master_id")}
    if (not approval or job.invoice.review_status != "APPROVED"
        or job.invoice.dispatch_order_id != job.order_id or job.invoice.customer_id != job.customer_id
        or canonical_hash(snapshot) != canonical_hash(job.invoice_snapshot)
        or approval != canonical_hash({key: value for key, value in snapshot.items() if key != "approval_sha256"})
        or any(scope.get(key) != value for key, value in expected.items())
        or not claim or any(scope.get(key) != value for key, value in claim.items() if key not in excluded)
        or not guid(scope.get("voucher_guid")) or not guid(scope.get("observation_id"))
        or type(scope.get("master_id")) is not int or scope["master_id"] < 1
        or not DispatchInvoiceAudit.objects.filter(invoice_id=job.invoice_id, action="INVOICE_APPROVED",
                                                   details__approval_sha256=approval).exists()
        or not TallyVoucher.objects.filter(pk=detail.get("voucher_id"), connection_id=job.connection_id,
                                          company_id=job.company_id, external_id=scope.get("voucher_guid"),
                                          source_transport="SYNTHETIC").exists()
        or not _audit_rows(job).filter(action="SYNTHETIC_OPTIONAL_READBACK",
                                      details__report_sha256=detail.get("report_sha256")).exists()):
        raise SyncConflict("The observation no longer matches the original approval and verified voucher.")
    reference = {**expected, "finding_audit_id": audit.pk, "observation_sha256": audit.details["report_sha256"]}
    del reference["operation"]
    return reference, report, result


def _safe(value):
    if isinstance(value, str):
        return "".join(character for character in value[:240] if character.isprintable())
    if type(value) is int and abs(value) < 10**20:
        return value
    return None


def _equivalent(key, left, right):
    if isinstance(left, bool) or isinstance(right, bool):
        return type(left) is type(right) and left == right
    if left == right:
        return True
    if left is None or right is None:
        return False
    if key.endswith("_guid"):
        return bool(guid(left) and guid(left) == guid(right))
    if key in {"subtotal", "tax", "discount", "rounding", "total", "quantity_pieces", "actual_quantity", "rate", "amount", "gst_rate"}:
        try:
            # Compare exact decimals without rounding differences out of the approved precision.
            return Decimal(str(left)) == Decimal(str(right))
        except InvalidOperation:
            return False
    if key == "invoice_date" and isinstance(left, str) and isinstance(right, str):
        try:
            normalized = parse_date(left)
            return normalized is not None and normalized == parse_date(right)
        except ValueError:
            return False
    return False


def _retained_row(row):
    if isinstance(row, dict):
        return row
    values = {}
    if isinstance(row, list):
        for item in row:
            if isinstance(item, dict) and isinstance(item.get("field"), str) and isinstance(item.get("value"), str):
                field, value = item["field"], item["value"]
                values[field] = value if field not in values or values[field] == value else None
    return values


def _inventory_row(row, default_ledger):
    row = _retained_row(row)
    if "tally_stock_item_name" in row or "verified_tally_stock_identity" in row:
        return {**row, "stock_guid": row.get("verified_tally_stock_identity"), "stock_name": row.get("tally_stock_item_name"),
                "sales_ledger": row.get("sales_ledger") or default_ledger, "actual_quantity": row.get("quantity_pieces"),
                "actual_unit": row.get("unit")}
    billed = (_safe(row.get("BILLEDQTY")) or "").split(maxsplit=1) if isinstance(row.get("BILLEDQTY"), str) else []
    actual = (_safe(row.get("ACTUALQTY")) or "").split(maxsplit=1) if isinstance(row.get("ACTUALQTY"), str) else []
    rate = (_safe(row.get("RATE")) or "").split("/", 1) if isinstance(row.get("RATE"), str) else [""]
    return {"stock_guid": row.get("STOCKITEMGUID"), "stock_name": row.get("STOCKITEMNAME"),
            "quantity_pieces": billed[0] if billed else None, "actual_quantity": actual[0] if actual else None,
            "rate": rate[0].strip() or None, "unit": billed[1] if len(billed) == 2 else None,
            "actual_unit": actual[1] if len(actual) == 2 else None, "hsn": row.get("GSTHSNNAME"),
            "gst_rate": row.get("GSTRATE"), "amount": row.get("AMOUNT"), "sales_ledger": row.get("LEDGERNAME")}


def _tax_row(row, identities, *, approved=False):
    row = _retained_row(row)
    if isinstance(row.get("ledger"), str):
        return {**row, "ledger_guid": identities.get(row["ledger"]) if approved else row.get("ledger_guid", identities.get(row["ledger"]))}
    return {"ledger": row.get("LEDGERNAME"), "ledger_guid": row.get("LEDGERGUID"), "rate": row.get("TAXRATE"),
            "amount": row.get("AMOUNT")}


def _compare_rows(left, right, fields, identity_key, code, add):
    """Pair exact rows first, then pair unambiguous identities. Keep ambiguous sides distinct."""
    unmatched = []
    right = right.copy()
    for row in left:
        index = next((i for i, other in enumerate(right)
                      if all(_equivalent(key, row.get(key), other.get(key)) for key in fields)), None)
        if index is None:
            unmatched.append(row)
        else:
            right.pop(index)
    for line, row in enumerate(unmatched, 1):
        identity = row.get(identity_key)
        def shares_identity(other):
            return identity and _equivalent(identity_key, identity, other.get(identity_key))

        options = [i for i, other in enumerate(right) if shares_identity(other)]
        unique = sum(bool(shares_identity(other)) for other in unmatched) == 1
        if code == "inventory" and (not unique or len(options) > 1) and row.get("rate") is not None:
            options = [i for i in options if _equivalent("rate", row["rate"], right[i].get("rate"))]
            unique = sum(bool(shares_identity(other) and _equivalent("rate", row["rate"], other.get("rate")))
                         for other in unmatched) == 1
        index = options[0] if unique and len(options) == 1 else (0 if len(unmatched) == len(right) == 1 else None)
        other = right.pop(index) if index is not None else {}
        for key in fields:
            if (key == "actual_quantity" and _equivalent("quantity_pieces", other.get(key), other.get("quantity_pieces"))) or (
                key == "actual_unit" and other.get(key) == other.get("unit")
            ):
                continue
            add(f"{code}.{key}", row.get(key), other.get(key), identity=identity, row=line)
    for line, other in enumerate(right, 1):
        for key in fields:
            add(f"{code}.{key}", None, other.get(key), identity=other.get(identity_key), row=line, unexpected=True)


def invoice_accounting_differences(approved, observed, snapshot):
    differences = []

    def add(code, original, current, *, identity=None, row=None, unexpected=False):
        if len(differences) >= 100 or _equivalent(code.rsplit(".", 1)[-1], original, current):
            return
        differences.append({"field": code, "approved": _safe(original), "observed": _safe(current),
                            "identity": _safe(identity), "row": row, "unexpected": unexpected,
                            "explanation": "The observed value differs from the approval." if current is not None else
                            "The capture lacks a usable observed value.", "required_action": "REVIEW_WITH_ACCOUNTANT"})

    for key in ("reference", "invoice_date", "voucher_type", "voucher_type_guid", "ledger_name", "ledger_guid",
                "representation", "subtotal", "tax", "discount", "rounding", "total"):
        add(key, approved[key], observed.get(key))
    party = observed.get("party_classification")
    for key, value in approved["party_classification"].items():
        add(f"party.{key}", value, party.get(key) if isinstance(party, dict) else None)
    ledgers = {row["name"]: row["guid"] for row in snapshot["approval_facts"]["ledgers"]}
    sales = observed.get("sales_ledger")
    observed_ledgers = ledgers
    if isinstance(sales, list):
        observed_ledgers = {}
        for row in sales[:100]:
            if isinstance(row, dict) and isinstance(row.get("name"), str):
                name, identity = row["name"], row.get("guid")
                observed_ledgers[name] = identity if name not in observed_ledgers or _equivalent(
                    "ledger_guid", observed_ledgers[name], identity) else None
        name = approved["sales_ledger"]
        if name in observed_ledgers:
            add("sales_ledger_guid", ledgers.get(name), observed_ledgers[name], identity=name)
        else:
            add("sales_ledger", name, None)
    else:
        add("sales_ledger", approved["sales_ledger"], sales)
    line_fields = ("stock_guid", "stock_name", "quantity_pieces", "actual_quantity", "rate", "unit", "actual_unit", "hsn",
                   "gst_rate", "amount", "sales_ledger")
    actual_lines = observed.get("lines")
    _compare_rows([_inventory_row(row, approved["sales_ledger"]) for row in approved["lines"]],
                  [_inventory_row(row, approved["sales_ledger"]) for row in (actual_lines[:100] if isinstance(actual_lines, list) else [])
                   if isinstance(row, (dict, list))], line_fields, "stock_guid", "inventory", add)
    old_taxes = [_tax_row(row, ledgers, approved=True) for row in approved["tax_allocations"]]
    names = {row["ledger"] for row in old_taxes}
    tax_guids = {guid(row["ledger_guid"]) for row in old_taxes if guid(row["ledger_guid"])}
    new_taxes = []
    actual_taxes = observed.get("tax_allocations")
    postings = {"party_allocation": [], "sales_allocation": []}
    for value in (actual_taxes[:100] if isinstance(actual_taxes, list) else []):
        row = _tax_row(value, observed_ledgers)
        if row.get("rate") is not None or row.get("ledger") in names or guid(row.get("ledger_guid")) in tax_guids:
            new_taxes.append(row)
        elif row.get("ledger") == approved["sales_ledger"] and approved["representation"] == "ACCOUNTING":
            postings["sales_allocation"].append(row.get("amount"))
        elif row.get("ledger") == approved["ledger_name"]:
            postings["party_allocation"].append(row.get("amount"))
        else:
            add("posting_ledger", None, row.get("ledger"), identity=row.get("ledger_guid"), unexpected=True)
    if isinstance(actual_taxes, list) and (observed.get("posting_rows_unverified") is True
                                          or any(isinstance(row, list) for row in actual_taxes)):
        # A canonical tax-only list omits the validated party and consolidated rows. Raw rows retain them.
        for code, ledger, amount in (("party_allocation", approved["ledger_name"], str(-Decimal(approved["total"]))),
                                     ("sales_allocation", approved["sales_ledger"], approved["subtotal"])):
            if code == "sales_allocation" and approved["representation"] != "ACCOUNTING":
                continue
            amounts = postings[code]
            if len(amounts) != 1:
                add(f"{code}.row_count", 1, len(amounts), identity=ledger)
            if len(amounts) <= 1:
                add(f"{code}.amount", amount, amounts[0] if amounts else None, identity=ledger)
    _compare_rows(old_taxes, new_taxes, ("ledger", "ledger_guid", "rate", "amount"), "ledger_guid", "tax_allocation", add)
    return differences


def _decision_data(audit):
    return {"id": audit.pk, "decided_at": audit.created_at.isoformat(), **audit.details}


def _review_reference(finding):
    reference, report, result = finding
    return {**reference, "observed_at": result.get("observed_at"), "capture_complete": report["capture"].get("complete") is True}


def _current_correction(job, finding, *, locked=False):
    from .company_lifecycle import LIFETIME
    from .invoice_rehearsal import _classify_observation, _observation_voucher

    if (not finding or job.status != "NEEDS_REVIEW" or finding[2]["outcome"] != "ACCOUNTING_DISCREPANCY"
        or not job.reconciliation_details.get("creation_receipt")):
        return None
    finding_id = finding[0]["finding_audit_id"]
    decision = _audit_rows(job).filter(action=REVIEW_ACTION, pk=job.reconciliation_details.get("review_decision_id"),
                                      details__evidence=_review_reference(finding)).first()
    if not decision or decision.details["decision"] not in {"KEEP_INVESTIGATING", "REQUEST_TALLY_CORRECTION"}:
        return None
    # An expired, unreported window still superseded the prior capture.
    if job.reconciliation_details.get("observation_window"):
        return None
    now = timezone.now()
    audit = _audit_rows(job).filter(action__in=OBSERVATION_ACTIONS, pk__gt=finding_id).order_by("-pk").first()
    if not audit or now - audit.created_at > LIFETIME:
        return None
    reference, report, result = _observation_reference(job, audit)
    scope = report["scope"]
    if (scope.get("finding_audit_id") != finding_id or result["outcome"] not in {"OPTIONAL_VERIFIED", "REGULAR_VERIFIED"}
        or parse_datetime(scope["issued_at"]) < max(parse_datetime(finding[2]["observed_at"]), decision.created_at)):
        return None
    connectors = TallyAgent.objects.filter(connection_id=job.connection_id, identifier=scope["connector_id"], is_active=True,
                                         is_preparation_only=False, revoked_at__isnull=True, registered_at__isnull=False)
    current = (connectors.select_for_update() if locked else connectors).first()
    if not current or not current.token_hash or credential_fingerprint(current) != audit.details.get("credential_sha256"):
        return None
    if CompanyIdentityEvidence.objects.filter(challenge__brand_id=job.company_id, challenge__connection_id=job.connection_id,
            challenge__workspace_revision=job.workspace_revision, decision=CompanyIdentityEvidence.Decision.MISMATCH,
            observed_at__gte=parse_datetime(scope["issued_at"])).exists():
        return None
    if locked:
        voucher, _ = _observation_voucher(job, require_receipt=True)
        if _classify_observation(job, voucher, job.invoice_snapshot, report["capture"])[0] != result["outcome"]:
            return None
    return audit, decision, reference, result, report["capture"]["candidates"][0]["accounting"]


def _claim_provenance(job):
    details = job.reconciliation_details
    return {"original_claim_sha256": canonical_hash(details["synthetic_claim"]),
            "original_receipt_report_sha256": details["report_sha256"]}


def _settlement_scope(job, finding, correction):
    audit, decision, observed, _, _ = correction
    return {"finding": finding[0], "correction": {**observed, "observation_audit_id": audit.pk},
            "review_decision_id": decision.pk, **_claim_provenance(job)}


def authorize_invoice_settlement(*, brand_id, job_id, approver_id, reviewer_id):
    """Internal synthetic approval from a separate authorized reviewer. No API issues it."""
    from .company_lifecycle import _grant, _locked_admin
    from .invoice_rehearsal import _require_disposable_database

    _require_disposable_database()
    if approver_id == reviewer_id:
        raise ValidationError("Settlement requires a separate authorized approver.")
    with commercial_operation(brand_id) as context:
        brand, approver = _locked_admin(brand_id, approver_id)
        _, reviewer = _locked_admin(brand_id, reviewer_id)
        job = TallyInvoiceSyncJob.objects.select_related("invoice", "connection").select_for_update(of=("self", "invoice")).filter(
            pk=job_id, company=brand, invoice__dataset_id=context.dataset_id, workspace_revision=context.provenance,
            connection__in=operational_connections(brand_id, context=context), invoice_snapshot__operation="OPTIONAL_SALES",
        ).first()
        if not job or not context.managed or context.mode != "TALLY":
            raise ValidationError("The invoice is outside the active Tally workspace.")
        finding = _finding(job)
        correction = _current_correction(job, finding, locked=True)
        if not correction:
            raise SyncConflict("Fresh complete correction evidence and a recorded review are required.")
        return _grant(SETTLEMENT_PURPOSE, brand, reviewer, approver_id=approver.pk, **_settlement_scope(job, finding, correction))


def _settle_correction(job, actor, requested, token):
    from .company_lifecycle import _locked_admin, _open_grant
    from .invoice_rehearsal import _notify_invoice_finding, _observation_voucher

    grant, brand, _ = _open_grant(token, actor.pk, SETTLEMENT_PURPOSE)
    if (brand.pk != job.company_id or grant["finding"]["job_id"] != job.pk or grant["approver_id"] == actor.pk
        or any(grant["finding"].get(key) != requested[key] for key in
               ("finding_audit_id", "approval_sha256", "observation_id", "observation_sha256"))):
        raise SyncConflict("The settlement authorization does not match the exact finding.")
    _locked_admin(job.company_id, grant["approver_id"])
    digest = canonical_hash({"actor_id": actor.pk, "operation_id": grant["operation_id"], **requested})
    rows = _audit_rows(job).filter(action=SETTLEMENT_ACTION)
    consumed = TallyInvoiceSyncAction.objects.filter(company=brand, action=SETTLEMENT_ACTION,
                                                   details__operation_id=grant["operation_id"]).first()
    if consumed:
        recorded = consumed.details
        if (consumed.job_id == job.pk and recorded.get("decision_sha256") == digest and (
            recorded["authorization_sha256"] == canonical_hash(grant) if "authorization_sha256" in recorded else
            all(recorded.get(key) == grant.get(key) for key in ("correction", "review_decision_id", "approver_id", "authorized_at"))
        )):
            return _decision_data(consumed)
        raise SyncConflict("That settlement operation has already been consumed with different evidence.")
    if rows.filter(details__evidence__finding_audit_id=requested["finding_audit_id"]).exists():
        raise SyncConflict("This finding already has a different settlement decision.")
    finding = _finding(job)
    correction = _current_correction(job, finding, locked=True)
    if not correction or any(grant.get(key) != value for key, value in _settlement_scope(job, finding, correction).items()):
        raise SyncConflict("Correction evidence is stale or incomplete. Retrieve the current finding.")
    _, decision, reference, result, _ = correction
    voucher, _ = _observation_voucher(job, require_receipt=True)
    optional = result["outcome"] == "OPTIONAL_VERIFIED"
    previous = job.status
    job.status = "OPTIONAL_PENDING" if optional else "SYNCED"
    job.voucher_state = "OPTIONAL_PENDING" if optional else "REGULAR_VERIFIED"
    job.reconciliation_status = "OPTIONAL_PENDING" if optional else "VERIFIED"
    job.tally_voucher_number = result["observed_number"]
    job.error_code = job.error_message = ""
    audit = rows.create(job=job, company_id=job.company_id, connection_id=job.connection_id, actor=actor,
        action=SETTLEMENT_ACTION, previous_status=previous, new_status=job.status, details={
            "evidence": finding[0], "correction": {**reference, "observation_audit_id": correction[0].pk},
            "review_decision_id": decision.pk, "decision": requested["decision"], "reason": requested["reason"],
            "actor_id": actor.pk, "approver_id": grant["approver_id"], "authority": SETTLEMENT_PURPOSE,
            "operation_id": grant["operation_id"], "authorized_at": grant["authorized_at"],
            "outcome": "VERIFIED_CORRECTION", "decision_sha256": digest, "authorization_sha256": canonical_hash(grant),
            **_claim_provenance(job),
        })
    details = job.reconciliation_details
    for key in ("review_observation", "review_observation_audit_id", "review_decision_id"):
        details.pop(key, None)
    details["last_settlement_id"] = audit.pk
    voucher.is_optional, voucher.voucher_number = optional, job.tally_voucher_number
    voucher.last_seen_at = parse_datetime(result["observed_at"])
    voucher.save(update_fields=["is_optional", "voucher_number", "last_seen_at", "updated_at"])
    job.save(update_fields=["status", "voucher_state", "reconciliation_status", "reconciliation_details",
                            "tally_voucher_number", "error_code", "error_message", "updated_at"])
    from .incidents import enqueue_work

    if not enqueue_work(job.company_id, "invoice", job.invoice_id):
        notice = {"brand_id": job.company_id, "dataset_id": job.invoice.dataset_id, "workspace_revision": job.workspace_revision}
        transaction.on_commit(lambda: _notify_invoice_finding(job.pk, audit.pk, notice, "Invoice correction settled"), robust=True)
    return _decision_data(audit)


def invoice_review_evidence(job):
    from .invoice_rehearsal import observation_accounting

    finding = _finding(job)
    outcome = job.error_code or job.voucher_state
    result, reference, differences, decision = {}, None, [], None
    available = []
    shipment_quantities_observed = False
    if finding:
        reference, report, result = finding
        outcome = result["outcome"]
        capture = report["capture"]
        candidates = capture.get("candidates") or []
        observed = candidates[0].get("accounting") if len(candidates) == 1 else None
        if (outcome in {"ACCOUNTING_DISCREPANCY", "OPTIONAL_VERIFIED", "REGULAR_VERIFIED"}
            and isinstance(observed, dict) and job.invoice_snapshot.get("invoice_representation") == "INVENTORY"
            and observed.get("representation") == "INVENTORY" and observed.get("lines")):
            shipment_quantities_observed = True
        if len(candidates) == 1 and outcome in {"ACCOUNTING_DISCREPANCY", "INCOMPLETE_VOUCHER_EVIDENCE"}:
            approved = observation_accounting(job.invoice.approved_tally_snapshot)
            if isinstance(observed, dict):
                differences = invoice_accounting_differences(approved, observed, job.invoice.approved_tally_snapshot)
        if job.reconciliation_details.get("review_observation") and job.status == "NEEDS_REVIEW":
            available = ["KEEP_INVESTIGATING"]
            if outcome == "ACCOUNTING_DISCREPANCY":
                available.append("REQUEST_TALLY_CORRECTION")
            prior = _audit_rows(job).filter(action=REVIEW_ACTION, details__evidence__finding_audit_id=reference["finding_audit_id"]).first()
            if prior:
                decision, available = _decision_data(prior), []
        reference = _review_reference(finding)
    classification = "NUMBER_UNVERIFIED" if outcome == "REGULAR_VERIFIED" and not result.get("number_verified", True) else outcome
    blocked = ({"ACCEPT_ACCOUNTING_DIFFERENCE": "acceptance_policy_required",
                "RESOLVE_VERIFIED_CORRECTION": "correction_verification_required"}
               if job.status == "NEEDS_REVIEW" else {})
    correction = _current_correction(job, finding)
    corrected = None
    if correction:
        audit, _, observed, verification, accounting = correction
        corrected = {"evidence": {**observed, "observation_audit_id": audit.pk}, "observed_at": verification["observed_at"],
                     "observed_number": verification["observed_number"], "outcome": verification["outcome"],
                     "subtotal": accounting["subtotal"], "tax": accounting["tax"], "total": accounting["total"],
                     "quantity_pieces": sum(row["quantity_pieces"] for row in accounting["lines"])
                     if accounting["representation"] == "INVENTORY" else None}
        blocked["RESOLVE_VERIFIED_CORRECTION"] = "settlement_authorization_required"
    settled = _audit_rows(job).filter(action=SETTLEMENT_ACTION, pk=job.reconciliation_details.get("last_settlement_id")).first()
    return {"invoice_number": job.invoice_number, "observed_number": result.get("observed_number", ""),
            "provider_number_verified": result.get("number_verified"),
            "voucher_state": job.voucher_state, "reconciliation_status": job.reconciliation_status,
            "classification": classification, "observed_optional": result.get("observed_optional"),
            "instruction": REVIEW_INSTRUCTIONS.get(classification, "Inspect the retained observation."),
            "representation": job.invoice_snapshot.get("invoice_representation"),
            "shipment_quantities_observed": shipment_quantities_observed,
            "evidence": reference, "differences": differences, "available_decisions": available,
            "blocked_decisions": blocked, "decision": decision, "correction": corrected,
            "settlement": _decision_data(settled) if settled else None}


def record_invoice_review(job, actor_id, payload):
    from .company_lifecycle import _locked_admin
    from .invoice_rehearsal import _require_disposable_database

    _require_disposable_database()
    _, actor = _locked_admin(job.company_id, actor_id)
    if payload["decision"] == "ACCEPT_ACCOUNTING_DIFFERENCE":
        raise ValidationError({"code": "acceptance_policy_required", "detail": "Accounting acceptance requires an approved policy and authority."})
    requested = {key: value for key, value in payload.items() if key != "authorization"}
    requested["observation_id"] = str(payload["observation_id"])
    if payload["decision"] == "RESOLVE_VERIFIED_CORRECTION":
        if not payload.get("authorization"):
            raise ValidationError({"code": "correction_verification_required", "detail": "A verified correction requires a separate authorization."})
        return _settle_correction(job, actor, requested, payload["authorization"])
    digest = canonical_hash({"actor_id": actor.pk, **requested})
    audits = _audit_rows(job).filter(action=REVIEW_ACTION)
    replay = audits.filter(details__decision_sha256=digest).first()
    if replay:
        return _decision_data(replay)
    review = invoice_review_evidence(job)
    evidence = review["evidence"]
    if (not evidence or not job.reconciliation_details.get("review_observation") or job.status != "NEEDS_REVIEW"
        or any(evidence.get(key) != requested[key] for key in ("finding_audit_id", "approval_sha256", "observation_id", "observation_sha256"))):
        raise SyncConflict("The review finding changed. Retrieve current evidence before deciding.")
    if review["decision"]:
        raise SyncConflict("A different decision is already recorded for this evidence.")
    if requested["decision"] not in review["available_decisions"]:
        raise ValidationError({"code": "decision_not_supported", "detail": "This finding requires investigation before requesting a correction."})
    audit = audits.create(job=job, company_id=job.company_id, connection_id=job.connection_id, actor=actor,
        action=REVIEW_ACTION, previous_status=job.status, new_status=job.status, details={
            "evidence": evidence, "decision": requested["decision"], "reason": requested["reason"],
            "actor_id": actor.pk, "authority": "BRAND_ADMIN_INVESTIGATION", "outcome": "UNRESOLVED", "decision_sha256": digest,
            **_claim_provenance(job),
        })
    job.reconciliation_details = {**job.reconciliation_details, "review_decision_id": audit.pk}
    job.save(update_fields=["reconciliation_details", "updated_at"])
    return _decision_data(audit)
