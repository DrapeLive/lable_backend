"""Stage voucher evidence on the existing sync run and publish under its Brand lock."""

import json
import re
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal

from django.db import connection
from django.db.models import Exists, F, Func, JSONField, OuterRef, Q, Sum, TextField, Value
from django.db.models.functions import Cast, Lower
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.business.datasets import commercial_operation, operating_context
from .connection_lifecycle import guid, normalized_guid
from .financial_capture import (FINANCIAL, SUPPLIER_PAYABLES, _verified_customer, check_capture_scope, financial_ledger_authority,
                                financial_snapshots, verified_capture_customers)
from .models import (
    TallyBillOutstanding, TallyInvoiceSyncJob, TallyLedger, TallyOutstandingSnapshot, TallySyncRun,
    TallyVoucher, TallyVoucherBatch, TallyVoucherBillAllocation, TallyVoucherEntry, TallyVoucherVersion,
)
from .operating_scope import require_operational_connection


HISTORY = "VOUCHER_HISTORY"
VERIFIED_SOURCE = "FINANCE"
HEADER = ("alter_id", "voucher_number", "voucher_date", "voucher_type", "reference_number", "party_ledger_name",
          "is_optional", "is_cancelled", "narration", "source_transport", "raw_xml")
BILL_CLASSES = {"NEW_BILL", "AGAINST_BILL", "REVERSAL"}
DEBIT_CATEGORIES = {"SALES", "PAYMENT", "DEBIT_NOTE"}


def _json(data):
    return json.loads(json.dumps(data, default=str))


def _invalid(code, message):
    raise ValidationError({"code": code, "detail": message})


def _identity(value):
    key = str(guid(value) or value)
    return key.lower() if _compound(key) else key


def _compound(key):
    return len(key) == 45 and guid(key[:36]) and re.fullmatch(r"-[0-9a-fA-F]{8}", key[36:])


def _find_vouchers(run, identities):
    stable = {guid(key).hex for key in identities if guid(key)}
    compound = {key.lower() for key in identities if _compound(key)}
    rows = TallyVoucher.objects.filter(company_id=run.company_id, connection_id=run.connection_id
        ).alias(native=normalized_guid("external_id"), compound=Lower("external_id")).filter(
            Q(external_id__in=identities) | Q(native__in=stable) | Q(compound__in=compound)).annotate(
            has_retained_version=Exists(TallyVoucherVersion.objects.filter(voucher_id=OuterRef("pk"))))
    result = {}
    for row in rows:
        key = _identity(row.external_id)
        if key in result:
            _invalid("voucher_identity_unverified", "Multiple local vouchers share the same source identity.")
        result[key] = row
    return result


def _protected_references(run):
    scope = Q(connection_id=run.connection_id)
    if run.connection.dataset_id is not None:
        scope |= Q(connection__dataset_id=run.connection.dataset_id)
    return TallyVoucher.objects.filter(scope, company_id=run.company_id, source_transport="SYNTHETIC")


def _guard_generic(run, vouchers):
    from .services import SyncConflict

    protected = list(_protected_references(run).values_list("external_id", "reference_number"))
    ids = {_identity(key) for key, _ in protected}
    references = {ref for _, ref in protected if ref}
    ids.update(_identity(key) for key in TallyVoucher.objects.filter(connection=run.connection,
        source_transport=VERIFIED_SOURCE).values_list("external_id", flat=True))
    for item in vouchers:
        if item.get("source_transport") in ("SYNTHETIC", VERIFIED_SOURCE):
            raise ValidationError("This voucher source is reserved for isolated verified capture.")
        if _identity(item["external_id"]) in ids or item.get("reference_number") in references:
            raise SyncConflict("A verified invoice voucher requires its scoped read-only observation.")


def _stage(run, index, items, payload, bills=()):
    from .services import SyncConflict, canonical_hash

    if not 0 <= index < run.expected_voucher_batches:
        raise ValidationError({"batch_index": "Batch index is outside the expected voucher range."})
    digest = canonical_hash(payload)
    existing = run.voucher_batches.filter(batch_index=index).first()
    if existing:
        if existing.payload_hash != digest:
            raise SyncConflict("This voucher batch index was already uploaded with different data.")
        return {"duplicate": True, "batch_index": index}
    if run.status != "RUNNING":
        raise SyncConflict("This sync is not accepting uploads.")
    ids = [row.external_id for row in items]
    if len(ids) != len(set(ids)) or run.voucher_versions.filter(external_id__in=ids).exists():
        _invalid("voucher_identity_unverified", "Each source voucher identity must occur once per capture.")
    if run.received_voucher_count + len(items) > run.total_voucher_count:
        raise ValidationError("Voucher count exceeds the declared capture.")
    if bills:
        snapshot = bills[0].snapshot
        keys = [bill.source_identity for bill in bills]
        if len(keys) != len(set(keys)) or snapshot.bills.filter(source_identity__in=keys).exists():
            _invalid("bill_identity_unverified", "A native bill identity occurs more than once for its ledger.")
        if snapshot.bills.count() + len(bills) > snapshot.reconciliation[FINANCIAL]["bill_count"]:
            raise ValidationError("Bill count exceeds the declared capture.")
        TallyBillOutstanding.objects.bulk_create(bills)
    TallyVoucherVersion.objects.bulk_create(items)
    TallyVoucherBatch.objects.create(run=run, batch_index=index, record_count=len(items), payload_hash=digest)
    run.received_voucher_batches += 1
    run.received_voucher_count += len(items)
    run.save(update_fields=["received_voucher_batches", "received_voucher_count", "updated_at"])
    return {"duplicate": False, "batch_index": index, "received_voucher_batches": run.received_voucher_batches,
            "received_voucher_count": run.received_voucher_count}


