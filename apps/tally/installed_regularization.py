"""Read-only follow-up on invoices already verified as Optional in installed Tally."""

from datetime import timedelta
from json import dumps

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.sync.events import record_change
from . import fleet
from .connection_lifecycle import guid, master_record_id
from .invoice_rehearsal import (
    _check_claim, _locked_job, _observation_voucher, _original_observer, approved_accounting,
)
from .master_sync import require_actual
from .models import TallyInvoiceSyncAction, TallyInvoiceSyncJob
from .scheduling import WorkBlocked, active_provider_work, claimed_work
from .services import canonical_hash, installed_optional_runtime

SLOT = "optional_regularization"
CLAIM = "claim_optional_regularization"
REPORT = "report_optional_regularization"
ACTIONS = {CLAIM, REPORT}
OPERATION = "OBSERVE_INSTALLED_OPTIONAL"
VERIFIED = "INSTALLED_REGULAR_VERIFIED"


def due_jobs(state, owner, runtime):
    connection = state.connection
    return TallyInvoiceSyncJob.objects.filter(
        company_id=connection.company_id, connection=connection, workspace_revision=state.workspace_revision,
        invoice__dataset_id=connection.dataset_id, request_source="MANUAL", job_type="TEST_IMPORT",
        sync_intent="OPTIONAL", reconciliation_only=False, status="OPTIONAL_PENDING", voucher_state="OPTIONAL_PENDING",
        verified_at__isnull=False, updated_at__lte=timezone.now() - timedelta(minutes=1),
        reconciliation_details__verified=True, reconciliation_details__creation_receipt__isnull=False,
        reconciliation_details__installed_transport__installation=owner,
        reconciliation_details__installed_transport__data_directory=runtime["data_directory"],
        reconciliation_details__installed_transport__provider_version=runtime["provider_version"],
    ).order_by("updated_at", "pk")


def _original(job, current, installation, runtime, snapshot):
    from .dispatch_readiness import customer_association_ready

    voucher, claim = _observation_voucher(job, require_receipt=True, installed=True)
    _original_observer(job, current, claim, guid(installation))
    original = job.reconciliation_details["installed_transport"]
    _check_claim(job, current, claim, original)
    ledger = job.ledger
    company_guid = snapshot["tally_company_guid"]
    if (any(original.get(key) != runtime[key] for key in ("installation", "data_directory", "provider_version"))
            or not voucher.external_id.startswith(f"{company_guid}-")
            or voucher.is_optional is not True or voucher.is_cancelled
            or not ledger or ledger.customer_id != job.customer_id or job.customer.tally_ledger_id != ledger.pk
            or not customer_association_ready(job.customer, job.connection)
            or master_record_id(ledger.external_id, company_guid)
            != master_record_id(snapshot["approval_facts"]["ledger_guid"], company_guid)):
        raise ValidationError("The original voucher and customer ledger association must still match.")
    return voucher, claim


def connector_action(state, owner, request):
    connection = state.connection
    approved = require_actual(connection, request.auth)
    runtime = installed_optional_runtime(connection)
    if not runtime or runtime["installation"] != owner:
        raise PermissionDenied("The enrolled provider is required for invoice observation.")
    action = request.data["action"]
    fleet.require_window(state, owner, request, admitted=action == REPORT)
    entry = state.installations[owner]
    window = entry["window"]
    if action == CLAIM:
        if (window.keys() - {"id", "opened_at"}
                or any(item.get("window") for key, item in state.installations.items() if key != owner)
                or claimed_work(connection) or active_provider_work(connection)):
            raise WorkBlocked("Invoice observation requires an idle provider.")
        job_id = due_jobs(state, owner, runtime).values_list("pk", flat=True).first()
        if job_id is None:
            return {"claim": None}
        with _locked_job(request.auth, job_id, installed=True, observing_installed=True) as (
            job, _, current, _, snapshot, payload,
        ):
            voucher, original = _original(job, current, entry["installation"], runtime, snapshot)
            scope = {**original, "operation": OPERATION, "provider_window": window["id"]}
            window[SLOT] = {"job": job_id, "expires_at": (timezone.now() + timedelta(minutes=5)).isoformat()}
            state.save(update_fields=["installations"])
            return {"claim": {"scope": scope, "approved_payload": dumps(payload, sort_keys=True, separators=(",", ":"), default=str)},
                    "voucher_guid": voucher.external_id, "master_id": job.reconciliation_details["master_id"],
                    "endpoint": approved["endpoint"], **{key: runtime[key] for key in ("data_directory", "provider_version")}}
    admitted = window.get(SLOT)
    if not admitted or request.data.get("job") != admitted["job"]:
        raise PermissionDenied("The original read-only provider window is required.")
    evidence = request.data.get("readback")
    digest = canonical_hash(evidence)
    if "result" in admitted:
        if digest != admitted["digest"]:
            raise ValidationError("A different result was already reported for this observation.")
        return {"status": admitted["result"]}
    if timezone.now() >= parse_datetime(admitted["expires_at"]):
        raise WorkBlocked("The invoice observation window expired.")
    with _locked_job(request.auth, admitted["job"], installed=True, observing_installed=True) as (
        job, _, current, _, snapshot, _,
    ):
        voucher, _ = _original(job, current, entry["installation"], runtime, snapshot)
        if job.status != "OPTIONAL_PENDING" or job.voucher_state != "OPTIONAL_PENDING":
            raise ValidationError("The invoice no longer awaits regularization.")
        status = "PENDING"
        if evidence is not None:
            _record_regular(job, voucher, snapshot, evidence)
            status = "REGULAR_VERIFIED"
        else:
            job.save(update_fields=["updated_at"])
    admitted.update(result=status, digest=digest)
    state.save(update_fields=["installations"])
    return {"status": status}


def _record_regular(job, voucher, snapshot, evidence):
    number = evidence.get("voucher_number") if isinstance(evidence, dict) else None
    if (not isinstance(number, str) or len(number) > 100 or evidence.get("optional") is not False
            or type(evidence.get("master_id")) is not int or evidence["master_id"] != job.reconciliation_details["master_id"]
            or evidence.get("company_guid") != snapshot["tally_company_guid"]
            or evidence.get("voucher_guid") != voucher.external_id
            or canonical_hash(evidence.get("accounting")) != canonical_hash(approved_accounting(snapshot))):
        raise ValidationError("The Regular voucher must match the original identity and approved postings.")
    now = timezone.now()
    voucher.is_optional, voucher.voucher_number, voucher.last_seen_at = False, number, now
    voucher.save(update_fields=["is_optional", "voucher_number", "last_seen_at", "updated_at"])
    job.status, job.voucher_state, job.reconciliation_status = "SYNCED", "REGULAR_VERIFIED", "VERIFIED"
    job.tally_voucher_number = number
    job.reconciliation_details["last_observation"] = {
        "outcome": "REGULAR_VERIFIED", "observed_at": now.isoformat(), "observed_optional": False,
        "observed_number": number, "number_verified": bool(number), "fields": [], "review_required": False,
    }
    job.save(update_fields=["status", "voucher_state", "reconciliation_status", "tally_voucher_number",
                            "reconciliation_details", "updated_at"])
    TallyInvoiceSyncAction.objects.create(job=job, company_id=job.company_id, connection_id=job.connection_id,
        action=VERIFIED, previous_status="OPTIONAL_PENDING", new_status=job.status,
        details={"voucher_id": voucher.pk, "readback": evidence, "readback_sha256": canonical_hash(evidence)})
    record_change(job.company_id, "financial", 0, "invalidated", dataset_id=job.invoice.dataset_id)
