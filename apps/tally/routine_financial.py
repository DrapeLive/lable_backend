"""Independent verifier evidence for the existing installed financial publisher."""

import json
from datetime import date, timedelta
from pathlib import Path
from re import fullmatch
from uuid import UUID, uuid4

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from . import actual_financial as finance, ledger_outstandings
from .financial_baseline_review import (
    ROUTINE, ConnectedVerifierAuthority, _binding, last_routine_decision, routine_authority, routine_scope,
)
from .models import TallyFinancialCheckpoint, TallyLedger, TallyMasterCheckpoint, TallyOutstandingSnapshot, TallySyncRun, TallyVoucherType
from .serializers import ActualVoucherBatchInput, SyncStartSerializer
from .services import canonical_hash
from .voucher_history import _json


MAX_PACKET_BYTES = 2 * 1024 * 1024
MAX_EVIDENCE_AGE = timedelta(minutes=15)
VERIFIER_START_LIMIT = timedelta(minutes=1)
VERIFIER_WINDOW = timedelta(minutes=5)
SLOT = "routine_finance"
LIVE = "routine_finance_live"
CONNECTED = "routine_finance_connected"
INITIAL = "routine_finance_initial"
INITIAL_PAGED = "routine_finance_initial_paged"
LIVE_ACTIONS = {"routine_finance_prepare", "routine_finance_basis", "routine_finance_ready",
                "routine_finance_submit", "routine_finance_registration", "routine_finance_register",
                ledger_outstandings.PLAN, ledger_outstandings.SUBMIT}


def signature_message(payload):
    return f"stockflow:{ROUTINE}:{canonical_hash(payload)}".encode("ascii")


def company_authority(connection, scope, state=None, owner=None):
    from . import fleet

    if not scope or not scope.get("onboarding_decision") or not (context := routine_scope(scope)):
        return None
    state = state or fleet.state_for(connection)
    installation = context["installation"]
    entry = state.installations.get(installation, {}) if state else {}
    if (not entry.get("secret") or entry.get("revoked") or (owner is not None and owner != installation)
            or not fleet.current_credential(state)):
        return None
    prior = last_routine_decision(connection, scope)
    if prior and prior.details.get("decision") == "revoke":
        return None
    return ConnectedVerifierAuthority(scope["onboarding_decision"], {
        "binding": _binding(scope), "scope": context, "authorization": "enrolled_company",
    })


def _checkpoint(connection, scope):
    checkpoint = TallyFinancialCheckpoint.objects.filter(connection=connection,
        workspace_revision=scope["workspace_revision"], publication__status="COMPLETED",
        publication__snapshot__status="COMPLETE", publication__snapshot__reconciliation__movements_verified=True,
    ).select_related("publication").first()
    if (checkpoint and checkpoint.source.get("epoch") == scope["epoch"]
            and checkpoint.source.get("company_guid") == scope["company_guid"]
            and checkpoint.source.get("version") == finance.PROTOCOL):
        return checkpoint
    return None


def initial_basis(connection, scope, *, paged=False):
    if TallyFinancialCheckpoint.objects.filter(connection=connection, workspace_revision=scope["workspace_revision"]).exists():
        raise PermissionDenied("A previous financial checkpoint requires continuity review.")
    components = dict(TallyMasterCheckpoint.objects.filter(connection=connection,
        workspace_revision=scope["workspace_revision"], source__epoch=scope["epoch"], recovery_reason="",
        component__in=("ledgers", "voucher_types"),
    ).values_list("component", "evidence__records"))
    ledgers = {key.lower(): name for key, name in TallyLedger.objects.filter(
        company_id=connection.company_id, connection=connection).values_list("external_id", "name")}
    types = {key.lower(): name for key, name in TallyVoucherType.objects.filter(
        company_id=connection.company_id, connection=connection).values_list("external_id", "name")}
    if (not ledgers or (not paged and len(ledgers) > 100) or set(ledgers) != set(components.get("ledgers") or {})
            or not types or set(types) != set(components.get("voucher_types") or {})
            or finance.retained_financial_versions(connection.pk, scope["workspace_revision"], scope["epoch"]).exists()):
        raise PermissionDenied("The initial accounting window needs verified masters and bounded ledger coverage.")
    return {"Company": scope["company_guid"], "Epoch": scope["epoch"], "Publication": str(UUID(int=0)),
            "From": date.min.isoformat(), "To": timezone.localdate().isoformat(), "Currency": "",
            "VoucherTypes": sorted(types.values()),
            "Ledgers": ledgers, "Retained": [], "Initial": True, "InitialPaged": paged}