def stage_generic_vouchers(run, index, items):
    from .services import SyncConflict

    with commercial_operation(run.company_id):
        run = TallySyncRun.objects.select_for_update().get(pk=run.pk)
        require_operational_connection(run.connection)
        if run.workspace_revision != operating_context(run.company_id).provenance:
            raise SyncConflict("This sync run belongs to a previous workspace revision.")
        if hasattr(run, "snapshot") and FINANCIAL in run.snapshot.reconciliation:
            raise SyncConflict("A financial capture cannot contain generic vouchers.")
        _guard_generic(run, items)
        versions = [TallyVoucherVersion(run=run, external_id=_identity(item["external_id"]),
                        disposition="LEGACY", evidence=_json(item)) for item in items]
        return _stage(run, index, versions, items)


def _staged(run, *, load_relations=True, stream=False):
    from .services import SyncConflict

    indexes = set(run.voucher_batches.values_list("batch_index", flat=True))
    missing = sorted(set(range(run.expected_voucher_batches)) - indexes)
    if missing:
        raise ValidationError({"detail": f"Missing voucher batches: {missing}.", "missing_voucher_batches": missing})
    rows = run.voucher_versions.order_by("pk")
    if load_relations:
        rows = rows.select_related("party_ledger", "customer")
    records = run.voucher_batches.aggregate(count=Sum("record_count"))["count"] or 0
    if stream:
        if records != run.total_voucher_count or rows.count() != records:
            raise SyncConflict("Voucher evidence does not match the declared capture. Start a fresh run.")
        return rows
    versions = list(rows.iterator(chunk_size=500))
    if len(versions) != run.total_voucher_count or records != len(versions):
        raise SyncConflict("Voucher evidence does not match the declared capture. Start a fresh run.")
    return versions


def _archive_projection(voucher):
    if voucher.pk and not voucher.has_retained_version:
        entries = list(voucher.entries.prefetch_related("bill_allocations"))
        data = {key: getattr(voucher, key) for key in HEADER}
        data["entries"] = [{
            **{key: getattr(entry, key) for key in ("ledger_id", "ledger_name", "amount", "is_deemed_positive",
                                                    "bill_name", "bill_credit_period", "due_date", "id")},
            "bill_allocations": list(entry.bill_allocations.values("id", "bill_name", "bill_type", "amount")),
        } for entry in entries]
        TallyVoucherVersion.objects.create(voucher=voucher, external_id=_identity(voucher.external_id),
                                          disposition="LEGACY", evidence=_json(data))


def _projection(run, version, voucher, header, *, projection_batch=None):
    if voucher is None:
        voucher = TallyVoucher(company_id=run.company_id, connection_id=run.connection_id, external_id=version.external_id)
    _archive_projection(voucher)
    changed = []
    for field in HEADER:
        if field in header:
            value = header[field]
            if projection_batch is not None and field == "voucher_date" and isinstance(value, str):
                value = date.fromisoformat(value)
            if projection_batch is not None and voucher.pk and getattr(voucher, field) != value:
                changed.append(field)
            setattr(voucher, field, value)
    voucher.sync_run = run
    voucher.last_seen_at = timezone.now() if projection_batch is None else projection_batch[2]
    if projection_batch is None:
        voucher.save()
    elif voucher.pk is None:
        projection_batch[0].append(voucher)
    else:
        voucher.updated_at = voucher.last_seen_at
        projection_batch[1][tuple(changed)].append(voucher)
    return voucher


def _bulk_update_batches(model, rows, fields, size):
    # Django prepares CASE expressions for every object passed to a single bulk_update call.
    for start in range(0, len(rows), size):
        model.objects.bulk_update(rows[start:start + size], fields)


def _link_published_versions(run, versions):
    if connection.vendor != "postgresql":
        _bulk_update_batches(TallyVoucherVersion, versions, ("voucher",), 500)
        return
    with connection.cursor() as cursor:
        for offset in range(0, len(versions), 2000):
            batch = versions[offset:offset + 2000]
            # A newly bulk-created projection now has its primary key.
            voucher_ids = [row.voucher.pk if row.voucher is not None else None for row in batch]
            cursor.execute("""
                UPDATE tally_tallyvoucherversion AS version
                SET voucher_id = linked.voucher_id
                FROM unnest(%s::bigint[], %s::bigint[]) AS linked(version_id, voucher_id)
                WHERE version.id = linked.version_id AND version.run_id = %s
                  AND version.voucher_id IS DISTINCT FROM linked.voucher_id
            """, ([row.pk for row in batch], voucher_ids, run.pk))


