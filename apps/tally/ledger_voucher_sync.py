"""Manual voucher browsing capture on the admitted restored-test provider window."""

from decimal import Decimal
from hashlib import sha256
from json import dumps
from re import fullmatch

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.sync.events import record_change
from . import fleet
from .actual_financial import _ledgers, voucher_batch
from .connection_lifecycle import master_record_id
from .master_sync import require_actual
from .models import TallyOutstandingSnapshot, TallySyncRun, TallyVoucher, TallyVoucherVersion
from .scheduling import WorkBlocked, active_request_administrator, require_claim, request_rows
from .serializers import ActualFinanceInput, ActualPostingInput, ActualVoucherBatchInput, ActualVoucherInput, ExactFinancialAmount, VoucherItemInput
from .services import canonical_hash
from .voucher_history import _find_vouchers, _stage


PROFILE = "ledger_vouchers"
BROWSING_SOURCE = "BROWSE_XML"
ACTIONS = {"ledger_vouchers_start", "ledger_vouchers_match", "ledger_vouchers_page", "ledger_vouchers_finish"}
BATCH_SIZE = 100
MAX_BATCH_BYTES = 1024 * 1024
MAX_VOUCHERS = 100000


class BrowsingPostingInput(ActualPostingInput):
    amount = ExactFinancialAmount(max_digits=18, decimal_places=2, allow_null=True)


class BrowsingVoucherInput(ActualVoucherInput):
    postings = BrowsingPostingInput(many=True, max_length=500)
    item_lines = VoucherItemInput(many=True, max_length=500, required=False)
    entry_mode = serializers.CharField(max_length=120, allow_blank=True, required=False, trim_whitespace=False)
    persisted_view = serializers.CharField(max_length=120, allow_blank=True, required=False, trim_whitespace=False)
    narration = serializers.CharField(max_length=16000, allow_blank=True, required=False, trim_whitespace=False)


class BrowsingBatchInput(ActualVoucherBatchInput):
    vouchers = BrowsingVoucherInput(many=True, min_length=1, max_length=BATCH_SIZE)


class BooksOpeningInput(ActualFinanceInput):
    as_of = serializers.DateField()
    amounts = serializers.DictField(child=ExactFinancialAmount(max_digits=18, decimal_places=2), allow_empty=False)

    def validate_amounts(self, values):
        if len(values) > 10000 or any(master_record_id(key, self.context["company_guid"]) != key for key in values):
            raise ValidationError("Invalid Tally books opening ledger identities.")
        return {key: format(value, ".2f") for key, value in values.items()}


def permitted(baseline, owner, row):
    runtime = baseline.get("manual_customer_refresh") or {}
    return (baseline.get("restored_connector") is True and runtime.get("installation") == owner
            and bool(runtime.get("data_directory") and runtime.get("provider_version"))
            and row.scheduling.get("origin") == "manual")


def _runs(state):
    return TallySyncRun.objects.filter(company_id=state.scope["brand"], connection_id=state.connection_id,
        workspace_revision=state.workspace_revision, snapshot__reconciliation__ledger_vouchers__isnull=False)


def browsing_history(snapshots):
    baseline = snapshots.filter(Q(reconciliation__ledger_vouchers__retains_versions__isnull=True)
        | Q(reconciliation__ledger_vouchers__retains_versions=False)).order_by("-snapshot_at", "-pk").first()
    return snapshots.filter(snapshot_at__gte=baseline.snapshot_at) if baseline else snapshots


def _census(rows):
    digest = sha256()
    for row in rows:
        value = row.evidence
        digest.update(f"{row.external_id}/{value['master_id']}/{value['alter_id']}/{value['voucher_date']}\n".encode())
    return digest.hexdigest()


def _completed_runs(state, epoch):
    return _runs(state).filter(status="COMPLETED", snapshot__status="COMPLETE",
        snapshot__reconciliation__ledger_vouchers__epoch=epoch)