def live_basis(connection, scope, *, invoice_backfill=False, allocation_backfill=False):
    from django.core.cache import cache
    from .customer_ledger import voucher_backfill_key
    from .voucher_classification import category, qualified_catalog

    checkpoint = _checkpoint(connection, scope)
    if not checkpoint or not checkpoint.source.get("movement_currency") or checkpoint.record_count > 100000:
        raise PermissionDenied("Live verification requires the current complete posted-movement baseline.")
    components = dict(TallyMasterCheckpoint.objects.filter(connection=connection,
        workspace_revision=scope["workspace_revision"], source__epoch=scope["epoch"], recovery_reason="",
        component__in=("ledgers", "voucher_types"),
    ).values_list("component", "evidence__records"))
    ledgers = {key.lower(): name for key, name in TallyLedger.objects.filter(
        company_id=connection.company_id, connection=connection).values_list("external_id", "name")}
    types = list(TallyVoucherType.objects.filter(company_id=connection.company_id, connection=connection)
                 .order_by("name").values_list("name", flat=True))
    if (not types or len(types) != len(components.get("voucher_types") or {})
            or len(ledgers) != len(components.get("ledgers") or {})):
        raise PermissionDenied("Live verification requires the current complete ledger and voucher-type catalogs.")
    prior = list(finance.retained_financial_versions(connection.pk, scope["workspace_revision"], scope["epoch"])
                 .values_list("evidence", flat=True))
    if len(prior) != checkpoint.record_count or any(row["accounting_effect"] == "UNKNOWN" for row in prior):
        raise PermissionDenied("Live verification cannot reconcile an incomplete or held financial baseline.")
    allocation_rows = sorted((row for row in prior if allocation_backfill and row["accounting_effect"] == "POSTED"
        and not row.get("allocation_details_observed") and any(
            allocation["bill_type"] in {"New Ref", "Agst Ref", "Advance"} and not allocation["bill_id"]
            for post in row["postings"] for allocation in post["allocations"]
        ) and not any(
            allocation.get(field) for post in row["postings"] for allocation in post["allocations"]
            for field in ("bill_id", "bill_date", "due_date")
        )), key=lambda row: (row["voucher_date"], row["master_id"]), reverse=True)[:12]
    allocation_ids = {row["voucher_guid"] for row in allocation_rows}
    fields = ("voucher_guid", "master_id", "alter_id", "voucher_date", "voucher_type", "state", "accounting_effect")
    records = [{**{field: row[field] for field in fields},
                "postings": [{key: post[key] for key in ("ledger_guid", "amount", "currency")}
                             | ({"allocations": post["allocations"]} if row["voucher_guid"] in allocation_ids else {})
                             for post in row["postings"]]}
               for row in prior]
    categories = qualified_catalog(connection).get("categories", {}) if invoice_backfill else {}
    preferred = cache.get(voucher_backfill_key(connection.pk, scope["workspace_revision"])) if invoice_backfill else None
    pending = [row for row in prior if finance.voucher_detail_state(row) == "PENDING"] if invoice_backfill else []
    vouchers = [row["voucher_guid"] for row in sorted(pending, key=lambda row: (
                row["voucher_guid"] != preferred, row["voucher_date"], row["master_id"]))[:512]]
    return {"Company": scope["company_guid"], "Epoch": scope["epoch"], "Publication": str(checkpoint.publication.sync_id),
            "From": checkpoint.source["period_start"], "To": max(checkpoint.source["period_end"], timezone.localdate().isoformat()),
            "Currency": checkpoint.source["movement_currency"], "VoucherTypes": types, "Ledgers": ledgers,
            "Retained": records, "InvoiceBackfill": vouchers,
            "AllocationBackfill": [row["voucher_guid"] for row in allocation_rows],
            "SalesVoucherTypes": [name for name in types if invoice_backfill and category(name, categories) == "sales"]}


def load(connection, scope, intent=None):
    """Validate the signed package from the current window or the retained legacy directory."""
    folder = getattr(settings, "TALLY_FINANCIAL_REFERENCE_DIRECTORY", "")
    connected = bool((intent or {}).get("connected"))
    decision = company_authority(connection, scope) if connected else routine_authority(connection, scope)
    if not decision:
        return None
    checkpoint = _checkpoint(connection, scope)
    if not checkpoint and not (connected and intent.get("initial")):
        return None
    try:
        envelope = (intent or {}).get("envelope")
        if connected:
            return connected_plan(envelope, intent, connection, scope, decision, checkpoint) if envelope else None
        if envelope is None and folder:
            path = Path(folder) / f"{connection.pk}-{checkpoint.publication.sync_id}.json"
            with path.open("rb") as archive:
                raw = archive.read(MAX_PACKET_BYTES + 1)
            if len(raw) <= MAX_PACKET_BYTES:
                envelope = json.loads(raw)
        return verify_envelope(envelope, intent, connection, scope, decision, checkpoint) if envelope else None
    except (OSError, ValueError, TypeError, KeyError, RecursionError, InvalidSignature, ValidationError, PermissionDenied):
        return None