def publish_generic_vouchers(run):
    versions = _staged(run)
    _guard_generic(run, [row.evidence for row in versions])
    targets = _find_vouchers(run, [row.external_id for row in versions])
    ledgers = list(TallyLedger.objects.filter(company_id=run.company_id, connection_id=run.connection_id))
    by_id = {ledger.external_id: ledger for ledger in ledgers}
    by_name = {ledger.name.strip().lower(): ledger for ledger in ledgers}
    for version in versions:
        item = version.evidence
        target = targets.get(version.external_id)
        header = {key: item[key] for key in HEADER if key in item and (
            key in ("alter_id", "voucher_date", "is_cancelled", "is_optional") or item[key] or target is None)}
        voucher = _projection(run, version, target, header)
        postings = item.get("entries", ())
        for index, row in enumerate(postings):
            name = row.get("ledger_name", "").strip()
            posting, _ = TallyVoucherEntry.objects.update_or_create(voucher=voucher, line_index=index, defaults={
                "ledger": by_id.get(name) or by_name.get(name.lower()), "ledger_name": name,
                "amount": row.get("amount"), "is_deemed_positive": row.get("is_deemed_positive", False),
                "bill_name": row.get("bill_name", ""), "bill_credit_period": row.get("bill_credit_period", ""),
                "due_date": row.get("due_date"),
            })
            allocations = row.get("bill_allocations", ())
            for i, allocation in enumerate(allocations):
                TallyVoucherBillAllocation.objects.update_or_create(entry=posting, line_index=i, defaults={
                    "bill_name": allocation.get("bill_name", ""), "bill_type": allocation.get("bill_type", ""),
                    "amount": allocation.get("amount"),
                })
            posting.bill_allocations.filter(line_index__gte=len(allocations)).delete()
        voucher.entries.filter(line_index__gte=len(postings)).delete()
        version.voucher = voucher
        version.save(update_fields=["voucher"])
    return len(versions)


def _stable_ledgers(run, keys):
    keys = set(keys)
    ledgers = {}
    for ledger in TallyLedger.objects.select_for_update().filter(company_id=run.company_id,
        connection_id=run.connection_id).alias(native=normalized_guid("external_id")).filter(native__in=[key.hex for key in keys]):
        key = guid(ledger.external_id)
        if not key or key in ledgers:
            _invalid("ledger_attribution_unverified", "A source ledger identity is ambiguous.")
        ledgers[key] = ledger
    if set(ledgers) != keys:
        _invalid("ledger_attribution_unverified", "Identify every posting ledger in this exact company connection.")
    return ledgers


def _bill_key(ledger_guid, bill_guid):
    return f"{ledger_guid}:{bill_guid}"