def connector_action(state, owner, request):
    window = state.installations[owner].get("window") or {}
    fleet.require_window(state, owner, request, admitted=True)
    row = request_rows(state.connection).filter(pk=window.get("master_request"), status="COMPLETED",
        sync_run__status="COMPLETED", scheduling__ledger_vouchers=True,
        scheduling__fleet_owner=owner, scheduling__fleet_window=window.get("id")).first()
    baseline = require_actual(state.connection, request.auth)
    if not row or not permitted(baseline, owner, row) or not active_request_administrator(row.requested_by_id, row.company_id):
        raise PermissionDenied("Complete the manually requested master sync in this provider window first.")
    require_claim(row, state.connection, request.auth, request.headers.get("X-Tally-Work-Lease"), active=False)
    action = request.data["action"]
    with transaction.atomic():
        run = _runs(state).select_for_update(of=("self",)).filter(pk=window.get(PROFILE), agent=request.auth).first()
        if action == "ledger_vouchers_start":
            count, batches, digest = (request.data.get(key) for key in ("count", "batches", "digest"))
            item_details = request.data.get("item_details", False)
            fingerprints = request.data.get("fingerprint_upload", False)
            if (type(count) is not int or not 0 <= count <= MAX_VOUCHERS
                    or type(batches) is not int or not (count + BATCH_SIZE - 1) // BATCH_SIZE <= batches <= count
                    or type(item_details) is not bool
                    or type(fingerprints) is not bool
                    or not isinstance(digest, str) or not fullmatch(r"[0-9a-f]{64}", digest)):
                raise ValidationError("Invalid voucher census scope.")
            openings = None
            if request.data.get("books_opening") is not None:
                serializer = BooksOpeningInput(data=request.data["books_opening"],
                    context={"company_guid": baseline["company_guid"]})
                serializer.is_valid(raise_exception=True)
                openings = {**serializer.validated_data, "as_of": serializer.validated_data["as_of"].isoformat()}
            if run:
                saved = run.snapshot.reconciliation[PROFILE]
                if (run.total_voucher_count != count or run.expected_voucher_batches != batches
                        or saved["digest"] != digest or saved.get("item_details", False) != item_details
                        or saved.get("fingerprint_upload", False) != fingerprints
                        or saved.get("books_opening") != openings):
                    raise WorkBlocked("The original voucher census differs from the new request.")
            else:
                if not item_details and _runs(state).filter(status="COMPLETED",
                    snapshot__reconciliation__ledger_vouchers__epoch=baseline["epoch"],
                    snapshot__reconciliation__ledger_vouchers__item_details=True,
                ).exists():
                    raise WorkBlocked("Update the connector to keep the imported voucher item details.")
                previous = (_completed_runs(state, baseline["epoch"]).order_by("-source_snapshot_at", "-pk").first()
                            if fingerprints else None)
                now = timezone.now()
                run = TallySyncRun.objects.create(company_id=row.company_id, connection=state.connection,
                    agent=request.auth, workspace_revision=state.workspace_revision, source_snapshot_at=now,
                    expected_batches=0, expected_voucher_batches=batches,
                    total_voucher_count=count)
                if openings:
                    _ledgers(run, openings["amounts"], baseline["company_guid"])
                TallyOutstandingSnapshot.objects.create(company_id=row.company_id, connection=state.connection,
                    sync_run=run, snapshot_at=now, reconciliation={PROFILE: {"digest": digest, "epoch": baseline["epoch"],
                        "company_guid": baseline["company_guid"], "dataset_id": state.connection.dataset_id,
                        "item_details": item_details, "books_opening": openings, "fingerprint_upload": fingerprints,
                        "previous_run": previous.pk if previous else None}})
                window[PROFILE] = run.pk
                state.save(update_fields=["installations"])
            if fingerprints:
                saved = run.snapshot.reconciliation[PROFILE]
                return {"run": run.pk, "fingerprint_upload": True, "has_baseline": saved["previous_run"] is not None}
            return {"run": run.pk}
        if not run or request.data.get("run") != run.pk:
            raise PermissionDenied("Use the original voucher capture in this provider window.")
        if action == "ledger_vouchers_match":
            scope = run.snapshot.reconciliation[PROFILE]
            keys = request.data.get("identities")
            if (not scope.get("fingerprint_upload") or not isinstance(keys, list) or not 1 <= len(keys) <= 500
                    or any(not isinstance(key, str) or master_record_id(key, scope["company_guid"]) != key for key in keys)):
                raise ValidationError("Use a bounded list of exact voucher identities.")
            return {"fingerprints": {key: proof for key, proof in _previous_receipts(run, scope, keys).values_list(
                "external_id", "evidence__wire_sha256") if proof}}
        if action == "ledger_vouchers_page":
            return _page(run, request.data.get("page"))
        if run.status == "COMPLETED":
            return {"status": "COMPLETED", "vouchers": run.total_voucher_count}
        return _publish(state, run)


def _previous_receipts(run, scope, keys):
    return TallyVoucherVersion.objects.filter(run_id=scope.get("previous_run"), run__company_id=run.company_id,
        run__connection_id=run.connection_id, run__workspace_revision=run.workspace_revision,
        run__status__in=("COMPLETED", "SUPERSEDED"),
        run__snapshot__reconciliation__ledger_vouchers__epoch=scope["epoch"],
        disposition__in=("VERIFIED", "REPLAY"), external_id__in=keys)


