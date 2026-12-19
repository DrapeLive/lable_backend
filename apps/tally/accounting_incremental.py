"""Company-wide synthetic voucher windows on the verified financial capture path."""

import json
from datetime import datetime
from itertools import pairwise
from typing import NamedTuple

from django.conf import settings
from django.db.models import Subquery
from django.db.models.fields.json import KeyTextTransform
from rest_framework.exceptions import PermissionDenied, ValidationError

from .connection_lifecycle import guid
from .master_sync import MAX_BYTES, _digest, _identity, _int
from .models import TallyFinancialCheckpoint, TallyVoucherVersion
from .operating_scope import operating_context

WINDOW = "incremental"
ADMISSION = "synthetic_accounting"
PROFILE = "SYNTHETIC_VOUCHER_V1"
CATEGORIES = {"SALES", "RECEIPT", "PAYMENT", "CREDIT_NOTE", "DEBIT_NOTE"}


def require_synthetic(connection, actor):
    from .financial_capture import _registered_connector
    from .invoice_rehearsal import _require_disposable_database

    if not getattr(settings, "TALLY_SYNTHETIC_ACCOUNTING_ENABLED", False):
        raise PermissionDenied("The installed provider has no verified incremental accounting profile.")
    _require_disposable_database(financial=True)
    _registered_connector(connection, actor)


def checkpoint(connection_id, revision):
    return TallyFinancialCheckpoint.objects.filter(connection_id=connection_id, workspace_revision=revision
                                                  ).select_related("baseline", "publication").first()


def contract(connection, actor, data, capture):
    require_synthetic(connection, actor)
    raw = capture[WINDOW]
    fields = {"profile", "scope", "epoch", "window", "strategy", "previous", "lower", "upper",
              "page_digest", "coverage_count", "coverage_digest"}
    if (set(raw) != fields or raw["profile"] != PROFILE or raw["scope"] != "COMPANY_ALL_DATES"
            or raw["strategy"] not in ("FULL", "NATIVE", "FINGERPRINT")
            or capture["transport"] != "XML" or capture["completeness"] != "COMPLETE"
            or set(capture["voucher_categories"]) != CATEGORIES or not data.get("sync_request_id")
            or not data.get("sync_id")):
        raise ValidationError("Incremental accounting requires a complete, admitted company-wide source fixture.")
    lower, upper = _int(raw["lower"]), _int(raw["upper"])
    if lower > upper or (raw["strategy"] == "FULL" and lower != 0):
        raise ValidationError("Invalid accounting source bounds.")
    scope = operating_context(connection.company_id)
    return {**raw, "epoch": _identity(raw["epoch"]), "window": _identity(raw["window"]),
            "previous": _identity(raw["previous"]) if raw["previous"] is not None else None,
            "page_digest": _digest(raw["page_digest"]), "coverage_digest": _digest(raw["coverage_digest"]),
            "coverage_count": _int(raw["coverage_count"], 1_000_000),
            "source": {"profile": PROFILE, "scope": raw["scope"], "normalization": 1, "component": "VOUCHER_HISTORY",
                       "brand": connection.company_id, "dataset": connection.dataset_id,
                       "company_guid": str(connection.dataset_observed_guid), "epoch": _identity(raw["epoch"]),
                       "workspace_revision": scope.provenance}}


def validate_previous(run, window):
    from .services import SyncConflict

    current = checkpoint(run.connection_id, run.workspace_revision)
    if window["previous"] != (str(current.publication.sync_id) if current else None):
        raise SyncConflict("The voucher checkpoint changed. Read the committed publication.")
    if current and run.source_snapshot_at <= current.publication.source_snapshot_at:
        raise SyncConflict("Accounting observation precedes the committed window.")
    compatible = current and current.source == window["source"]
    if window["strategy"] == "FULL":
        if compatible and window["upper"] < current.cursor:
            raise SyncConflict("A regressed cursor requires verified source reset evidence.")
        if current and not compatible:
            # A restored company can reuse its GUID. Pin the reset to the reviewed synthetic manifest.
            approval = getattr(settings, "TALLY_SYNTHETIC_ACCOUNTING_REBASELINE_APPROVAL", None)
            expected = {key: window[key] for key in ("previous", "source", "upper", "coverage_count",
                                                     "coverage_digest", "page_digest")}
            if approval != expected or window["source"] != {**current.source, "epoch": window["source"]["epoch"]}:
                raise SyncConflict("A restored accounting source requires an explicitly approved full baseline.")
    elif not compatible or current.cursor != window["lower"]:
        raise SyncConflict("Accounting source or cursor changed. A complete baseline is required.")
    return current