def verify_envelope(envelope, intent, connection, scope, decision, checkpoint):
    package = envelope["payload"]
    key = Ed25519PublicKey.from_public_bytes(bytes.fromhex(decision.details["verifier_public_key"]))
    key.verify(bytes.fromhex(envelope["signature"]), signature_message(package))
    if "observation" in package:
        package = compile_live_observation(package, intent, connection, scope, decision, checkpoint)
        if package.get("no_change"):
            return package
    plan = validate_package(package, decision, checkpoint)
    return {**plan, "attestation_sha256": canonical_hash(envelope),
            "routine_policy_sha256": canonical_hash(decision.details),
            "authorization": decision.details.get("authorization", "independent_review"),
            "signed_payload_sha256": signature_message(envelope["payload"]).decode().rsplit(":", 1)[1],
            "verifier_signature": envelope["signature"]}


def connected_plan(payload, intent, connection, scope, decision, checkpoint):
    # The connector HTTP transport sends the typed observation with web JSON casing.
    observation = payload.get("observation")
    if not isinstance(observation, dict):
        raise ValidationError("Supply the current voucher observation.")
    normalized = {key[0].upper() + key[1:]: value for key, value in observation.items() if key}
    if len(normalized) != len(observation):
        raise ValidationError("The voucher observation has ambiguous fields.")
    payload = {**payload, "observation": normalized}
    if intent.get("initial"):
        if checkpoint:
            raise ValidationError("An initial import cannot replace the published financial history.")
        if intent.get("initial_paged"):
            return paged_initial_plan(payload, intent, connection, scope, decision)
        basis = initial_basis(connection, scope)
        balances = normalized.get("AffectedLedgers")
        if (payload["voucher_types"] != basis["VoucherTypes"]
                or not isinstance(balances, list) or len(balances) != len(basis["Ledgers"])
                or {row["ledger_guid"] for row in balances} != basis["Ledgers"].keys()):
            raise ValidationError("The initial observation does not cover the verified master catalog.")
        package = compile_live_observation(payload, intent, connection, scope, decision, None)
        plan = validate_package(package, decision, None)
        return {**plan, "initial": True, "attestation_sha256": canonical_hash(payload),
                "routine_policy_sha256": canonical_hash(decision.details), "authorization": decision.details["authorization"]}
    package = compile_live_observation(payload, intent, connection, scope, decision, checkpoint)
    # Validate against the current catalog and retained identities, including no-change observations.
    types = list(TallyVoucherType.objects.filter(connection=connection, company_id=connection.company_id)
                 .order_by("name").values_list("name", flat=True))
    retained = finance.retained_financial_versions(connection.pk, scope["workspace_revision"], scope["epoch"])
    result = payload["observation"]
    if package.get("no_change"):
        if (payload["voucher_types"] != types or retained.only("external_id").count() != checkpoint.record_count
                or finance._paged_movement_census(retained) != result["CensusSha256"]):
            raise ValidationError("The no-change census differs from the committed checkpoint.")
        return package
    previous = {row.external_id: row for row in retained}
    changes = result["Vouchers"]
    incoming = {row["voucher_guid"]: row for row in changes}
    if (payload["voucher_types"] != types or len(previous) != checkpoint.record_count or len(incoming) != len(changes)
            or len(previous.keys() | incoming) != result["VoucherCount"]):
        raise ValidationError("The observation differs from the committed voucher catalog or census.")
    plan = validate_package(package, decision, checkpoint)
    return {**plan, "attestation_sha256": canonical_hash(payload),
            "routine_policy_sha256": canonical_hash(decision.details), "authorization": decision.details["authorization"]}