def _wire_vouchers(run, scope, rows):
    if not isinstance(rows, list) or not 1 <= len(rows) <= BATCH_SIZE or any(not isinstance(row, dict) for row in rows):
        raise ValidationError("Choose a bounded voucher batch.")
    proofs = {row["voucher_guid"]: row["wire_sha256"] for row in rows
              if set(row) == {"voucher_guid", "wire_sha256"}
              and isinstance(row["voucher_guid"], str)}
    if proofs and not scope.get("fingerprint_upload"):
        raise ValidationError("This capture did not negotiate fingerprint uploads.")
    receipts = {row.external_id: row for row in _previous_receipts(run, scope, proofs)}
    if any(key not in receipts or not isinstance(proof, str) or not fullmatch(r"[0-9a-f]{64}", proof)
           or receipts[key].evidence.get("wire_sha256") != proof for key, proof in proofs.items()):
        raise WorkBlocked("An unchanged voucher does not match the committed fingerprint. Start a new sync.")
    references = TallyVoucherVersion.objects.filter(pk__in=[row.evidence["replays_version"] for row in receipts.values()
        if row.disposition == "REPLAY"], disposition="VERIFIED", run__company_id=run.company_id,
        run__connection_id=run.connection_id, run__workspace_revision=run.workspace_revision,
        run__snapshot__reconciliation__ledger_vouchers__epoch=scope["epoch"]).in_bulk()
    expanded = []
    fingerprints = {}
    for row in rows:
        key = row.get("voucher_guid")
        if not isinstance(key, str) or not (identity := master_record_id(key, scope["company_guid"])):
            raise ValidationError("Each voucher needs its exact native identity.")
        if set(row) == {"voucher_guid", "wire_sha256"}:
            receipt = receipts[key]
            version = references.get(receipt.evidence["replays_version"]) if receipt.disposition == "REPLAY" else receipt
            if not version or version.external_id != identity or version.voucher_id != receipt.voucher_id:
                raise WorkBlocked("The committed voucher version is unavailable. Start a new sync.")
            expanded.append({field: value for field, value in version.evidence.items() if field != "wire_sha256"})
            fingerprints[identity] = proofs[key]
        else:
            expanded.append(row)
            fingerprints[identity] = canonical_hash(row)
    if len(fingerprints) != len(expanded):
        raise ValidationError("Each voucher identity must occur only once per batch.")
    return expanded, fingerprints


def _page(run, page):
    if not isinstance(page, dict) or len(dumps(page, ensure_ascii=False).encode()) > MAX_BATCH_BYTES:
        raise ValidationError("The voucher batch exceeded the upload size limit.")
    scope = run.snapshot.reconciliation[PROFILE]
    expanded, fingerprints = _wire_vouchers(run, scope, page.get("vouchers"))
    page = {**page, "vouchers": expanded}
    if len(dumps(page, ensure_ascii=False).encode()) > MAX_BATCH_BYTES:
        raise ValidationError("The expanded voucher batch exceeded the upload size limit.")
    serializer = BrowsingBatchInput(data=page)
    serializer.is_valid(raise_exception=True)
    payload = voucher_batch(serializer.validated_data)
    number = payload["batch_index"]
    rows = payload["vouchers"]
    if (payload["company_guid"] != scope["company_guid"] or payload["envelope_sha256"] != scope["digest"]
            or not 0 <= number < run.expected_voucher_batches
            or len(rows) > BATCH_SIZE):
        raise ValidationError("The voucher batch differs from the declared census.")
    keys = {p["ledger_guid"] for row in rows for p in row["postings"]}
    keys.update(row["party_ledger_guid"] for row in rows if row["party_ledger_guid"])
    ledgers = _ledgers(run, keys, scope["company_guid"])
    versions = []
    for row in rows:
        if ("item_lines" in row or "invoice" in row) != scope.get("item_details", False):
            raise ValidationError("The voucher item evidence does not match the declared capture.")
        if any(p["allocations"] or p["currency"] for p in row["postings"]):
            raise ValidationError("Voucher browsing does not publish currency or allocation claims.")
        if row["accounting_effect"] == "POSTED" and (row["state"] != "REGULAR" or not row["postings"]
                or any(p["amount"] is None for p in row["postings"])
                or sum(Decimal(p["amount"]) for p in row["postings"]) != 0):
            raise ValidationError("Posted voucher entries do not reconcile.")
        row["wire_sha256"] = fingerprints[row["voucher_guid"]]
        versions.append(TallyVoucherVersion(run=run, external_id=row["voucher_guid"], disposition="STAGED",
            party_ledger=ledgers.get(row["party_ledger_guid"]), evidence=row))
    return _stage(run, number, versions, payload)


