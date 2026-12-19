"""Installation authority and pause evidence in the existing Brand transaction."""

from datetime import timedelta
from hashlib import sha256
from secrets import compare_digest, token_urlsafe
from uuid import uuid4

from django.conf import settings
from django.core import signing
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.business.datasets import operating_context
from apps.business.historical_ownership import canonical_digest

from .company_observations import credential_fingerprint
from .connection_lifecycle import guid
from .models import (
    TallyAgent, TallyFleetState, TallyInvoiceSyncJob, TallyLedgerSyncJob, TallyManagementAudit, TallySyncRequest, TallySyncRun,
)
from .scheduling import WorkBlocked, finish_request

PROTOCOL = 1
SALT = "stockflow.tally.fleet-recovery"
JOURNAL = {"CLEAR", "OPEN", "REPORT_PENDING", "POSSIBLE_SEND", "UNAVAILABLE"}
COMPLETION = {"provider_idle", "ledger", "invoice"}
HOLD = Q(status__in=("CLAIMED", "PROCESSING", "UNKNOWN_OUTCOME", "AWAITING_RECONCILIATION")) | Q(
    status="NEEDS_REVIEW", error_code__in=("OUTCOME_UNKNOWN", "UNKNOWN_OUTCOME"),
)
GUIDANCE = {
    "UNACCOUNTED_INSTALLATION": "Account for all installations and outstanding invitations before proceeding.",
    "INSTALLATION_ACK_MISSING": "Bring the enrolled installation online to acknowledge this pause.",
    "INSTALLATION_CREDENTIAL_CHANGED": "Review the original enrollment and its credential history.",
    "PROVIDER_WINDOW_OPEN": "Recover the original provider operation and confirm its terminal result.",
    "PROVIDER_COMPLETION_UNCONFIRMED": "Establish the original provider operation's terminal result.",
    "MASTER_EXPIRED_HELD": "Verify the original master request before using a scoped recovery.",
    "LEGACY_MASTER_CLAIM": "Account for the original legacy worker through the approved isolation process.",
    "REPORT_PENDING": "Recover the original protected report from its installation.",
    "OBSERVATION_REPORT_PENDING": "Recover the original scoped observation report.",
    "POSSIBLE_SEND": "Review the original accounting attempt and retain its possible-send evidence.",
    "UNAVAILABLE": "Restore access to the original installation journal.",
}


def require_synthetic():
    from .invoice_rehearsal import _require_disposable_database

    if getattr(settings, "TALLY_ACTUAL_DOCKER_QUALIFICATION", False):
        from .master_sync import require_actual_database

        require_actual_database()
        return
    if not getattr(settings, "TALLY_SYNTHETIC_FLEET_ENABLED", False):
        raise PermissionDenied("Synthetic fleet control is disabled.")
    _require_disposable_database(financial=True)


def state_for(connection):
    return TallyFleetState.objects.filter(connection=connection,
        workspace_revision=operating_context(connection.company_id).provenance).first()


def scope_for(connection, connector, *, revision=None):
    return {"brand": connection.company_id, "dataset": connection.dataset_id, "connection": connection.pk,
            "company_guid": str(connection.dataset_observed_guid),
            "revision": revision if revision is not None else operating_context(connection.company_id).provenance,
            "registration": connector.pk, "credential": credential_fingerprint(connector)}


def public_scope(state):
    return {key: state.scope[key] for key in ("brand", "dataset", "connection", "company_guid", "revision")}


def current_credential(state, *, historical=False):
    agent = TallyAgent.objects.filter(connection_id=state.connection_id, pk=state.scope["registration"],
        revoked_at__isnull=True, is_active=True, is_preparation_only=False).exclude(token_hash="").first()
    revision = state.workspace_revision if historical else None
    return agent is not None and scope_for(state.connection, agent, revision=revision) == state.scope


def monitor_exists(brand_id):
    return TallyFleetState.objects.filter(connection__company_id=brand_id).exists()


def audit(state, action, actor=None, **details):
    from .incidents import enqueue_work

    enqueue_work(state.scope["brand"], "fleet")
    return TallyManagementAudit.objects.create(company_id=state.scope["brand"], connection_id=state.connection_id,
        actor=actor, action=action, details={"scope": public_scope(state), **details})