def paged_initial_plan(payload, intent, connection, scope, decision):
    basis = initial_basis(connection, scope, paged=True)
    observed = payload["observation"]
    fields = {"Company", "Epoch", "Publication", "From", "To", "ObservedAt", "Currency", "CensusSha256",
              "ReferenceSha256", "VoucherCount", "VoucherBatches", "LedgerCount", "LedgerBatches",
              "VoucherDigests", "LedgerDigests"}
    if (set(payload) != {"authority", "connection", "request", "nonce", "observation", "voucher_types"}
            or set(observed) != fields or payload["authority"] != decision.pk or payload["connection"] != connection.pk
            or payload["request"] != intent["request"] or payload["nonce"] != intent["nonce"]
            or payload["voucher_types"] != basis["VoucherTypes"]
            or observed["Company"] != basis["Company"] or observed["Epoch"] != basis["Epoch"]
            or observed["Publication"] != basis["Publication"]):
        raise PermissionDenied("This first accounting manifest is outside the admitted company and catalog.")
    from_date, to_date = date.fromisoformat(observed["From"]), date.fromisoformat(observed["To"])
    stamp = parse_datetime(observed["ObservedAt"])
    started = parse_datetime(intent["started_at"])
    if (stamp is None or timezone.is_naive(stamp) or not started <= stamp <= timezone.now()
            or timezone.now() - stamp > MAX_EVIDENCE_AGE or from_date.day != 1 or not from_date <= to_date
            or to_date != timezone.localdate(started)
            or (to_date.year - from_date.year) * 12 + to_date.month - from_date.month >= 12):
        raise ValidationError("Supply the exact fresh financial period of the first capture.")
    counts = [observed[key] for key in ("VoucherCount", "VoucherBatches", "LedgerCount", "LedgerBatches")]
    if any(type(count) is not int for count in counts):
        raise ValidationError("Supply explicit voucher and ledger batch counts.")
    vouchers, voucher_batches, ledgers, ledger_batches = counts
    if (ledgers != len(basis["Ledgers"]) or not 0 <= vouchers <= 100000
            or not (vouchers + 99) // 100 <= voucher_batches <= vouchers
            or not (ledgers + 99) // 100 <= ledger_batches <= ledgers
            or not fullmatch(r"[0-9a-f]{64}", observed["ReferenceSha256"])):
        raise ValidationError("Initial accounting pages must cover the complete observed company.")
    for digests, count in ((observed["VoucherDigests"], voucher_batches), (observed["LedgerDigests"], ledger_batches)):
        if (not isinstance(digests, list) or len(digests) != count
                or any(not isinstance(digest, str) or not fullmatch(r"[0-9a-f]{64}", digest) for digest in digests)):
            raise ValidationError("Supply the exact content digest for each first-import page.")
    capture = {"protocol": finance.PROTOCOL, "capture_type": finance.HISTORY, "company_guid": observed["Company"],
               "transport": "XML", "completeness": "COMPLETE", "period_start": observed["From"],
               "period_end": observed["To"], "accounting_date": observed["To"], "base_currency": observed["Currency"],
               "voucher_scope": finance.POSTED_MOVEMENTS, "envelope_sha256": observed["CensusSha256"]}
    serializer = SyncStartSerializer(data={
        "sync_id": intent["sync_id"], "tally_company_identifier": observed["Company"], "source_snapshot_at": stamp,
        "expected_batches": ledger_batches, "total_ledger_count": ledgers, "expected_voucher_batches": voucher_batches,
        "total_voucher_count": vouchers, "financial_capture": capture, "routine_finance": True,
    })
    serializer.is_valid(raise_exception=True)
    start = serializer.validated_data
    start.pop("routine_finance")
    approval = {"reference_sha256": observed["ReferenceSha256"], "batch_sha256": [],
                "initial_voucher_digests": observed["VoucherDigests"], "initial_ledger_digests": observed["LedgerDigests"],
                "manifest": _json({"capture": start["financial_capture"], "sync_id": start["sync_id"],
                                   "source_snapshot_at": start["source_snapshot_at"], "ledger_batches": ledger_batches,
                                   "ledger_count": ledgers, "voucher_batches": voucher_batches, "voucher_count": vouchers})}
    finance.check_manifest({**start, "_routine_finance": {"initial": True, "initial_paged": True}},
                           start["financial_capture"], approval)
    return {"start": _json(start), "batches": [], "voucher_types": basis["VoucherTypes"], "approval": approval,
            "authority": decision.pk, "expires": (stamp + MAX_EVIDENCE_AGE).isoformat(), "initial": True,
            "initial_paged": True, "attestation_sha256": canonical_hash(payload),
            "routine_policy_sha256": canonical_hash(decision.details), "authorization": decision.details["authorization"]}