def _voucher_version(run, row, capture, ledgers, customers=None):
    from .services import _normalized_balance

    keys = ("voucher_guid", "party_ledger_guid")
    if any(not row[key].int for key in keys) or str(row["company_guid"]) != capture["company_guid"]:
        _invalid("voucher_identity_unverified", "The voucher lacks its exact company, voucher or party identity.")
    if (row["category"] not in capture["voucher_categories"] or ("incremental" not in capture
        and not date.fromisoformat(capture["period_start"]) <= row["voucher_date"] <= date.fromisoformat(capture["period_end"]))):
        _invalid("voucher_scope_unverified", "The voucher category or date is outside the declared capture.")
    ledger = ledgers[row["party_ledger_guid"]]
    customer = customers[ledger.pk] if customers is not None else _verified_customer(run, ledger)
    postings = row["postings"]
    parties = [entry for entry in postings if entry["ledger_guid"] == row["party_ledger_guid"]]
    if len(parties) != 1 or len({post["posting_guid"] for post in postings}) != len(postings):
        _invalid("voucher_identity_unverified", "The capture must identify one party posting and unique posting IDs.")
    party = parties[0]
    debit_categories = ({"PAYMENT", "DEBIT_NOTE"} if capture["capture_type"] == SUPPLIER_PAYABLES else DEBIT_CATEGORIES)
    expected_side = "DEBIT" if row["category"] in debit_categories else "CREDIT"
    if party["balance_type"] != expected_side or row["amount"] * party["amount"] <= 0:
        _invalid("sign_unverified", "The transaction sign and party posting must agree with the supported synthetic category.")
    held = party["allocation_coverage"] == "UNSUPPORTED"
    seen = set()
    for posting in postings:
        if posting["currency"] != row["currency"]:
            _invalid("currency_unverified", "Postings must use the voucher currency for conservation.")
        _normalized_balance(posting["amount"], posting["balance_type"])
        if not posting["posting_guid"].int or (posting is not party and posting["allocations"]):
            _invalid("allocation_unverified", "Allocations require the identified party posting.")
        for allocation in posting["allocations"]:
            allocation_id = allocation["source_id"]
            kind = allocation["classification"]
            bill = allocation.get("bill_guid")
            reversal = (allocation.get("reverses_voucher_guid"), allocation.get("reverses_allocation_guid"))
            if not allocation_id.int or allocation_id in seen:
                _invalid("allocation_unverified", "Source allocation IDs must be unique and nonzero.")
            seen.add(allocation_id)
            if kind == "UNSUPPORTED":
                held = True
                continue
            if ((kind in BILL_CLASSES) != bool(bill and bill.int)
                or (kind == "REVERSAL" and not all(key and key.int for key in reversal))
                or (kind != "REVERSAL" and any(reversal))):
                _invalid("bill_identity_unverified", "The allocation lacks the declared native bill or reversal identity.")
            if not allocation["amount"] or allocation["amount"] * party["amount"] <= 0:
                _invalid("allocation_unverified", "Supported allocations must match the sign of their party posting.")
    if sum(posting["amount"] for posting in postings) != 0:
        _invalid("allocation_unverified", "The supplied synthetic postings do not balance.")
    if "incremental" in capture:
        base = [(p.get("base_currency"), p.get("base_amount")) for p in postings]
        if any(currency for currency, _ in base) and (
            len({currency for currency, _ in base}) != 1 or any(amount is None for _, amount in base)
            or sum(amount for _, amount in base) != 0
        ):
            _invalid("currency_unverified", "Converted postings must conserve one positively evidenced base currency.")
    if not held:
        if party["allocation_coverage"] == "COMPLETE":
            if not party["allocations"] or sum(item["amount"] for item in party["allocations"]) != party["amount"]:
                _invalid("allocation_unverified", "Allocations and explicit residuals must conserve the party posting.")
        elif party["allocations"] or row["category"] not in ("SALES", "PURCHASE"):
            _invalid("allocation_unverified", "This transaction requires complete allocation or residual evidence.")
    if held:
        row = {**row, "problem": "allocation_unsupported"}
    return TallyVoucherVersion(run=run, external_id=str(row["voucher_guid"]), party_ledger=ledger, customer=customer,
                               disposition="HELD" if held else "VERIFIED", evidence=_json(row))


def _bill_row(run, snapshot, row, capture, ledgers, customers=None):
    from .services import _normalized_balance

    if not row["bill_guid"].int or str(row["company_guid"]) != capture["company_guid"]:
        _invalid("bill_identity_unverified", "A bill requires an exact company and nonzero native identity.")
    if row["bill_date"] and (row["bill_date"] > date.fromisoformat(capture["accounting_date"])
                            or (row["due_date"] and row["due_date"] < row["bill_date"])):
        _invalid("bill_identity_unverified", "The supplied bill dates are inconsistent with this report.")
    _normalized_balance(row["amount"], row["balance_type"])
    ledger = ledgers[row["ledger_guid"]]
    customer = customers[ledger.pk] if customers is not None else _verified_customer(run, ledger)
    return TallyBillOutstanding(snapshot=snapshot, ledger=ledger, customer=customer,
        source_identity=_bill_key(row["ledger_guid"], row["bill_guid"]), bill_reference=row["bill_reference"],
        pending_amount=row["amount"], balance_type=row["balance_type"], due_date=row["due_date"], bill_date=row["bill_date"],
        source_evidence=_json(row))


def stage_financial_vouchers(run, actor, data, *, wire=None):
    from . import accounting_incremental as incremental
    from .services import SyncConflict, canonical_hash

    with commercial_operation(run.company_id, lane="accounting"):
        run = TallySyncRun.objects.select_for_update(of=("self",)).select_related("connection").get(pk=run.pk)
        snapshot = TallyOutstandingSnapshot.objects.select_for_update().get(sync_run=run)
        capture = check_capture_scope(run, snapshot, actor)
        if capture["capture_type"] not in (HISTORY, SUPPLIER_PAYABLES) or capture["completeness"] != "COMPLETE":
            raise SyncConflict("This run does not accept verified voucher evidence.")
        if str(data["company_guid"]) != capture["company_guid"] or data["envelope_sha256"] != capture["envelope_sha256"]:
            _invalid("unverified_company", "The batch is outside the operation-bound source response.")
        is_incremental = incremental.WINDOW in capture
        payload = wire if is_incremental and wire is not None else data
        existing = run.voucher_batches.filter(batch_index=data["batch_index"]).first()
        if existing:
            if existing.payload_hash != canonical_hash(payload):
                raise SyncConflict("This voucher batch index was already uploaded with different data.")
            return {"duplicate": True, "batch_index": data["batch_index"]}
        if run.status != "RUNNING":
            raise SyncConflict("This sync is not accepting uploads.")
        if is_incremental:
            incremental.validate_page(run, capture, data, payload)
        elif "window" in data or any("change_marker" in row or "voucher_type_guid" in row for row in data["vouchers"]):
            raise ValidationError("Incremental evidence requires a verified source window.")
        ledger_keys = [bill["ledger_guid"] for bill in data["bills"]]
        for row in data["vouchers"]:
            ledger_keys.extend([row["party_ledger_guid"], *(posting["ledger_guid"] for posting in row["postings"])])
        ledgers = _stable_ledgers(run, ledger_keys)
        party_keys = {row["party_ledger_guid"] for row in data["vouchers"]} | {row["ledger_guid"] for row in data["bills"]}
        customers = None
        if capture["capture_type"] == SUPPLIER_PAYABLES:
            from .supplier_finance import require_supplier

            customers = {}
            for key in party_keys:
                require_supplier(ledgers[key])
                customers[ledgers[key].pk] = None
        elif is_incremental:
            from django.db.models import prefetch_related_objects

            prefetch_related_objects(list(ledgers.values()), "parent_group")
            customers = verified_capture_customers(run, (ledgers[key] for key in party_keys))
        versions = [_voucher_version(run, row, capture, ledgers, customers) for row in data["vouchers"]]
        if is_incremental:
            incremental.verify_master_dependencies(run, ledgers, versions)
            for raw, version in zip(payload["vouchers"], versions, strict=True):
                version.evidence["incremental_hash"] = incremental.fingerprint(raw)
        bills = [_bill_row(run, snapshot, row, capture, ledgers, customers) for row in data["bills"]]
        return _stage(run, data["batch_index"], versions, payload, bills)