def current_versions(current):
    """One immutable version per GUID in the current baseline's epoch."""
    return TallyVoucherVersion.objects.filter(
        run__connection_id=current.connection_id, run__workspace_revision=current.workspace_revision,
        run__source_snapshot_at__gte=current.baseline.source_snapshot_at,
        run__source_snapshot_at__lte=current.publication.source_snapshot_at,
        run__status__in=("COMPLETED", "SUPERSEDED"),
        run__snapshot__reconciliation__financial_capture__incremental__epoch=current.source["epoch"],
        run__snapshot__reconciliation__verified=True,
    ).order_by("external_id", "-run__source_snapshot_at", "-pk").distinct("external_id")


def _hash(value):
    from .services import canonical_hash

    return canonical_hash(value)


def fingerprint(row):
    # Child identities are scoped to the complete voucher version.
    content = {key: value for key, value in row.items() if key not in {"alter_id", "change_marker"}}
    postings = []
    for posting in content["postings"]:
        postings.append({**posting, "allocations": sorted(posting["allocations"], key=lambda item: item["source_id"])})
    content["postings"] = sorted(postings, key=lambda item: item["posting_guid"])
    return _hash(content)


def passport(version):
    data = version.evidence
    return [data["incremental_hash"], data["alter_id"]]


class VoucherRevision(NamedTuple):
    party_ledger_id: int
    customer_id: int
    disposition: str
    master_id: int
    alter_id: int
    incremental_hash: str | None
    observed_at: datetime | None = None


def revision_of(row):
    data = row.evidence
    return VoucherRevision(row.party_ledger_id, row.customer_id, row.disposition, data["master_id"],
                           data["alter_id"], data.get("incremental_hash"))


def revision_index(rows):
    # Full refresh replaces all effective details. Only the old identity and revision are needed.
    fields = rows.annotate(
        revision_master_id=KeyTextTransform("master_id", "evidence"),
        revision_alter_id=KeyTextTransform("alter_id", "evidence"),
        revision_hash=KeyTextTransform("incremental_hash", "evidence"),
    ).values_list("external_id", "party_ledger_id", "customer_id", "disposition", "revision_master_id",
                  "revision_alter_id", "revision_hash", "run__source_snapshot_at")
    return {key: VoucherRevision(ledger, customer, disposition, int(master), int(alter), fingerprint, at)
            for key, ledger, customer, disposition, master, alter, fingerprint, at in fields.iterator(chunk_size=2000)}


def checkpoint_page(connection, revision, publication, after):
    state = checkpoint(connection.pk, revision)
    if not state:
        if publication or after:
            raise ValidationError("There is no committed financial checkpoint.")
        return {"checkpoint": None}
    result = {"checkpoint": {"baseline": str(state.baseline.sync_id), "publication": str(state.publication.sync_id),
                            "cursor": state.cursor, "source": state.source, "record_count": state.record_count,
                            "manifest_digest": state.manifest_digest}}
    if publication is not None:
        from .services import SyncConflict

        if str(state.publication.sync_id) != _identity(publication):
            raise SyncConflict("The financial fingerprint baseline changed during traversal.")
        ids = current_versions(state)
        if after:
            ids = ids.filter(external_id__gt=_identity(after))
        # Select the bounded identity page before decoding each winner's evidence.
        rows = list(TallyVoucherVersion.objects.filter(pk__in=Subquery(ids.values("pk")[:501]))
                    .order_by("external_id").values_list("external_id", "evidence__incremental_hash", "evidence__alter_id"))
        result.update(fingerprints={key: [digest, version] for key, digest, version in rows[:500]},
                      next=rows[499][0] if len(rows) > 500 else None)
    return result


def validate_page(run, capture, data, wire):
    from .services import SyncConflict

    window = capture[WINDOW]
    expected = ("window", "lower", "upper", "terminal")
    if (any(key not in data for key in expected) or str(data["window"]) != window["window"]
            or data["lower"] != window["lower"] or data["upper"] != window["upper"]
            or data["terminal"] != (data["batch_index"] == run.expected_voucher_batches - 1)
            or len(json.dumps(wire, ensure_ascii=False).encode("utf-8")) > MAX_BYTES):
        raise ValidationError("Financial page bounds, terminal proof or size differ from its source window.")
    if not data["terminal"] and not (data["vouchers"] or data["bills"]):
        raise ValidationError("Only a terminal accounting page can be empty.")
    if run.received_voucher_batches != data["batch_index"]:
        raise SyncConflict("Recover from the first unreceived financial page.")
    if len(wire["vouchers"]) != len(data["vouchers"]):
        raise ValidationError("Accounting detail differs from its declared transport.")