def verifier_registration(state, scope, decision, owner, request):
    entry = state.installations[owner]
    binding = _binding(scope)
    context = routine_scope(scope)
    if not context or state.pause or entry.get("window") or context["installation"] != owner:
        raise PermissionDenied("Verifier registration requires the active company and an idle enrolled connector.")
    challenge = entry.get("verifier_challenge") or {}
    fresh = challenge.get("binding") == binding and challenge.get("scope") == context and (
        timezone.now() - parse_datetime(challenge["created_at"]) < MAX_EVIDENCE_AGE)
    if request.data["action"] == "routine_finance_registration":
        if not fresh:
            challenge = {"binding": binding, "scope": context, "nonce": str(uuid4()),
                         "purpose": "stockflow:tally-verifier-registration:v1", "created_at": timezone.now().isoformat()}
            entry["verifier_challenge"] = challenge
            state.save(update_fields=["installations"])
        return {"statement": challenge, "registered_key": registered_key(state, owner, scope),
                "authorized_key": decision.details["verifier_public_key"] if decision else None}
    if not fresh:
        raise PermissionDenied("The verifier registration challenge expired. Refresh the connector status.")
    public_key, signature = request.data.get("public_key"), request.data.get("signature")
    if (not isinstance(public_key, str) or not fullmatch(r"[0-9a-f]{64}", public_key)
            or not isinstance(signature, str) or not fullmatch(r"[0-9a-f]{128}", signature)):
        raise ValidationError("The verifier registration proof is malformed.")
    try:
        Ed25519PublicKey.from_public_bytes(bytes.fromhex(public_key)).verify(
            bytes.fromhex(signature), signature_message(challenge))
    except (ValueError, InvalidSignature) as error:
        raise PermissionDenied("The verifier could not prove its key for this exact company.") from error
    if registered_key(state, owner, scope) == public_key:
        return {"registered": True}
    entry["verifier_candidate"] = {"binding": binding, "scope": context, "public_key": public_key,
                                   "submitted_at": timezone.now().isoformat()}
    entry.pop("verifier_challenge", None)
    state.save(update_fields=["installations"])
    return {"registered": True}


def registered_key(state, owner, scope):
    candidate = state.installations.get(owner, {}).get("verifier_candidate") or {}
    return candidate.get("public_key") if (scope and candidate.get("binding") == _binding(scope)
                                          and candidate.get("scope") == routine_scope(scope)) else None


def compile_live_observation(payload, intent, connection, scope, decision, checkpoint):
    if (not intent or set(payload) != {"authority", "connection", "request", "nonce", "observation", "voucher_types"}
            or payload["authority"] != decision.pk or payload["connection"] != connection.pk
            or payload["request"] != intent["request"] or payload["nonce"] != intent["nonce"]):
        raise PermissionDenied("The live observation belongs to another verifier invocation.")
    result = payload["observation"]
    initial = bool(intent.get("initial") and checkpoint is None)
    start_date, end_date = (date.fromisoformat(result[key]) for key in ("From", "To"))
    observed_at = parse_datetime(result["ObservedAt"])
    if (observed_at is None or timezone.is_naive(observed_at) or not observed_at <= timezone.now()
            or (not initial and (not checkpoint or checkpoint.publication.source_snapshot_at >= observed_at
                or UUID(result["Publication"]) != checkpoint.publication.sync_id
                or result["From"] != checkpoint.source["period_start"] or result["Currency"] != checkpoint.source["movement_currency"]))
            or (initial and (result["Publication"] != str(UUID(int=0)) or start_date.day != 1
                or end_date != timezone.localdate(parse_datetime(intent["started_at"]))
                or (end_date.year - start_date.year) * 12 + end_date.month - start_date.month >= 12
                or not fullmatch(r"[A-Z]{3}", result["Currency"])))
            or timezone.now() - observed_at > MAX_EVIDENCE_AGE or observed_at < parse_datetime(intent["started_at"])
            or result["Company"] != scope["company_guid"] or result["Epoch"] != scope["epoch"]
            or not start_date <= end_date <= timezone.localdate()
            or type(result["VoucherCount"]) is not int
            or not (0 if initial else checkpoint.record_count) <= result["VoucherCount"] <= 100000
            or not fullmatch(r"[0-9a-f]{64}", result["CensusSha256"])
            or not fullmatch(r"[0-9a-f]{64}", result["ReferenceSha256"])
            or not isinstance(result["Vouchers"], list) or len(result["Vouchers"]) > 1000):
        raise PermissionDenied("The live observation is stale, incomplete or outside the committed financial scope.")

    if initial and (result["VoucherCount"] != len(result["Vouchers"])
                    or any(row["accounting_effect"] == "UNKNOWN" for row in result["Vouchers"])):
        raise ValidationError("Initial voucher identities and accounting effects are incomplete.")
    if not initial and not result["Vouchers"]:
        if result["VoucherCount"] != checkpoint.record_count or result["AffectedLedgers"]:
            raise ValidationError("A no-change observation cannot add coverage or balances.")
        return {"no_change": True}

    capture = {"protocol": finance.PROTOCOL, "company_guid": result["Company"], "capture_type": finance.HISTORY,
               "transport": "XML", "completeness": "COMPLETE", "voucher_scope": finance.POSTED_MOVEMENTS,
               "period_start": result["From"], "period_end": result["To"], "accounting_date": result["To"],
               "base_currency": result["Currency"], **({} if initial else {"movement_base": result["Publication"]}),
               "movement_balances": result["AffectedLedgers"], "envelope_sha256": result["CensusSha256"]}
    rows = result["Vouchers"]
    batches = [{"batch_index": index // 100, "company_guid": result["Company"],
                "envelope_sha256": result["CensusSha256"], "vouchers": rows[index:index + 100]}
               for index in range(0, len(rows), 100)]
    start = {"sync_id": intent["sync_id"], "tally_company_identifier": result["Company"],
             "source_snapshot_at": result["ObservedAt"], "expected_batches": 0, "total_ledger_count": 0,
             "expected_voucher_batches": len(batches), "total_voucher_count": len(rows), "financial_capture": capture}
    serializer = SyncStartSerializer(data=start)
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    hashes = []
    for batch in batches:
        serializer = ActualVoucherBatchInput(data=batch)
        serializer.is_valid(raise_exception=True)
        hashes.append(canonical_hash(finance.voucher_batch(serializer.validated_data)))
    approval = {"reference_sha256": result["ReferenceSha256"], "batch_sha256": hashes,
                "manifest": _json({"capture": data["financial_capture"], "sync_id": data["sync_id"],
                    "source_snapshot_at": data["source_snapshot_at"], "ledger_batches": 0, "ledger_count": 0,
                    "voucher_batches": len(batches), "voucher_count": len(rows)})}
    return {"authority": decision.pk, "start": start, "approval": approval,
            "batches": batches, "voucher_types": payload["voucher_types"]}