def _published_versions(run):
    return TallyVoucherVersion.objects.filter(run__company_id=run.company_id, run__connection_id=run.connection_id,
        run__workspace_revision=run.workspace_revision, run__status__in=("COMPLETED", "SUPERSEDED"),
        disposition="VERIFIED").exclude(
            run__snapshot__reconciliation__financial_capture__capture_type=SUPPLIER_PAYABLES,
        ).order_by("-run__source_snapshot_at", "-pk")


def _allocations(data):
    return next(entry["allocations"] for entry in data["postings"] if entry["ledger_guid"] == data["party_ledger_guid"])


def _validate_allocations(versions, bills, history, *, changed_targets=()):
    effective = {**history, **{row.external_id: row for row in versions}}
    if len({row.evidence["master_id"] for row in effective.values()}) != len(effective):
        _invalid("voucher_identity_unverified", "A native master identity belongs to more than one voucher.")
    reversals = Counter((item["reverses_voucher_guid"], item["reverses_allocation_guid"])
                        for row in effective.values() if row.evidence["state"] == "REGULAR"
                        for item in _allocations(row.evidence) if item["classification"] == "REVERSAL")
    pending_ids = {row.external_id for row in versions}
    for row in effective.values():
        data = row.evidence
        for item in _allocations(data):
            kind = item["classification"]
            if row.external_id in pending_ids and kind in BILL_CLASSES:
                bill = bills.get(_bill_key(data["party_ledger_guid"], item.get("bill_guid")))
                if not bill or bill.customer_id != row.customer_id or bill.source_evidence["currency"] != data["currency"]:
                    _invalid("bill_identity_unverified", "The allocation must resolve to a captured bill on its party ledger and currency.")
            if ((row.external_id not in pending_ids and item.get("reverses_voucher_guid") not in changed_targets)
                    or kind != "REVERSAL" or data["state"] != "REGULAR"):
                continue
            target = effective.get(item["reverses_voucher_guid"])
            identity = (item["reverses_voucher_guid"], item["reverses_allocation_guid"])
            if (not target or target.external_id == row.external_id or target.customer_id != row.customer_id
                or target.party_ledger_id != row.party_ledger_id or target.evidence["currency"] != data["currency"]
                or target.evidence["state"] != "REGULAR" or target.evidence["voucher_date"] > data["voucher_date"]):
                _invalid("allocation_unverified", "The original allocation for this reversal is unavailable.")
            original = next((candidate for candidate in _allocations(target.evidence)
                             if candidate["source_id"] == item["reverses_allocation_guid"]), None)
            if (not original or original["classification"] not in {"NEW_BILL", "AGAINST_BILL"}
                or original["bill_guid"] != item["bill_guid"] or Decimal(original["amount"]) != -Decimal(item["amount"])
                or reversals[identity] != 1):
                _invalid("allocation_unverified", "The reversal requires one exact opposite source allocation.")


def _protected_job(run, version, voucher):
    data = version.evidence
    if voucher is None or voucher.source_transport != "SYNTHETIC":
        return None
    job = TallyInvoiceSyncJob.objects.filter(company_id=run.company_id, connection_id=run.connection_id,
        reconciliation_details__voucher_id=voucher.pk, verified_at__isnull=False).first()
    if (not job or job.customer_id != version.customer_id or job.ledger_id != version.party_ledger_id
        or job.reconciliation_details.get("master_id") != data["master_id"]):
        return None
    return job