def verify_master_dependencies(run, ledgers, versions):
    from .models import TallyVoucherType
    from .stock_mapping import current_master_run, seen_in_master_run, verified_master_baseline

    baseline = current_master_run(run.connection, operating_context(run.company_id))
    if not verified_master_baseline(baseline):
        raise ValidationError("Accounting requires a fresh verified master baseline in this technical generation.")
    for ledger in ledgers.values():
        if not seen_in_master_run(ledger, baseline) or not seen_in_master_run(ledger.parent_group, baseline):
            raise ValidationError("A referenced posting ledger or group lacks current master evidence.")
    keys = {guid(row.evidence.get("voucher_type_guid")) for row in versions}
    if None in keys:
        raise ValidationError("Every voucher requires its stable master type GUID.")
    from .connection_lifecycle import normalized_guid

    types = {}
    if keys:
        for row in TallyVoucherType.objects.filter(company_id=run.company_id, connection_id=run.connection_id
                ).alias(native=normalized_guid("external_id")).filter(native__in=[key.hex for key in keys]):
            key = guid(row.external_id)
            if key in types or not seen_in_master_run(row, baseline):
                raise ValidationError("A voucher type is ambiguous or lacks current master evidence.")
            types[key] = row.name
    if any(types.get(guid(row.evidence["voucher_type_guid"])) != row.evidence["voucher_type"] for row in versions):
        raise ValidationError("A voucher's type does not match the verified master identity.")


def verify_window(run, window, versions, *, has_bills=False):
    current = validate_previous(run, window)
    if _hash(list(run.voucher_batches.order_by("batch_index").values_list("payload_hash", flat=True))) != window["page_digest"]:
        raise ValidationError("Accounting terminal manifest differs from staged receipt hashes.")
    positions = [(row.evidence.get("change_marker"), row.external_id) for row in versions]
    native = window["strategy"] == "NATIVE"
    for marker, _ in positions:
        if marker is None or (native and not window["lower"] < marker <= window["upper"]) or (not native and marker != 0):
            raise ValidationError("An accounting record is outside its source bounds.")
    if any(first >= second for first, second in pairwise(positions)):
        raise ValidationError("Accounting records must follow exact source marker and GUID ordering.")
    if native and not versions:
        if current.record_count != window["coverage_count"] or window["coverage_digest"] != _hash({}):
            raise ValidationError("Empty accounting evidence does not match the committed coverage.")
        return current, {}
    rows = current_versions(current) if current else None
    full = window["strategy"] == "FULL"
    if not full and not native and not versions and not has_bills:
        # A no-change fingerprint window needs the complete census of passports only.
        keys = rows.values_list("external_id", "evidence__incremental_hash", "evidence__alter_id")
        passports = {key: [digest, revision] for key, digest, revision in keys.iterator(chunk_size=2000)}
        if len(passports) != window["coverage_count"] or _hash(passports) != window["coverage_digest"]:
            raise ValidationError("Accounting detail and committed coverage do not reconcile.")
        return current, {}
    # Reuse immutable versions for fingerprints. The checkpoint itself stays constant size.
    prior = {}
    if rows is not None:
        prior = revision_index(rows) if full else {row.external_id: row for row in rows.iterator(chunk_size=500)}
    uploaded = {row.external_id: row for row in versions}
    if full and prior.keys() - uploaded.keys():
        raise ValidationError("A complete refresh omitted a known voucher without explicit retirement evidence.")
    effective = uploaded if full else {**prior, **uploaded}
    fingerprinted = uploaded if native else effective
    if (len(effective) != window["coverage_count"]
            or _hash({key: passport(row) for key, row in fingerprinted.items()}) != window["coverage_digest"]):
        raise ValidationError("Accounting detail and committed coverage do not reconcile.")
    return current, prior


def advance(run, window, current):
    TallyFinancialCheckpoint.objects.update_or_create(
        connection=run.connection, workspace_revision=run.workspace_revision,
        defaults={"baseline": run if window["strategy"] == "FULL" else current.baseline,
                  "publication": run, "source": window["source"], "cursor": window["upper"],
                  "record_count": window["coverage_count"], "manifest_digest": window["coverage_digest"]},
    )