def connector_action(state, owner, request):
    from . import fleet

    scope = finance.require_actual(state.connection, request.auth)
    action = request.data["action"]
    if action in {"routine_finance_registration", "routine_finance_register"}:
        return verifier_registration(state, scope, routine_authority(state.connection, scope), owner, request)
    terminal = fleet.published_window(state, owner)
    window = state.installations[owner].get("window") or {}
    connected = bool(window.get(CONNECTED))
    decision = company_authority(state.connection, scope, state, owner) if connected else routine_authority(state.connection, scope)
    if (not decision or not terminal or not (connected or window.get(LIVE)) or state.pause
            or scope["manual_customer_refresh"]["installation"] != owner):
        raise PermissionDenied("Live finance requires an authorized verifier and its completed master request.")
    if connected or action not in {"routine_finance_basis", "routine_finance_submit"}:
        fleet.require_window(state, owner, request, admitted=True)
    if action in {ledger_outstandings.PLAN, ledger_outstandings.SUBMIT}:
        if not connected:
            raise PermissionDenied("Ledger Outstandings requires the exact enrolled company.")
        checkpoint = _checkpoint(state.connection, scope)
        receipt = window.get("verification_intent", {}).get("no_change_receipt")
        if receipt and (not checkpoint or receipt["publication"] != checkpoint.publication_id):
            raise PermissionDenied("The financial checkpoint changed after the no-change read.")
        return ledger_outstandings.connector_action(state, scope, decision, terminal, window, request, checkpoint)
    intent = window.get("verification_intent")
    if action == "routine_finance_prepare":
        if not intent:
            intent = {"nonce": str(uuid4()), "sync_id": str(uuid4()), "request": terminal.pk, "authority": decision.pk,
                      "started_at": timezone.now().isoformat()}
            if connected:
                intent["connected"] = True
                if window.get(INITIAL):
                    intent["initial"] = True
                if window.get(INITIAL_PAGED):
                    intent["initial_paged"] = True
            window["verification_intent"] = intent
            state.save(update_fields=["installations"])
        if not connected:
            return {"verifying": True}
    if not intent or intent["authority"] != decision.pk:
        raise PermissionDenied("The live verifier has no current financial invocation.")
    if action in {"routine_finance_basis", "routine_finance_prepare"}:
        if (timezone.now() - parse_datetime(intent["started_at"]) >= VERIFIER_START_LIMIT
                or intent.get("finished") or "envelope" in intent):
            raise PermissionDenied("The protected verifier invocation is closed or too old to start.")
        basis = initial_basis(state.connection, scope, paged=bool(intent.get("initial_paged"))) if intent.get("initial") else live_basis(
            state.connection, scope, invoice_backfill=True,
            allocation_backfill=connected and request.data.get("supports_allocation_backfill") is True,
        )
        return {"basis": basis, "authority": decision.pk, "intent": intent,
                "connection": state.connection_id, "company": scope["company"], "endpoint": scope["endpoint"],
                "runtime": scope["manual_customer_refresh"]}
    if action == "routine_finance_submit":
        envelope = request.data.get("envelope")
        checkpoint = _checkpoint(state.connection, scope)
        if connected:
            if ((not checkpoint and not intent.get("initial")) or not isinstance(envelope, dict)
                    or len(json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode()) > MAX_PACKET_BYTES
                    or (not intent.get("initial_paged") and timezone.now() >= parse_datetime(intent["started_at"]) + MAX_EVIDENCE_AGE)):
                raise ValidationError("The voucher observation is outside the current bounded request.")
            if intent.get("envelope") == envelope:
                return {"accepted": True}
            receipt = intent.get("no_change_receipt")
            if receipt and checkpoint and receipt == {"digest": canonical_hash(envelope), "publication": checkpoint.publication_id}:
                return {"accepted": True, "no_change": True}
            if intent.get("finished") or "envelope" in intent:
                raise PermissionDenied("The current voucher observation is already sealed.")
            try:
                plan = connected_plan(envelope, intent, state.connection, scope, decision, checkpoint)
            except (ValueError, TypeError, KeyError, RecursionError, ValidationError, PermissionDenied) as error:
                raise ValidationError("The voucher observation failed scope or reconciliation checks.") from error
            if plan.get("no_change") and request.data.get("finish_no_change") is True:
                intent["finished"] = True
                intent["no_change_receipt"] = {"digest": canonical_hash(envelope), "publication": checkpoint.publication_id}
                observation = envelope["observation"]
                window["verified_financial_through"] = observation.get("to") or observation["To"]
                state.save(update_fields=["installations"])
                return {"accepted": True, "no_change": True}
            intent["envelope"] = envelope
            state.save(update_fields=["installations"])
            return {"accepted": True}
        if (not checkpoint or not isinstance(envelope, dict) or set(envelope) != {"payload", "signature"}
                or not isinstance(envelope["payload"], dict) or "observation" not in envelope["payload"]
                or not isinstance(envelope["signature"], str) or not fullmatch(r"[0-9a-f]{128}", envelope["signature"])
                or len(json.dumps(envelope, separators=(",", ":"), ensure_ascii=False).encode()) > MAX_PACKET_BYTES
                or timezone.now() >= parse_datetime(intent["started_at"]) + VERIFIER_WINDOW):
            raise ValidationError("The signed verifier response is outside the current bounded request.")
        if intent.get("envelope") == envelope:
            return {"accepted": True}
        if intent.get("finished") or "envelope" in intent:
            raise PermissionDenied("The current verifier response is already sealed.")
        try:
            verify_envelope(envelope, intent, state.connection, scope, decision, checkpoint)
        except (ValueError, TypeError, KeyError, RecursionError, InvalidSignature, ValidationError, PermissionDenied) as error:
            raise PermissionDenied("The signed financial evidence failed signature or reconciliation checks.") from error
        intent["envelope"] = envelope
        state.save(update_fields=["installations"])
        return {"accepted": True}
    if receipt := intent.get("no_change_receipt"):
        checkpoint = _checkpoint(state.connection, scope)
        if checkpoint and receipt["publication"] == checkpoint.publication_id:
            return {"no_change": True}
        raise PermissionDenied("The financial checkpoint changed after the no-change read.")
    plan = load(state.connection, scope, intent)
    if not plan or not (plan.get("no_change") or plan["start"]["sync_id"] == intent["sync_id"]):
        return {"pending": True}
    intent["finished"] = True
    if plan.get("no_change"):
        if connected:
            observation = intent["envelope"]["observation"]
            window["verified_financial_through"] = observation.get("to") or observation["To"]
        intent.pop("envelope", None)
        state.save(update_fields=["installations"])
        return {"no_change": True}
    window[SLOT] = assignment(plan)
    state.save(update_fields=["installations"])
    return {"plan": {key: plan[key] for key in ("start", "batches", "voucher_types")}}