def _publish(state, run):
    if run.status != "RUNNING" or run.voucher_batches.count() != run.expected_voucher_batches:
        raise WorkBlocked("All voucher batches must arrive before publication.")
    rows = list(run.voucher_versions.order_by("external_id"))
    capture = run.snapshot.reconciliation[PROFILE]
    if capture.get("fingerprint_upload") and _completed_runs(state, capture["epoch"]).order_by(
            "-source_snapshot_at", "-pk").values_list("pk", flat=True).first() != capture.get("previous_run"):
        raise WorkBlocked("The committed voucher baseline changed. Start a new sync.")
    if (len(rows) != run.total_voucher_count or len({row.evidence["master_id"] for row in rows}) != len(rows)
            or _census(rows) != capture["digest"]):
        raise WorkBlocked("The staged vouchers do not match the original Tally census.")
    previous = _runs(state).filter(snapshot__reconciliation__ledger_vouchers__epoch=capture["epoch"])
    history = browsing_history(TallyOutstandingSnapshot.objects.filter(sync_run__in=previous,
        status__in=("COMPLETE", "SUPERSEDED")))
    visible = TallyVoucherVersion.objects.filter(run__snapshot__in=history, disposition="VERIFIED").order_by(
        "external_id", "-run__source_snapshot_at", "-pk").distinct("external_id")
    old = {row.external_id: row for row in visible.iterator(chunk_size=500)}
    new_ids = {row.external_id for row in rows}
    if old.keys() - new_ids or any((prior := old.get(row.external_id)) and (
            row.evidence["alter_id"] < prior.evidence["alter_id"]
            or row.evidence["master_id"] != prior.evidence["master_id"]) for row in rows):
        raise WorkBlocked("Tally voucher identities were omitted or their revisions regressed. Verify the source before retrying.")
    targets = _find_vouchers(run, [row.external_id for row in rows])
    TallyVoucher.objects.bulk_create([TallyVoucher(company_id=run.company_id, connection_id=run.connection_id,
        external_id=row.external_id, source_transport=BROWSING_SOURCE) for row in rows if row.external_id not in targets], batch_size=500)
    targets = _find_vouchers(run, [row.external_id for row in rows])
    dates = [row.evidence["voucher_date"] for row in rows]
    replayed = 0
    for row in rows:
        row.voucher = targets[row.external_id]
        prior = old.get(row.external_id)
        if prior and ({key: value for key, value in row.evidence.items() if key != "wire_sha256"}
                      == {key: value for key, value in prior.evidence.items() if key != "wire_sha256"}):
            row.disposition = "REPLAY"
            row.evidence = {"replays_version": prior.pk, "wire_sha256": row.evidence["wire_sha256"]}
            replayed += 1
        else:
            row.disposition = "VERIFIED"
    for start in range(0, len(rows), BATCH_SIZE):
        TallyVoucherVersion.objects.bulk_update(rows[start:start + BATCH_SIZE], ("voucher", "disposition", "evidence"))
    capture.update(period_start=min(dates, default=timezone.localdate().isoformat()),
                   period_end=max(dates, default=timezone.localdate().isoformat()),
                   retains_versions=True, changed_count=len(rows) - replayed, replayed_count=replayed)
    now = timezone.now()
    previous_ids = list(previous.filter(status="COMPLETED").values_list("pk", flat=True))
    TallyOutstandingSnapshot.objects.filter(sync_run_id__in=previous_ids).update(status="SUPERSEDED")
    TallySyncRun.objects.filter(pk__in=previous_ids).update(status="SUPERSEDED")
    TallyOutstandingSnapshot.objects.filter(pk=run.snapshot.pk).update(status="COMPLETE", completed_at=now,
        reconciliation={PROFILE: capture})
    TallySyncRun.objects.filter(pk=run.pk).update(status="COMPLETED", completed_at=now)
    record_change(run.company_id, "financial", 0, "invalidated", dataset_id=run.connection.dataset_id)
    return {"status": "COMPLETED", "vouchers": len(rows)}


def finish_interrupted(state, window):
    run_id = window.get(PROFILE)
    if run_id is None:
        return
    runs = _runs(state).filter(pk=run_id, status="RUNNING")
    ids = list(runs.values_list("pk", flat=True))
    now = timezone.now()
    runs.update(status="FAILED", completed_at=now, errors=["Voucher synchronization interrupted."])
    TallyOutstandingSnapshot.objects.filter(sync_run_id__in=ids).update(status="FAILED", completed_at=now)