def _protected_match(run, version, voucher, *, job=None):
    from .invoice_rehearsal import observation_accounting

    data = version.evidence
    job = job or _protected_job(run, version, voucher)
    if (not job or job.status not in ("SYNCED", "OPTIONAL_PENDING") or job.reconciliation_details.get("review_observation")
        or data["category"] != "SALES" or data["currency"] != "INR" or data["reference_number"] != voucher.reference_number
        or data["voucher_number"] != voucher.voucher_number or data["voucher_type"] != voucher.voucher_type
        or data["voucher_date"] != str(voucher.voucher_date) or data["state"] != ("OPTIONAL" if voucher.is_optional else "REGULAR")):
        return None
    original = observation_accounting(job.invoice_snapshot)
    party = next(entry for entry in data["postings"] if entry["ledger_guid"] == data["party_ledger_guid"])
    return job.pk if Decimal(original["total"]) == Decimal(party["amount"]) == Decimal(data["amount"]) else None


def publish_financial_vouchers(run, snapshot, capture):
    from . import accounting_incremental as incremental
    from .services import SyncConflict

    window = capture.get(incremental.WINDOW)
    versions = _staged(run, load_relations=not window)
    current, observed = incremental.verify_window(
        run, window, versions, has_bills=bool(capture["bill_count"]),
    ) if window else (None, {})
    bill_rows = snapshot.bills.select_related("ledger")
    if window:
        bill_rows = snapshot.bills.annotate(native_ledger=F("ledger__external_id")).only(
            "snapshot_id", "source_identity", "ledger_id", "customer_id", "source_evidence")
    bills = {row.source_identity: row for row in bill_rows.iterator(chunk_size=500)}
    if len(bills) != capture["bill_count"]:
        raise SyncConflict("The independent bill evidence count is incomplete.")
    verified = None
    if window:
        from django.db.models import prefetch_related_objects

        party_keys = {guid(row.evidence["party_ledger_guid"]) for row in versions}
        party_keys.update(guid(bill.native_ledger) for bill in bills.values())
        keys = party_keys | {guid(entry["ledger_guid"]) for row in versions for entry in row.evidence["postings"]}
        dependency_ledgers = _stable_ledgers(run, keys)
        prefetch_related_objects(list(dependency_ledgers.values()), "parent_group")
        incremental.verify_master_dependencies(run, dependency_ledgers, versions)
        verified = verified_capture_customers(run, (dependency_ledgers[key] for key in party_keys))
    for bill in bills.values():
        party = verified.get(bill.ledger_id) if verified is not None else _verified_customer(run, bill.ledger)
        if not party or party.pk != bill.customer_id:
            _invalid("ledger_attribution_unverified", "Bill ownership changed after staging.")
    if window and window["strategy"] != "FULL" and not versions and not bills:
        incremental.advance(run, window, current)
        return {"voucher_count": 0, "bill_count": 0, "held_count": 0, "held_reasons": {}, "outstanding_affected": []}
    previous_bills = TallyBillOutstanding.objects.filter(
        snapshot__connection_id=run.connection_id, snapshot__sync_run__workspace_revision=run.workspace_revision,
        snapshot__status__in=("COMPLETE", "SUPERSEDED"), snapshot__reconciliation__financial_capture__capture_type=HISTORY,
        source_identity__in=bills,
    )
    for identity, customer_id, ledger_id, currency in previous_bills.annotate(
        bill_currency=KeyTextTransform("currency", "source_evidence"),
    ).values_list("source_identity", "customer_id", "ledger_id", "bill_currency").iterator(chunk_size=1000):
        new = bills[identity]
        if (customer_id != new.customer_id or ledger_id != new.ledger_id or currency != new.source_evidence["currency"]):
            _invalid("bill_identity_unverified", "A retained bill cannot change customer, ledger or currency.")
    prior = {}
    history_versions = _published_versions(run)
    if window:
        history_versions = history_versions.order_by("external_id", "-run__source_snapshot_at", "-pk").distinct("external_id")
    full = bool(window and window["strategy"] == "FULL")
    if full:
        prior = incremental.revision_index(history_versions)
    else:
        for version in history_versions.iterator(chunk_size=500):
            prior.setdefault(version.external_id, version)
    if full and prior.keys() - {row.external_id for row in versions}:
        _invalid("voucher_scope_unverified", "Complete coverage omitted a previously verified voucher.")
    if window:
        needed = {_bill_key(row.evidence["party_ledger_guid"], item.get("bill_guid"))
                  for row in versions for item in _allocations(row.evidence) if item["classification"] in BILL_CLASSES}
        retained_bills = TallyBillOutstanding.objects.filter(snapshot__connection_id=run.connection_id,
            snapshot__sync_run__workspace_revision=run.workspace_revision,
            snapshot__status__in=("COMPLETE", "SUPERSEDED"), snapshot__reconciliation__verified=True,
            snapshot__reconciliation__financial_capture__capture_type=HISTORY,
            source_identity__in=needed - bills.keys(),
        ).order_by("-snapshot__snapshot_at", "-pk")
        for bill in retained_bills:
            bills.setdefault(bill.source_identity, bill)
    targets = _find_vouchers(run, [row.external_id for row in versions])
    protected = list(_protected_references(run))
    protected_ids = {_identity(row.external_id) for row in protected}
    references = {row.reference_number for row in protected if row.reference_number}
    eligible = []
    for version in versions:
        data = version.evidence
        party = verified.get(version.party_ledger_id) if verified is not None else _verified_customer(run, version.party_ledger)
        if not party or party.pk != version.customer_id:
            _invalid("ledger_attribution_unverified", "Voucher ownership changed after staging.")
        ledgers = dependency_ledgers if window else _stable_ledgers(run, [guid(posting["ledger_guid"]) for posting in data["postings"]])
        if ledgers[guid(data["party_ledger_guid"])].pk != version.party_ledger_id:
            _invalid("ledger_attribution_unverified", "The captured party ledger changed after staging.")
        old = observed.get(version.external_id) or prior.get(version.external_id)
        if window and data["state"] == "DELETED" and not old:
            _invalid("voucher_identity_unverified", "The deletion lacks a previously verified voucher identity.")
        revision = (old if full else incremental.revision_of(old)) if old else None
        if revision and (revision.master_id != data["master_id"] or revision.party_ledger_id != version.party_ledger_id
                         or revision.customer_id != version.customer_id):
            _invalid("voucher_identity_unverified", "Stable voucher master or customer ownership changed.")
        compare_revision = not window or (current and current.source == window["source"])
        changed = (data.get("incremental_hash") != revision.incremental_hash if window else
                   data != {key: value for key, value in old.evidence.items() if key != "protected_job_id"}) if old else False
        if revision and compare_revision and (data["alter_id"] < revision.alter_id or (
            data["alter_id"] == revision.alter_id and changed
        )):
            _invalid("voucher_identity_unverified", "A changed voucher requires a newer synthetic source revision.")
        target = targets.get(version.external_id)
        if version.external_id in protected_ids or data["reference_number"] in references:
            job = _protected_job(run, version, target)
            linked = _protected_match(run, version, target, job=job)
            if window and linked and old and changed:
                from django.utils.dateparse import parse_datetime

                readback = job.reconciliation_details.get("last_observation", {}).get("observed_at")
                observed_at = parse_datetime(readback) if readback else None
                previous_observed_at = revision.observed_at if full else old.run.source_snapshot_at
                if not observed_at or timezone.is_naive(observed_at) or observed_at <= previous_observed_at:
                    linked = None
            if linked:
                version.evidence = {**data, "protected_job_id": linked}
            else:
                version.disposition = "HELD"
                version.evidence = {**data, "problem": "protected_invoice_conflict"}
                if window and job:
                    from .incidents import enqueue_work

                    version.evidence["protected_job_id"] = job.pk
                    enqueue_work(run.company_id, "invoice", job.invoice_id)
        if version.disposition == "VERIFIED":
            eligible.append(version)
    if window and not full:
        for key, old in observed.items():
            if old.disposition != "VERIFIED":
                prior.pop(key, None)
        for version in versions:
            if version.disposition == "HELD":
                prior.pop(version.external_id, None)
    _validate_allocations(eligible, bills, {} if full else prior,
                          changed_targets={row.external_id for row in versions} if window and not full else ())
    projection_batch = ([], defaultdict(list), timezone.now()) if window else None
    affected = set()
    if window and not full:
        from .ledger_outstandings import voucher_dependencies

        for version in eligible:
            old = prior.get(version.external_id)
            affected.update(voucher_dependencies(old.evidence if old else {}, version.evidence))
    for version in versions:
        data = version.evidence
        voucher = targets.get(version.external_id)
        if version.disposition == "VERIFIED" and not data.get("protected_job_id"):
            voucher = _projection(run, version, voucher, {
                **{field: data[field] for field in ("alter_id", "voucher_date", "voucher_number", "voucher_type", "reference_number")},
                "party_ledger_name": (dependency_ledgers[guid(data["party_ledger_guid"])].name if window else version.party_ledger.name),
                "is_cancelled": data["state"] in ("CANCELLED", "DELETED"),
                "is_optional": data["state"] == "OPTIONAL", "source_transport": VERIFIED_SOURCE,
            }, projection_batch=projection_batch)
        version.voucher = voucher
        if not window:
            version.save(update_fields=["voucher", "disposition", "evidence"])
    if window:
        created, refreshed, seen_at = projection_batch
        TallyVoucher.objects.bulk_create(created, batch_size=500)
        for changes, projections in refreshed.items():
            if changes:
                _bulk_update_batches(TallyVoucher, projections, (*changes, "sync_run", "last_seen_at", "updated_at"), 500)
            else:
                for start in range(0, len(projections), 500):
                    TallyVoucher.objects.filter(pk__in=[row.pk for row in projections[start:start + 500]]).update(
                        sync_run=run, last_seen_at=seen_at, updated_at=seen_at,
                    )
        # Normal staged versions already carry their immutable evidence and verified disposition.
        _link_published_versions(run, versions)
        reviewed = [row for row in versions if row.disposition == "HELD" or row.evidence.get("protected_job_id")]
        _bulk_update_batches(TallyVoucherVersion, reviewed, ("disposition", "evidence"), 100)
    held_reasons = Counter(row.evidence["problem"] for row in versions if row.disposition == "HELD")
    if window:
        incremental.advance(run, window, current)
    return {"voucher_count": len(versions), "bill_count": capture["bill_count"], "held_count": sum(held_reasons.values()),
            "held_reasons": dict(held_reasons), **({"outstanding_affected": sorted(affected)} if window and not full else {})}