def validate_package(package, decision, checkpoint):
    if (not isinstance(package, dict) or set(package) != {"authority", "start", "approval", "batches", "voucher_types"}
            or package["authority"] != decision.pk or not isinstance(package["batches"], list)
            or not isinstance(package["start"], dict)
            or set(package["start"]) != {"tally_company_identifier", "sync_id", "source_snapshot_at", "expected_batches",
                "total_ledger_count", "expected_voucher_batches", "total_voucher_count", "financial_capture"}):
        raise PermissionDenied("The verifier evidence belongs to a different financial authorization.")
    types = package["voucher_types"]
    if (not isinstance(types, list) or not 1 <= len(types) <= 500
            or any(not isinstance(name, str) or not name.strip() or len(name) > 100 for name in types)
            or len({name.casefold() for name in types}) != len(types)):
        raise ValidationError("Supply the verified native voucher type catalog with the financial evidence.")
    serializer = SyncStartSerializer(data=package["start"])
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    capture = data.get("financial_capture", {})
    observed = data["source_snapshot_at"]
    approval = package["approval"]
    initial = checkpoint is None
    current_source = ({"company_guid": decision.details["scope"]["company_guid"]} if initial else checkpoint.source)
    if (capture.get("protocol") != finance.PROTOCOL or capture.get("voucher_scope") != finance.POSTED_MOVEMENTS
            or (initial and ("movement_base" in capture or "movement_balances" not in capture))
            or (not initial and (capture.get("movement_base") != checkpoint.publication.sync_id
                or capture.get("base_currency") != current_source.get("movement_currency")
                or str(capture.get("period_start")) != current_source.get("period_start")
                or observed <= checkpoint.publication.source_snapshot_at))
            or str(capture.get("company_guid")) != current_source["company_guid"]
            or data.get("tally_company_identifier") != current_source["company_guid"]
            or timezone.now() - observed > MAX_EVIDENCE_AGE
            or not finance.valid_approval(approval, allow_empty=initial)):
        raise PermissionDenied("Routine evidence requires fresh posted movements for the exact current checkpoint.")
    if initial:
        data["_routine_finance"] = {"initial": True}
    finance.check_manifest(data, capture, approval)
    data.pop("_routine_finance", None)
    batch_hashes = []
    count = 0
    for index, batch in enumerate(package["batches"]):
        serializer = ActualVoucherBatchInput(data=batch)
        serializer.is_valid(raise_exception=True)
        row = finance.voucher_batch(serializer.validated_data)
        if (row["batch_index"] != index or row["envelope_sha256"] != capture["envelope_sha256"]
                or row["company_guid"] != current_source["company_guid"]
                or any(voucher["voucher_type"] not in types for voucher in row["vouchers"])):
            raise ValidationError("The signed batches do not match the ordered financial manifest.")
        batch_hashes.append(canonical_hash(row))
        count += len(row["vouchers"])
    if batch_hashes != approval["batch_sha256"] or count != data["total_voucher_count"]:
        raise ValidationError("The signed batches do not cover the financial run.")
    return {"start": _json(data), "batches": package["batches"], "voucher_types": types,
            "approval": approval, "authority": decision.pk,
            "expires": (observed + MAX_EVIDENCE_AGE).isoformat()}