def digest(secret):
    return sha256(secret.encode()).hexdigest()


def enrollment(state, actor, *, device=None):
    if state.pause or not current_credential(state) or len(state.installations) >= 32:
        raise WorkBlocked("Enrollment is fenced or the installation census is full.")
    secret = token_urlsafe(32)
    key = str(uuid4())
    state.installations[key] = {"invitation": digest(secret),
        "expires_at": (timezone.now() + timedelta(minutes=5 if device else 15)).isoformat()}
    if device:
        state.installations[key].update(device=str(device), attempts=0)
    state.save(update_fields=["installations"])
    audit(state, "FLEET_INVITED", actor, enrollment=key)
    return {"enrollment": key, "invitation": secret}


def enroll(state, auth, body, *, device_pairing=False):
    if state.pause or not current_credential(state) or scope_for(state.connection, auth) != state.scope:
        raise WorkBlocked("Enrollment is fenced or the registration changed.")
    key, local = guid(body.get("enrollment")), guid(body.get("installation"))
    invite = body.get("invitation")
    entry = state.installations.get(str(key), {})
    proof = entry.get("invitation")
    if entry.get("device") and (entry["device"] != str(local) or not device_pairing):
        raise PermissionDenied("Use the code in the device pairing workflow.")
    if (not key or not local or type(body.get("protocol")) is not int or body["protocol"] != PROTOCOL or not isinstance(invite, str)
            or not 30 <= len(invite) <= 90 or not proof or not compare_digest(proof, digest(invite))
            or timezone.now().isoformat() > entry["expires_at"]):
        raise PermissionDenied("A current administrator-issued installation invitation is required.")
    if any(row.get("installation") == str(local) for row in state.installations.values()):
        raise WorkBlocked("This journal identity is already enrolled. Check for a copied installation.")
    secret = token_urlsafe(32)
    state.installations[str(key)] = {"installation": str(local), "secret": digest(secret),
        "protocol": PROTOCOL, "enrolled_at": timezone.now().isoformat()}
    state.save(update_fields=["installations"])
    audit(state, "FLEET_ENROLLED", installation=str(key), journal=str(local))
    return {"installation": str(key), "secret": secret}


def authenticate(state, auth, request):
    key = request.headers.get("X-Tally-Installation", "")
    secret = request.headers.get("X-Tally-Installation-Key", "")
    entry = state.installations.get(key) if len(key) == 36 and 30 <= len(secret) <= 90 else None
    if (not isinstance(auth, TallyAgent) or not entry or not entry.get("secret") or entry.get("revoked")
            or entry.get("protocol") != PROTOCOL or not current_credential(state)
            or scope_for(state.connection, auth) != state.scope
            or not compare_digest(entry["secret"], digest(secret))):
        raise PermissionDenied("This fleet requires an enrolled installation and its current credential.")
    return key


def connector_access(request):
    auth = request.auth
    if not monitor_exists(auth.company.pk):
        return None, None
    if not isinstance(auth, TallyAgent):
        raise PermissionDenied("Legacy connector access is held in a managed fleet.")
    if auth.is_preparation_only:
        return None, None
    state = state_for(auth.connection)
    if state is None:
        raise PermissionDenied("Enroll this exact workspace generation before starting connector work.")
    return state, authenticate(state, auth, request)


def prevent_new(connection):
    if TallyFleetState.objects.filter(connection=connection).exclude(pause={}).exists():
        raise WorkBlocked("The connection is paused for fleet drain.")


def invoice_connection_hold(connection):
    state = state_for(connection)
    if state and state.pause:
        return "PAUSED", "Tally synchronization is paused. Resume the connection before syncing this invoice."
    seen = connection.connector_last_seen_at
    if connection.status != "CONNECTED" or (state and (not seen or seen < timezone.now() - timedelta(seconds=90))):
        return "OFFLINE", "Open the Windows connector and the active company in Tally before syncing this invoice."
    return None, None


def require_window(state, owner, request, *, admitted=False):
    if state is None:
        return
    if not admitted:
        prevent_new(state.connection)
    window = state.installations[owner].get("window")
    if not window or window["id"] != request.headers.get("X-Tally-Provider-Window"):
        raise WorkBlocked("Obtain an exact installation provider window before starting work.")