def movement_evidence_for_report():
    """Project movement evidence without shipping the retained invoice document."""
    if connection.vendor != "postgresql":
        return F("evidence")
    return Func(F("evidence"), Cast(Value("invoice"), TextField()), template="(%(expressions)s)",
                arg_joiner=" - ", output_field=JSONField())


def voucher_versions(company, *, held=False, retained=False, published=None, authorized_ledgers=None):
    if published is None:
        published = financial_snapshots(company, HISTORY).filter(
            status__in=("COMPLETE", "SUPERSEDED"), reconciliation__verified=True,
        )
    rows = TallyVoucherVersion.objects.filter(run__snapshot__in=published,
        run__status__in=("COMPLETED", "SUPERSEDED"), disposition="HELD" if held else "VERIFIED",
        party_ledger__connection_id=F("run__connection_id"), party_ledger__customer_id=F("customer_id"),
        customer__tally_ledger_id=F("party_ledger_id"), customer__company=company, customer__is_active=True,
        customer__import_status="ACTIVE", customer__dataset_id=F("run__connection__dataset_id"),
        customer__tally_synced_at__isnull=False, party_ledger__is_customer=True, party_ledger__company=company,
    ).filter(Q(party_ledger__parent_group__isnull=True) | Q(
        party_ledger__parent_group__company=company, party_ledger__parent_group__connection_id=F("run__connection_id"),
    )).filter(Q(party_ledger_id__in=authorized_ledgers) if authorized_ledgers is not None else
             financial_ledger_authority(company, "party_ledger_id", "run__connection_id", "party_ledger__external_id")
             ).distinct().order_by("-run__source_snapshot_at", "-pk")
    if held:
        return rows
    rows = rows.filter(voucher__company=company, voucher__connection_id=F("run__connection_id"))
    if retained:
        return rows
    newer_hold = TallyVoucherVersion.objects.filter(
        run__snapshot__in=published, run__status__in=("COMPLETED", "SUPERSEDED"), disposition="HELD",
        run__connection_id=OuterRef("run__connection_id"), customer_id=OuterRef("customer_id"),
        external_id=OuterRef("external_id"), run__source_snapshot_at__gte=OuterRef("run__source_snapshot_at"),
    )
    return rows.filter(~Exists(newer_hold))