def matches_start(plan, data):
    return bool(plan and plan["start"] == _json(data))


def assignment(plan):
    return {"sync_id": plan["start"]["sync_id"], "authority": plan["authority"],
            "approval_sha256": canonical_hash(plan["approval"]), "attestation_sha256": plan["attestation_sha256"]}


def finish_interrupted(state, window):
    from .scheduling import WorkBlocked

    intent = window.get("verification_intent")
    if (intent and not intent.get("connected") and not intent.get("finished")
            and timezone.now() < parse_datetime(intent["started_at"]) + VERIFIER_WINDOW):
        raise WorkBlocked("The protected verifier may still hold the original Tally provider window.")
    if intent:
        intent.pop("envelope", None)
    saved = window.get(SLOT)
    if not saved:
        return
    run = TallySyncRun.objects.select_for_update(of=("self",)).filter(sync_id=saved["sync_id"], company_id=state.scope["brand"],
        connection_id=state.connection_id, workspace_revision=state.workspace_revision, status="RUNNING",
        snapshot__reconciliation__financial_capture__routine_authority=saved["authority"],
        snapshot__reconciliation__financial_capture__approval_sha256=saved["approval_sha256"],
        snapshot__reconciliation__provider_window=window["id"]).first()
    if run:
        now = timezone.now()
        TallySyncRun.objects.filter(pk=run.pk).update(status="FAILED", completed_at=now,
            errors=["Verified financial synchronization was interrupted before publication."])
        TallyOutstandingSnapshot.objects.filter(sync_run=run, status="PENDING").update(status="FAILED", completed_at=now)