def require_owner(state, owner, saved):
    if state and saved != owner:
        raise PermissionDenied("The original enrolled installation must report this work.")


def completion(payload):
    if (not isinstance(payload, dict) or set(payload) != COMPLETION or type(payload.get("provider_idle")) is not bool
            or any(not isinstance(payload[field], str) or payload[field] not in JOURNAL for field in ("ledger", "invoice"))):
        raise ValidationError("Provide the complete bounded provider and journal summary.")
    return payload


def _recover_published_window(state, owner, evidence, terminal):
    from .ledger_voucher_sync import finish_interrupted
    from . import routine_financial

    entry = state.installations[owner]
    finish_interrupted(state, entry["window"])
    routine_financial.finish_interrupted(state, entry["window"])
    entry["last_window"] = {**entry.pop("window"), "completion": evidence, "publication": terminal.sync_run_id}
    state.save(update_fields=["installations"])
    audit(state, "FLEET_PUBLICATION_RECOVERED", installation=owner, request=terminal.pk,
          window=entry["last_window"]["id"], pause=state.pause["id"], completion=evidence)


def operate(state, owner, action, body):
    from .invoice_setup_verification import SLOT, close_interrupted
    from .installed_regularization import SLOT as REGULARIZATION_SLOT
    from .ledger_voucher_sync import finish_interrupted
    from . import routine_financial

    entry = state.installations[owner]
    if action == "open":
        prevent_new(state.connection)
        if entry.get("window"):
            raise WorkBlocked("The original provider window remains unresolved.")
        if any(any(key in item.get("window", {}) for key in ("optional_invoice", SLOT, REGULARIZATION_SLOT))
               for item in state.installations.values()):
            raise WorkBlocked("The original invoice provider window must close first.")
        entry["window"] = {"id": str(uuid4()), "opened_at": timezone.now().isoformat()}
    elif action == "close":
        supplied = body.get("window")
        previous = entry.get("last_window", {})
        evidence = completion(body.get("completion"))
        if not entry.get("window") and previous.get("id") == supplied and previous.get("completion") == evidence:
            return status(state)
        if not entry.get("window") or entry["window"]["id"] != supplied or evidence["provider_idle"] is not True:
            raise WorkBlocked("The original provider window and terminal transport evidence are required.")
        if body.get("unassigned_only") is True and (
            set(entry["window"]) != {"id", "opened_at"} or not clean(evidence)
        ):
            raise WorkBlocked("Recover the original assigned work or protected accounting journal first.")
        close_interrupted(state, owner, entry["window"])
        finish_interrupted(state, entry["window"])
        routine_financial.finish_interrupted(state, entry["window"])
        entry["last_window"] = {**entry.pop("window"), "completion": evidence}
        audit(state, "FLEET_WINDOW_CLOSED", installation=owner, window=entry["last_window"]["id"], completion=evidence)
    elif action == "recover_published":
        evidence = completion(body.get("completion"))
        if not state.pause or body.get("pause") != state.pause["id"] or not evidence["provider_idle"]:
            raise WorkBlocked("Recovery requires the exact current pause and idle installation.")
        terminal = published_window(state, owner)
        if not terminal:
            raise WorkBlocked("The original window has no matching authoritative publication.")
        _recover_published_window(state, owner, evidence, terminal)
        return status(state)
    elif action == "ack":
        pause = state.pause
        if not pause or body.get("pause") != pause["id"] or owner not in pause["census"]:
            raise WorkBlocked("This acknowledgment does not belong to the current fleet pause.")
        evidence = completion(body.get("completion"))
        previous = pause["acks"].get(owner)
        if previous and previous["completion"] == evidence:
            return status(state)
        if previous and clean(previous["completion"]):
            raise WorkBlocked("The pause already has different positive evidence.")
        if entry.get("window") and evidence["provider_idle"]:
            terminal = published_window(state, owner) if body.get("recover_published") is True else None
            if terminal:
                _recover_published_window(state, owner, evidence, terminal)
            else:
                raise WorkBlocked("The pause still has an open provider window.")
        pause["acks"][owner] = {"completion": evidence, "at": timezone.now().isoformat()}
        state.save(update_fields=["pause"])
        audit(state, "FLEET_ACKNOWLEDGED", installation=owner, pause=pause["id"], completion=evidence)
        return status(state)
    else:
        raise ValidationError("Unknown fleet operation.")
    state.save(update_fields=["installations"])
    return {"window": entry["window"]["id"]} if action == "open" else status(state)