def published_bill_rows(company, *, published=None, authorized_ledgers=None):
    if published is None:
        published = financial_snapshots(company, HISTORY).filter(
            status__in=("COMPLETE", "SUPERSEDED"), reconciliation__verified=True)
    return TallyBillOutstanding.objects.filter(snapshot__in=published,
        snapshot__sync_run__status__in=("COMPLETED", "SUPERSEDED"),
        ledger__connection_id=F("snapshot__connection_id"), customer_id=F("ledger__customer_id"),
        customer__company=company, customer__tally_ledger_id=F("ledger_id"), customer__is_active=True, customer__import_status="ACTIVE",
        customer__dataset_id=F("snapshot__connection__dataset_id"), customer__tally_synced_at__isnull=False,
        ledger__is_customer=True, ledger__company=company,
    ).filter(Q(ledger__parent_group__isnull=True) | Q(
        ledger__parent_group__company=company, ledger__parent_group__connection_id=F("snapshot__connection_id"),
    )).filter(Q(ledger_id__in=authorized_ledgers) if authorized_ledgers is not None else
             financial_ledger_authority(company, "ledger_id", "snapshot__connection_id", "ledger__external_id")
             ).distinct().select_related("snapshot__sync_run").order_by("-snapshot__snapshot_at", "-pk")


def bill_observation(row):
    as_of = date.fromisoformat(row.snapshot.reconciliation[FINANCIAL]["accounting_date"])
    status = "SETTLED" if row.pending_amount == 0 else "CREDIT" if row.pending_amount < 0 else "PENDING"
    aging = ("OVERDUE" if row.due_date < as_of else "CURRENT") if status == "PENDING" and row.due_date else (
        "UNVERIFIED" if status == "PENDING" else "NOT_APPLICABLE")
    return {**row.source_evidence, "pending_amount": str(row.pending_amount), "status": status,
            "aging_status": aging, "as_of": as_of.isoformat(), "source_as_of": row.snapshot.snapshot_at.isoformat()}


def bill_history(company, ledger):
    rows = published_bill_rows(company).filter(ledger=ledger)
    seen = set()
    result = []
    for row in rows:
        if row.source_identity in seen:
            continue
        seen.add(row.source_identity)
        result.append(bill_observation(row))
    return result