def start_master(state, owner, request):
    from . import master_sync
    from . import accounting_incremental
    from .company_onboarding import governed
    from .scheduling import require_claim
    from .invoice_setup_verification import SLOT
    from .ledger_voucher_sync import PROFILE, permitted
    from . import routine_financial

    require_window(state, owner, request)
    request_id = request.data.get("request")
    if type(request_id) is not int or not 0 < request_id < 2**63:
        raise ValidationError("Choose the exact master request.")
    row = TallySyncRequest.objects.filter(pk=request_id, connection_id=state.connection_id,
        company_id=state.scope["brand"], workspace_revision=state.workspace_revision).first()
    if not row:
        raise PermissionDenied("The original master request is required.")
    require_owner(state, owner, row.scheduling.get("fleet_owner"))
    require_claim(row, state.connection, request.auth, request.headers.get("X-Tally-Work-Lease"))
    if row.scheduling.get("provider_started"):
        raise WorkBlocked("The original master extraction was already admitted.")
    window = state.installations[owner]["window"]
    if any(key in window for key in ("master_request", "optional_invoice", SLOT)):
        raise WorkBlocked("This provider window already admitted a master read.")
    row.scheduling = {**row.scheduling, "provider_started": timezone.now().isoformat(), "fleet_window": window["id"]}
    if request.data.get("synthetic_master") is True and request.data.get(accounting_incremental.ADMISSION) is True:
        raise ValidationError("Admit exactly one provider profile per request.")
    actual = None
    finance = None
    if ((getattr(settings, "TALLY_ACTUAL_DOCKER_QUALIFICATION", False) or governed(state.connection_id))
            and request.data.get(master_sync.ADMISSION) is not True):
        raise PermissionDenied("Only the approved XML master profile is available in this service.")
    if request.data.get(master_sync.ADMISSION) is True:
        if (request.data.get("synthetic_master") is True or request.data.get(accounting_incremental.ADMISSION) is True):
            raise ValidationError("Choose one admitted capture profile.")
        actual = master_sync.require_actual(state.connection, request.auth)
        row.scheduling[master_sync.ADMISSION] = True
        if request.data.get(PROFILE) is True and permitted(actual, owner, row):
            row.scheduling[PROFILE] = True
        if (request.data.get(routine_financial.CONNECTED) is True
                and routine_financial.company_authority(state.connection, actual, state, owner)):
            if routine_financial._checkpoint(state.connection, actual):
                window[routine_financial.CONNECTED] = True
            elif request.data.get(routine_financial.INITIAL) is True:
                window[routine_financial.CONNECTED] = True
                window[routine_financial.INITIAL] = True
                if request.data.get(routine_financial.INITIAL_PAGED) is True:
                    window[routine_financial.INITIAL_PAGED] = True
        if request.data.get(routine_financial.SLOT) is True and not window.get(routine_financial.CONNECTED):
            finance = routine_financial.load(state.connection, actual)
            if finance:
                window[routine_financial.SLOT] = routine_financial.assignment(finance)
        if request.data.get(routine_financial.LIVE) is True and not finance and not window.get(routine_financial.CONNECTED):
            from .financial_baseline_review import routine_authority

            decision = routine_authority(state.connection, actual)
            if decision and routine_financial._checkpoint(state.connection, actual) and (
                    getattr(settings, "TALLY_FINANCIAL_REFERENCE_DIRECTORY", "")
                    or routine_financial.registered_key(state, owner, actual) == decision.details["verifier_public_key"]):
                window[routine_financial.LIVE] = True
    if request.data.get("synthetic_master") is True:
        from .master_sync import require_synthetic

        require_synthetic(state.connection, request.auth)
        row.scheduling["synthetic_master"] = True
    if request.data.get(accounting_incremental.ADMISSION) is True:
        accounting_incremental.require_synthetic(state.connection, request.auth)
        row.scheduling[accounting_incremental.ADMISSION] = True
    row.save(update_fields=["scheduling"])
    window["master_request"] = row.pk
    state.save(update_fields=["installations"])
    result = {"admitted": True}
    if actual:
        result["actual_master"] = master_sync.actual_scope(actual)
        if finance:
            result["actual_master"][routine_financial.SLOT] = {key: finance[key] for key in ("start", "batches", "voucher_types")}
        if window.get(routine_financial.LIVE):
            result["actual_master"][routine_financial.LIVE] = True
        if window.get(routine_financial.CONNECTED):
            result["actual_master"][routine_financial.CONNECTED] = True
        if window.get(routine_financial.INITIAL):
            result["actual_master"][routine_financial.INITIAL] = True
        if row.scheduling.get(PROFILE):
            runtime = actual["manual_customer_refresh"]
            result["actual_master"][PROFILE] = {key: runtime[key] for key in ("data_directory", "provider_version")}
    return result


def recover_master_capture(state, owner, request, *, accounting=False, actual=False):
    from . import accounting_incremental, routine_financial
    from .financial_capture import FINANCIAL
    from .master_sync import ADMISSION, MASTER, admission, require_profile
    from .services import fail_sync
    from .ledger_voucher_sync import finish_interrupted

    profile = accounting_incremental.ADMISSION if accounting else ADMISSION if actual else "synthetic_master"
    if accounting:
        accounting_incremental.require_synthetic(state.connection, request.auth)
    else:
        require_profile(state.connection, request.auth, profile)
    proof = completion(request.data.get("completion"))
    if not clean(proof):
        raise WorkBlocked("Recovery requires idle extraction and clear protected journals.")
    entry = state.installations[owner]
    window = entry.get("window")
    if not window:
        return {"recovered": False}
    row = TallySyncRequest.objects.select_for_update().filter(
        pk=window.get("master_request"), connection_id=state.connection_id, company_id=state.scope["brand"],
        workspace_revision=state.workspace_revision, scheduling__fleet_owner=owner,
        scheduling__fleet_window=window["id"], **{f"scheduling__{profile}": True},
    ).first()
    if not row or row.status not in {"CLAIMED", "FAILED", "COMPLETED"}:
        raise WorkBlocked("This window does not own a recoverable capture in this profile.")
    if row.sync_run_id:
        run = row.sync_run
        capture = run.snapshot.reconciliation
        matches = (accounting_incremental.WINDOW in capture.get(FINANCIAL, {}) if accounting
                   else MASTER in capture and admission(capture[MASTER]) == profile)
        if (run.agent_id != request.auth.pk or run.workspace_revision != state.workspace_revision
                or run.connection_id != state.connection_id or not matches):
            raise WorkBlocked("This window cannot recover another synchronization run.")
        if (row.status == "COMPLETED" or run.status == "COMPLETED") and not published_window(state, owner):
            raise WorkBlocked("The original publication has no matching terminal evidence.")
        if run.status == "RUNNING":
            fail_sync(run, ["Extraction interrupted before publication."], actor=request.auth)
    published = row.status == "COMPLETED"
    if not published and row.status == "CLAIMED":
        finish_request(row, "FAILED", failure="provider_unavailable")
    finish_interrupted(state, window)
    routine_financial.finish_interrupted(state, window)
    entry["last_window"] = {**entry.pop("window"), "completion": proof}
    state.save(update_fields=["installations"])
    audit(state, "FLEET_FINANCE_CAPTURE_RECOVERED" if accounting else "FLEET_MASTER_CAPTURE_RECOVERED",
          installation=owner, request=row.pk, window=window["id"],
          publication=row.sync_run_id if published else None)
    return {"recovered": True, "published": published}


def published_window(state, owner):
    window = state.installations[owner].get("window") or {}
    if not window.get("master_request"):
        return None
    return TallySyncRequest.objects.filter(pk=window["master_request"], company_id=state.scope["brand"],
        connection_id=state.connection_id, workspace_revision=state.workspace_revision, status="COMPLETED",
        sync_run__status="COMPLETED", sync_run__workspace_revision=state.workspace_revision,
        sync_run__company_id=state.scope["brand"], sync_run__connection_id=state.connection_id,
        scheduling__fleet_owner=owner, scheduling__fleet_window=window["id"]).first()


def clean(evidence):
    return evidence["provider_idle"] and evidence["ledger"] == "CLEAR" and evidence["invoice"] == "CLEAR"


def open_pause(state, actor, purpose):
    if purpose not in ("MAINTENANCE", "RETIREMENT", "CREDENTIAL_REPLACEMENT"):
        raise ValidationError("Choose an explicit supported pause purpose.")
    if state.pause:
        if state.pause["purpose"] != purpose:
            raise WorkBlocked("Another fleet pause is already active.")
        return status(state)
    # Unredeemed device codes have never issued an installation credential.
    expired_codes = [key for key, entry in state.installations.items()
                     if entry.get("device") and entry.get("invitation")]
    for key in expired_codes:
        del state.installations[key]
    census = sorted(state.installations)
    state.pause = {"id": str(uuid4()), "purpose": purpose, "actor": actor.pk, "census": census, "acks": {},
                   "started_at": timezone.now().isoformat()}
    state.save(update_fields=["pause", "installations"])
    audit(state, "FLEET_PAUSED", actor, pause=state.pause["id"], census=census, purpose=purpose,
          revoked_pairing_codes=expired_codes)
    return status(state)


def blockers(state, *, record_limit=None, records=None, historical=False):
    def reason(code, installation=None, record=None):
        return {"code": code, "installation": installation, "record": record}

    pause = state.pause
    results = []
    if not pause.get("census") or sorted(state.installations) != pause["census"]:
        results.append(reason("UNACCOUNTED_INSTALLATION"))
    if not current_credential(state, historical=historical):
        results.append(reason("INSTALLATION_CREDENTIAL_CHANGED"))
    for key in pause.get("census", []):
        entry = state.installations.get(key, {})
        if not entry.get("installation") or entry.get("revoked"):
            results.append(reason("UNACCOUNTED_INSTALLATION", key))
        if entry.get("window"):
            results.append(reason("PROVIDER_WINDOW_OPEN", key))
        ack = pause["acks"].get(key)
        if not ack:
            results.append(reason("INSTALLATION_ACK_MISSING", key))
        elif not clean(ack["completion"]):
            for kind in ("ledger", "invoice"):
                if ack["completion"][kind] != "CLEAR":
                    results.append(reason(ack["completion"][kind], key, kind))
            if not ack["completion"]["provider_idle"]:
                results.append(reason("PROVIDER_COMPLETION_UNCONFIRMED", key))
    filters = {"company_id": state.scope["brand"], "connection_id": state.connection_id}

    def bounded(query, kind):
        if records is not None:
            query = query.filter(pk__in=records.get(kind, ()))
        return query.order_by("pk")[:record_limit]

    for row in bounded(TallySyncRequest.objects.filter(**filters, status="CLAIMED"), "master_request"):
        code = ("LEGACY_MASTER_CLAIM" if not row.scheduling.get("fleet_owner")
                else "MASTER_EXPIRED_HELD" if not row.claim_expires_at or row.claim_expires_at <= timezone.now()
                else "MASTER_IN_FLIGHT")
        results.append(reason(code, row.scheduling.get("fleet_owner"), row.pk))
    for pk in bounded(TallySyncRun.objects.filter(**filters, status="RUNNING"), "sync_run").values_list("pk", flat=True):
        results.append(reason("STAGED_RUN_IN_FLIGHT", record=pk))
    for model, code, kind in ((TallyLedgerSyncJob, "LEDGER_OUTCOME_HELD", "ledger_job"),
                              (TallyInvoiceSyncJob, "INVOICE_OUTCOME_HELD", "invoice_job")):
        for pk in bounded(model.objects.filter(HOLD, **filters), kind).values_list("pk", flat=True):
            results.append(reason(code, record=pk))
    for pk in bounded(TallyInvoiceSyncJob.objects.filter(**filters, reconciliation_details__has_key="observation_window"),
                      "invoice_job").values_list("pk", flat=True):
        results.append(reason("OBSERVATION_REPORT_PENDING", record=pk))
    return results


def status(state, *, record_limit=None):
    pause = state.pause
    findings = blockers(state, record_limit=record_limit) if pause else []
    return {"scope": public_scope(state), "pause": pause.get("id"), "purpose": pause.get("purpose"),
            "state": "ACTIVE" if not pause else "DRAIN_BLOCKED" if findings else "DRAINED",
            "guidance": list(dict.fromkeys(GUIDANCE.get(row["code"], "Resolve the original held operation.")
                                            for row in findings)),
            "installations": [{"id": key, "enrolled": bool(entry.get("installation")),
                               "active_window": bool(entry.get("window")),
                               "acknowledgment": pause.get("acks", {}).get(key)}
                              for key, entry in sorted(state.installations.items())], "blockers": findings}


def verified_drain(state, expected_pause, *, historical=False):
    if (not state or not state.pause or state.pause["purpose"] not in ("RETIREMENT", "CREDENTIAL_REPLACEMENT")
            or state.pause["id"] != str(expected_pause) or blockers(state, historical=historical)):
        raise WorkBlocked("Positive drain of every installation and operation is required.")
    return canonical_digest({"scope": state.scope, "pause": state.pause,
        "windows": {key: entry.get("last_window") for key, entry in state.installations.items()}})


def approve_replacement(state, actor, pause):
    if state.pause.get("purpose") != "CREDENTIAL_REPLACEMENT":
        raise WorkBlocked("Credential replacement requires its own positively drained pause.")
    proof = verified_drain(state, pause)
    connector = TallyAgent.objects.select_for_update().get(pk=state.scope["registration"])
    secret = token_urlsafe(32)
    connector.set_registration_key(secret)
    connector.save(update_fields=["registration_key_hash"])
    audit(state, "FLEET_REPLACEMENT_ALLOWED", actor, pause=str(pause), proof=proof)
    return {"agent_identifier": str(connector.identifier), "registration_key": secret}


def check_replacement(state):
    if state.pause.get("purpose") != "CREDENTIAL_REPLACEMENT":
        raise WorkBlocked("Use a positively drained fleet credential replacement.")
    proof = verified_drain(state, state.pause["id"])
    issued = TallyManagementAudit.objects.filter(connection_id=state.connection_id, action="FLEET_REPLACEMENT_ALLOWED",
        details__pause=state.pause["id"], details__proof=proof,
        created_at__gte=timezone.now() - timedelta(minutes=5)).order_by("-pk").first()
    from .scheduling import active_request_administrator

    if not issued or not active_request_administrator(issued.actor_id, state.scope["brand"]):
        raise WorkBlocked("The exact drained fleet needs a current replacement authorization.")
    return issued


def complete_replacement(state, connector, authorization):
    audit(state, "FLEET_REPLACED", evidence=state.pause, replacement_authorization=authorization.pk,
          previous_credential=state.scope["credential"])
    state.scope = scope_for(state.connection, connector)
    state.installations = {}
    state.pause = {}
    state.save(update_fields=["scope", "installations", "pause"])


def recover_unstarted(state, actor, body):
    pause = state.pause
    request_id = body.get("request")
    if type(request_id) is not int or not 0 < request_id < 2**63:
        raise ValidationError("Choose the exact master request.")
    row = TallySyncRequest.objects.filter(pk=request_id, company_id=state.scope["brand"],
        connection_id=state.connection_id, workspace_revision=state.workspace_revision).first()
    owner = row.scheduling.get("fleet_owner") if row else None
    ack = pause.get("acks", {}).get(owner)
    if (not pause or not row or row.status != "CLAIMED" or row.sync_run_id
            or not row.claim_expires_at or row.claim_expires_at > timezone.now()
            or not owner or not ack or not clean(ack["completion"])
            or row.scheduling.get("provider_started") or not current_credential(state)
            or state.installations.get(owner, {}).get("window")):
        raise WorkBlocked("Only the original, positively idle installation's unstarted master request is recoverable.")
    scope = {"pause": pause["id"], "request": row.pk, "actor": actor.pk, "owner": owner,
             "scope": state.scope, "ack": ack}
    authorization = body.get("authorization")
    if authorization is None:
        return {"authorization": signing.dumps(scope, salt=SALT)}
    try:
        signed = signing.loads(authorization, salt=SALT, max_age=timedelta(minutes=5))
    except (signing.BadSignature, TypeError) as exc:
        raise PermissionDenied("The recovery authorization is invalid or expired.") from exc
    if signed != scope:
        raise PermissionDenied("The original held work or recovery evidence changed.")
    finish_request(row, "FAILED", failure="fleet_unstarted_recovered")
    audit(state, "FLEET_RECOVERED", actor, pause=pause["id"], request=row.pk, installation=owner)
    return status(state)
