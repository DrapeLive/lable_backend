"""Isolated Optional Sales execution and observation."""

from collections import Counter
from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
import json
import os
from pathlib import Path
from re import fullmatch
from tempfile import gettempdir
from uuid import uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection as db, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_datetime
from rest_framework.exceptions import ValidationError

from apps.business.datasets import commercial_operation
from apps.notification.utils import notify_user_safely
from apps.orders.models import DispatchInvoiceAudit
from apps.sync.events import record_change
from .company_observations import credential_fingerprint
from .connection_lifecycle import guid, master_record_id, normalized_guid
from .models import TallyAgent, TallyInvoiceSyncAction, TallyInvoiceSyncJob, TallyVoucher
from .operating_scope import operational_connections
from .services import _bill_wise_correction, _current_dispatch_approval, _optional_invoice_policy, canonical_hash, installed_optional_job

OBSERVE_OPTIONAL = "OBSERVE_OPTIONAL_SALES"
RECOVER_OPTIONAL = "RECOVER_OPTIONAL_SALES"
RECOVERY_WINDOW = "INVOICE_RECOVERY_WINDOW"


def _require_disposable_database(*, financial=False):
    directory = os.environ.get("STOCKFLOW_PHASE3D_ISOLATED_DIRECTORY")
    if not directory or db.vendor != "postgresql" or not getattr(settings, "TALLY_SYNTHETIC_LIFECYCLE_ENABLED", False):
        raise ValidationError("The rehearsal requires an explicitly isolated disposable database.")
    expected = Path(directory).resolve()
    with db.cursor() as cursor:
        cursor.execute("SELECT current_database(), host(inet_server_addr()), current_setting('data_directory')")
        name, address, actual = cursor.fetchone()
    prefixes = ("test_stockflow_phase3d_9a_", "test_stockflow_phase3d_9b_")
    if not financial:
        prefixes += ("test_stockflow_phase3d_7b_", "test_stockflow_phase3d_7c_", "test_stockflow_phase3d_8a_",
                     "test_stockflow_phase3d_8b_", "test_stockflow_phase3d_8c_")
    if (not name.startswith(prefixes) or address != "127.0.0.1"
        or Path(actual).resolve() != expected or expected.parent.parent != Path(gettempdir()).resolve()
        or not expected.parent.name.startswith("stockflow-phase3d-")):
        raise ValidationError("The rehearsal database identity does not match.")


@contextmanager
def _locked_job(connector, job_id, *, installed=False, observing_installed=False):
    if not installed:
        _require_disposable_database()
    if not isinstance(connector, TallyAgent) or not connector.token_hash:
        raise ValidationError("A registered connector is required.")
    with commercial_operation(connector.company.pk) as context:
        current = TallyAgent.objects.select_for_update().filter(
            pk=connector.pk, connection_id=connector.connection_id, token_hash=connector.token_hash,
            identifier=connector.identifier, is_active=True, revoked_at__isnull=True,
            is_preparation_only=False, registered_at__isnull=False,
        ).first()
        technical = operational_connections(context.brand_id, context=context).select_for_update(of=("self",)).filter(
            pk=connector.connection_id,
        ).first()
        if current is None or technical is None or context.legacy or not context.managed or context.mode != "TALLY":
            raise ValidationError("A current registered Tally workspace is required.")
        job = TallyInvoiceSyncJob.objects.select_for_update(of=("self", "invoice")).select_related(
            "invoice",
        ).filter(
            pk=job_id, invoice__isnull=False, invoice__dataset_id=context.dataset_id,
            company_id=context.brand_id, connection=technical, workspace_revision=context.provenance,
            sync_intent="OPTIONAL", job_type="TEST_IMPORT", reconciliation_only=False,
        ).first()
        if job is None:
            raise ValidationError("The Optional Sales job is outside the current workspace.")
        if installed:
            from .master_sync import require_actual

            require_actual(technical, current)
            if not observing_installed and (not installed_optional_job(job, technical)
                    or job.request_source != "MANUAL" and not job.invoice_snapshot.get("operation_profile")):
                raise ValidationError("The isolated approval does not authorize this invoice.")
        from .services import dispatch_invoice_job_key, reviewed_optional_job, unsent_live_retry_parent

        replacement = installed and reviewed_optional_job(job)
        retry_of = unsent_live_retry_parent(job) if installed else None
        snapshot = job.invoice_snapshot if replacement else job.invoice.approved_tally_snapshot
        digest = snapshot.get("approval_sha256")
        payload = {key: value for key, value in snapshot.items() if key != "approval_sha256"}
        expected = {
            "company_id": context.brand_id, "dataset_id": context.dataset_id, "connection_id": technical.pk,
            "workspace": context.event_scope, "workspace_revision": context.provenance,
            "invoice_id": job.invoice_id, "dispatch_order_id": job.order_id, "ledger_id": job.ledger_id,
            "customer_id": job.customer_id, "tally_company_guid": str(technical.dataset_observed_guid),
            "operation": "OPTIONAL_SALES", "sync_intent": "OPTIONAL",
        }
        if (job.invoice.review_status != "APPROVED" or job.invoice.dispatch_order_id != job.order_id
            or job.invoice.customer_id != job.customer_id or job.invoice_number != snapshot.get("invoice_number")
            or job.idempotency_key != dispatch_invoice_job_key(job.invoice_id, digest, replacement=replacement, retry_of=retry_of)
            or canonical_hash(snapshot) != canonical_hash(job.invoice_snapshot)
            or not digest or digest != canonical_hash(payload)
            or any(snapshot.get(key) != value for key, value in expected.items())
            or not DispatchInvoiceAudit.objects.filter(
                invoice=job.invoice, action="INVOICE_APPROVED",
                details__approval_sha256=job.invoice.approved_tally_snapshot.get("approval_sha256"),
            ).exists()):
            raise ValidationError("The job does not match an immutable Optional Sales approval.")
        yield job, technical, current, context, snapshot, payload


def _check_current_readiness(job, technical, context, snapshot):
    from .services import uses_reviewed_bill_reference

    if _optional_invoice_policy(technical, invoice=job.invoice) is None:
        raise ValidationError("The controlled Optional Sales policy is unavailable.")
    readiness = _current_dispatch_approval(job.invoice, technical, context, review_bill_wise=uses_reviewed_bill_reference(job))
    if readiness["approval_facts"] != snapshot["approval_facts"]:
        raise ValidationError("The approved accounting evidence changed.")
    _check_other_attempts(job)
    if TallyVoucher.objects.filter(company_id=job.company_id, connection__dataset_id=context.dataset_id,
                                  reference_number=snapshot["external_reference"]).exists():
        raise ValidationError("An existing voucher candidate requires review.")


def _check_other_attempts(job):
    from .services import SUPERSEDED_BEFORE_SEND

    if TallyInvoiceSyncJob.objects.filter(
        Q(invoice_id=job.invoice_id) | Q(invoice__isnull=True, order_id=job.order_id),
    ).exclude(pk=job.pk).exclude(SUPERSEDED_BEFORE_SEND, invoice_id=job.invoice_id,
                                company_id=job.company_id, connection_id=job.connection_id,
                                workspace_revision=job.workspace_revision).exists():
        raise ValidationError("An earlier invoice outcome requires review.")


def claim_optional_invoice(*, job_id, connector, installation_id, installed=None):
    from .fleet import prevent_new

    installation = guid(installation_id)
    if installation is None:
        raise ValidationError("A stable installation identity is required.")
    with _locked_job(connector, job_id, installed=installed is not None) as (job, technical, current, context, snapshot, payload):
        prevent_new(technical)
        if installed and job.status == "CLAIMED":
            # Recheck moves the original claim to PROCESSING before any XML import is possible.
            original = job.reconciliation_details.get("synthetic_claim")
            _check_claim(job, current, original, installed)
            _require_lease(job)
            if original["installation_id"] != str(installation):
                raise ValidationError("Only the original installation can resume this claim.")
            _check_current_readiness(job, technical, context, snapshot)
            return {"scope": original, "approved_payload": json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)}
        initial_status = "QUEUED" if installed and job.test_import_confirmed_at else "VALIDATION_ONLY"
        if (job.status != initial_status or job.attempt_count or job.claimed_by or job.verified_at
            or job.tally_voucher_identifier or job.reconciliation_details):
            raise ValidationError("Only the first untouched held intent may be rehearsed.")
        _check_current_readiness(job, technical, context, snapshot)
        now = timezone.now()
        job.status, job.attempt_count = "CLAIMED", 1
        job.claimed_by = str(current.identifier)
        job.last_attempt_at, job.claim_expires_at = now, now + timedelta(minutes=15)
        scope = {
            "job_id": job.pk, "invoice_id": job.invoice_id, "shipment_id": job.order_id,
            "brand_id": context.brand_id, "dataset_id": context.dataset_id, "connection_id": technical.pk,
            "workspace_revision": context.provenance, "workspace": f"{context.brand_id}:{context.event_scope}",
            "connector_id": str(current.identifier), "installation_id": str(installation),
            "company_guid": str(technical.dataset_observed_guid), "approval_sha256": snapshot["approval_sha256"],
            "claim_attempt": job.attempt_count, "claim_expires_at": job.claim_expires_at.isoformat(),
            "operation": "OPTIONAL_SALES",
        }
        if installed:
            scope["provider_window"] = installed["window"]
        job.reconciliation_details = {"synthetic_claim": scope, "credential_fingerprint": credential_fingerprint(current)}
        if installed:
            job.reconciliation_details["installed_transport"] = installed
        job.save(update_fields=["status", "attempt_count", "claimed_by", "last_attempt_at", "claim_expires_at",
                                "reconciliation_details", "updated_at"])
        return {"scope": scope, "approved_payload": json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)}


def _check_claim(job, current, scope, installed=None):
    stored_scope = job.reconciliation_details.get("synthetic_claim")
    if (not stored_scope or canonical_hash(scope) != canonical_hash(stored_scope)
        or job.reconciliation_details.get("credential_fingerprint") != credential_fingerprint(current)
        or job.reconciliation_details.get("installed_transport") != installed
        or job.claimed_by != str(current.identifier) or job.attempt_count != 1):
        raise ValidationError("The report does not match the original rehearsal claim.")


def _require_lease(job):
    if not job.claim_expires_at or job.claim_expires_at <= timezone.now():
        raise ValidationError("The rehearsal lease expired. Preserve the original attempt for review.")


def recheck_optional_invoice(*, job_id, connector, scope, installed=None):
    from .fleet import prevent_new

    with _locked_job(connector, job_id, installed=installed is not None) as (job, technical, current, context, snapshot, _):
        prevent_new(technical)
        _check_claim(job, current, scope, installed)
        _require_lease(job)
        if job.status != "CLAIMED":
            raise ValidationError("A possible send has already been authorized for this attempt.")
        _check_current_readiness(job, technical, context, snapshot)
        job.status = "PROCESSING"
        job.save(update_fields=["status", "updated_at"])


def approved_accounting(snapshot):
    config = snapshot["accounting_config"]
    return {
        "reference": snapshot["external_reference"], "invoice_date": snapshot["invoice_date"],
        "voucher_type": config["voucher_type"], "ledger_name": snapshot["ledger_name"],
        **({"voucher_class": config["voucher_class"]} if config.get("voucher_class") else {}),
        "ledger_guid": snapshot["approval_facts"]["ledger_guid"],
        "representation": snapshot["invoice_representation"], "sales_ledger": config["sales_ledger"],
        "subtotal": snapshot["subtotal"], "tax": snapshot["tax"], "discount": snapshot["discount"],
        "total": snapshot["total"],
        "lines": [{key: line.get(key) for key in (
            "verified_tally_stock_identity", "tally_stock_item_name", "quantity_pieces", "rate",
            "amount", "hsn", "unit", "gst_rate", "sales_ledger",
        )} for line in snapshot["grouped_lines"]],
        "tax_allocations": [{key: tax[key] for key in ("ledger", "rate", "amount")}
                            for tax in snapshot["tax_allocations"]],
    }


def observation_accounting(snapshot):
    accounting = approved_accounting(snapshot)
    facts = snapshot["approval_facts"]
    party = next(row for row in facts["ledgers"] if row["id"] == facts["ledger_id"])
    return {**accounting, "lines": accounting["lines"] if accounting["representation"] == "INVENTORY" else [],
            "party_classification": {**facts["tax_and_party"], "group_guid": str(guid(party["group_guid"])),
                                     "group_path": party["group_path"]},
            "voucher_type_guid": str(guid(facts["voucher"]["guid"])),
            "rounding": "0.00"}


def _installed_readback_origin(job, current, installed, snapshot):
    representation = (snapshot.get("invoice_representation"), snapshot.get("invoice_tax_mode"))
    gst_profile = snapshot.get("installed_gst_item_invoice") or {}
    if (representation != ("ACCOUNTING", "NO_GST_TEST") and
            (representation != ("INVENTORY", "NORMAL_GST") or gst_profile.get("recurring_opt_in") is not True)):
        raise ValidationError("Receipt recovery requires a verified installed Optional invoice profile.")
    original = job.reconciliation_details.get("installed_transport")
    if not isinstance(original, dict) or any(original.get(key) != installed[key] for key in (
        "installation", "data_directory", "provider_version",
    )):
        raise ValidationError("The original enrolled provider is required for readback.")
    scope = job.reconciliation_details.get("synthetic_claim")
    _check_claim(job, current, scope, original)
    return scope, original


def _held_installed_invoice(job):
    return (job.status == "NEEDS_REVIEW" and job.error_code == "OUTCOME_UNKNOWN"
            and bool(job.reconciliation_details.get("report_sha256")) and not job.verified_at)


def claim_installed_optional_readback(*, job_id, connector, installed):
    with _locked_job(connector, job_id, installed=True) as (job, _, current, _, snapshot, payload):
        scope, _ = _installed_readback_origin(job, current, installed, snapshot)
        if job.status == "OPTIONAL_PENDING" and job.reconciliation_details.get("held_report_sha256"):
            return {"scope": scope, "receipt": job.reconciliation_details["creation_receipt"],
                    "readback": job.reconciliation_details["creation_readback"]}
        if not _held_installed_invoice(job):
            raise ValidationError("Only an original held invoice can be checked by this operation.")
        return {"scope": scope, "approved_payload": json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)}


def report_optional_invoice(*, job_id, connector, report, installed=None, recovering=False):
    with _locked_job(connector, job_id, installed=installed is not None) as (job, technical, current, context, snapshot, _):
        if recovering:
            if not installed or report.get("status") != "OPTIONAL_PENDING":
                raise ValidationError("Recovery only accepts positively verified original vouchers.")
            _, installed = _installed_readback_origin(job, current, installed, snapshot)
        _check_claim(job, current, report.get("scope"), installed)
        digest = canonical_hash(report)
        if job.reconciliation_details.get("report_sha256") == digest:
            return job
        previous = job.status
        if recovering and not _held_installed_invoice(job):
            raise ValidationError("Only an original held invoice can receive a recovered readback.")
        if not recovering and (not installed or report.get("status") != "NEEDS_REVIEW"):
            _require_lease(job)
        if not recovering and previous not in {"CLAIMED", "PROCESSING"}:
            raise ValidationError("The original attempt already has a different result.")
        details = {**job.reconciliation_details, "report_sha256": digest}
        if "company_unavailable" in report and (not installed or recovering or previous != "CLAIMED"
                or set(report) != {"scope", "status", "company_unavailable"}
                or report["status"] != "NEEDS_REVIEW" or report["company_unavailable"] is not True):
            raise ValidationError("Company unavailability can only be reported before the original installed send.")
        if "party_bill_wise" in report:
            from .master_sync import active_actual_baseline

            proof = report["party_bill_wise"]
            profile = snapshot.get("installed_gst_item_invoice") or {}
            if (not installed or recovering or previous != "CLAIMED" or set(report) != {"scope", "status", "party_bill_wise"}
                    or report["status"] != "NEEDS_REVIEW" or not isinstance(proof, dict)
                    or set(proof) != {"party_identity", "bill_wise", "source_epoch", "provider_sha256"}
                    or proof["source_epoch"] != active_actual_baseline().get("epoch")
                    or _bill_wise_correction(snapshot, {**profile, "bill_wise": True, "party_bill_wise_proof": proof}) is None):
                raise ValidationError("The bill reference observation must match a verified party and an unsent installed invoice.")
            details["party_bill_wise"] = proof
        if report.get("status") == "NEEDS_REVIEW" and report.get("receipt") is None and report.get("readback") is None:
            job.status = "NEEDS_REVIEW"
            job.error_code = "OUTCOME_UNKNOWN" if previous == "PROCESSING" else "REHEARSAL_STOPPED"
            job.error_message = (
                "Open only the original Tally company, then review this unsent invoice before retrying."
                if report.get("company_unavailable") else
                "The connector stopped before sending. Verify the invoice setup and customer ledger before retrying."
                if installed and previous == "CLAIMED" else
                "Open the original Tally company and use Verify existing invoice in the Windows connector."
                if installed else "Rehearsal stopped. Preserve the attempt for review."
            )
        elif report.get("status") == "OPTIONAL_PENDING" and (previous == "PROCESSING" or recovering):
            receipt, readback = report.get("receipt"), report.get("readback")
            if not isinstance(receipt, dict) or not isinstance(readback, dict):
                raise ValidationError("A correlated receipt and voucher readback are required.")
            impact = report.get("impact_sha256")
            if installed and snapshot.get("operation_profile"):
                if not isinstance(impact, str) or not fullmatch(r"[a-f0-9]{64}", impact):
                    raise ValidationError("Verified before-and-after stock and posting ledger evidence is required.")
            if "impact_sha256" in report:
                if impact is not None and (not isinstance(impact, str) or not fullmatch(r"[a-f0-9]{64}", impact)):
                    raise ValidationError("The stock and posting ledger evidence digest is invalid.")
                details["impact_sha256"] = impact
            if "provider_on_account_amount" in readback:
                allocation = readback["provider_on_account_amount"]
                if (not installed or not impact or snapshot.get("bill_allocation_policy") != "TALLY"
                        or snapshot.get("bill_wise") is not True or snapshot.get("bill_allocations") != []
                        or not isinstance(allocation, str) or allocation != format(-Decimal(snapshot["total"]), ".2f")):
                    raise ValidationError("The provider On Account observation must match the original bill-wise Optional invoice.")
            raw_identity = readback.get("voucher_guid")
            voucher_guid = master_record_id(raw_identity, technical.dataset_observed_guid) if installed else guid(raw_identity)
            master = receipt.get("master_id")
            number = readback.get("voucher_number")
            if (type(master) is not int or master < 1 or type(readback.get("master_id")) is not int
                or readback["master_id"] != master or not voucher_guid or not isinstance(number, str)
                or len(number) > 100 or receipt.get("company_guid") != snapshot["tally_company_guid"]
                or readback.get("company_guid") != snapshot["tally_company_guid"] or readback.get("optional") is not True
                or (installed and not str(voucher_guid).startswith(f"{technical.dataset_observed_guid}-"))
                or any(type(receipt.get(key)) is not int or receipt[key] != expected for key, expected in {
                    "created": 1, "altered": 0, "deleted": 0, "exceptions": 0, "errors": 0,
                }.items())
                or canonical_hash(readback.get("accounting")) != canonical_hash(approved_accounting(snapshot))):
                raise ValidationError("Voucher readback does not match the single acknowledged Optional CREATE.")
            # The original attempt has sent. Expired send evidence cannot invalidate its exact readback.
            _check_other_attempts(job)
            normalized_identity = str(voucher_guid).replace("-", "")
            exists = TallyVoucher.objects.filter(company_id=job.company_id, connection__dataset_id=context.dataset_id).alias(
                identity=normalized_guid("external_id"),
            ).filter(Q(identity=normalized_identity) | Q(reference_number=snapshot["external_reference"])).exists()
            if exists or TallyInvoiceSyncJob.objects.filter(
                company_id=job.company_id, connection__dataset_id=context.dataset_id,
            ).exclude(pk=job.pk).alias(
                identity=normalized_guid("tally_voucher_identifier"),
            ).filter(Q(identity=normalized_identity) | Q(reconciliation_details__master_id=master)).exists():
                raise ValidationError("This voucher identity already belongs to another accounting outcome.")
            voucher = TallyVoucher.objects.create(
                company_id=job.company_id, connection=technical, external_id=str(voucher_guid), voucher_number=number,
                voucher_date=parse_date(snapshot["invoice_date"]), voucher_type=snapshot["accounting_config"]["voucher_type"],
                party_ledger_name=snapshot["ledger_name"], reference_number=snapshot["external_reference"], is_optional=True,
                source_transport="XML" if installed else "SYNTHETIC",
            )
            job.status = job.voucher_state = "OPTIONAL_PENDING"
            job.reconciliation_status = "OPTIONAL_PENDING"
            job.tally_voucher_identifier, job.tally_voucher_number = str(voucher_guid), number
            job.tally_voucher_date, job.verified_at = voucher.voucher_date, timezone.now()
            if recovering:
                details["held_report_sha256"] = job.reconciliation_details["report_sha256"]
                job.error_code = job.error_message = ""
            details.update(voucher_id=voucher.pk, master_id=master, verified=True,
                           creation_receipt=receipt, creation_readback=readback)
        else:
            raise ValidationError("The rehearsal can record review or verified Optional readback only.")
        job.claim_expires_at = None
        job.reconciliation_details = details
        job.save(update_fields=["status", "voucher_state", "reconciliation_status", "tally_voucher_identifier",
                                "tally_voucher_number", "tally_voucher_date", "verified_at", "error_code",
                                "error_message", "claim_expires_at", "reconciliation_details", "updated_at"])
        TallyInvoiceSyncAction.objects.create(
            job=job, company_id=job.company_id, connection=technical,
            action=("OPTIONAL_READBACK" if job.verified_at else "INVOICE_REVIEW") if installed else (
                "SYNTHETIC_OPTIONAL_READBACK" if job.verified_at else "SYNTHETIC_INVOICE_REVIEW"),
            previous_status=previous, new_status=job.status, details={"report_sha256": digest},
        )
        if installed and job.status == "OPTIONAL_PENDING":
            record_change(job.company_id, "financial", 0, "invalidated", dataset_id=job.invoice.dataset_id)
        return job


def _observation_voucher(job, *, require_receipt=False, installed=False):
    details = job.reconciliation_details
    claim = details.get("synthetic_claim") or {}
    identity = (master_record_id(job.tally_voucher_identifier, claim.get("company_guid"))
                if installed else guid(job.tally_voucher_identifier))
    readback_action = "OPTIONAL_READBACK" if installed else "SYNTHETIC_OPTIONAL_READBACK"
    if (not job.verified_at or not details.get("verified") or identity is None
        or not details.get("report_sha256") or type(details.get("master_id")) is not int
        or details["master_id"] < 1 or not guid(claim.get("installation_id"))
        or claim.get("claim_attempt") != 1 or job.attempt_count != 1 or job.claimed_by != claim.get("connector_id")
        or not job.actions.filter(action=readback_action, company_id=job.company_id, connection_id=job.connection_id,
                                  details__report_sha256=details["report_sha256"]).exists()):
        raise ValidationError("The original verified Optional association is required. Preserve any unknown outcome.")
    _verify_creation_receipt(job, claim, required=require_receipt)
    voucher = TallyVoucher.objects.select_for_update().filter(
        pk=details.get("voucher_id"), company_id=job.company_id, connection_id=job.connection_id,
        external_id=str(identity), source_transport="XML" if installed else "SYNTHETIC",
    ).first()
    if voucher is None:
        raise ValidationError("The original verified voucher projection is unavailable.")
    return voucher, claim


def _verify_creation_receipt(job, claim, *, required=False):
    details = job.reconciliation_details
    if required and not isinstance(details.get("creation_receipt"), dict):
        raise ValidationError("Read-only recovery requires the original positively correlated receipt.")
    if "creation_receipt" not in details:
        return
    report = {
        "scope": claim, "status": "OPTIONAL_PENDING", "receipt": details["creation_receipt"],
        "readback": details.get("creation_readback"),
    }
    if "impact_sha256" in details:
        report["impact_sha256"] = details["impact_sha256"]
    if canonical_hash(report) == details.get("report_sha256"):
        return
    # Earlier connectors sent an explicit null that the backend did not retain.
    if "impact_sha256" not in details and canonical_hash({**report, "impact_sha256": None}) == details.get("report_sha256"):
        return
    raise ValidationError("The original verified receipt and readback changed.")


def _original_observer(job, current, claim, installation):
    if (not installation or installation != guid(claim.get("installation_id"))
        or claim.get("connector_id") != str(current.identifier)
        or job.reconciliation_details.get("credential_fingerprint") != credential_fingerprint(current)):
        raise ValidationError("The original registered installation is required for this observation.")


def issue_optional_observation(*, job_id, connector, installation_id):
    """Issue one non-overlapping capture window on the original verified association."""
    from .fleet import prevent_new

    with _locked_job(connector, job_id) as (job, technical, current, _, _, payload):
        prevent_new(technical)
        voucher, claim = _observation_voucher(job)
        _original_observer(job, current, claim, guid(installation_id))
        return _issue_observation_window(job, voucher, payload, {**claim, "operation": OBSERVE_OPTIONAL})


def _issue_observation_window(job, voucher, payload, scope, *, expiry=None):
    details = job.reconciliation_details
    now = timezone.now()
    previous = details.get("observation_window")
    if previous and now < parse_datetime(previous["expires_at"]):
        raise ValidationError("A read-only observation is already in progress.")
    expires = now + timedelta(minutes=5)
    finding_id = None
    if job.status == "NEEDS_REVIEW":
        from .invoice_reconciliation import _finding

        finding = _finding(job)
        if finding and details.get("review_observation"):
            finding_id = finding[0]["finding_audit_id"]
    scope = {**scope, "observation_id": str(uuid4()), "voucher_guid": voucher.external_id,
             "master_id": details["master_id"], "finding_audit_id": finding_id,
             "issued_at": now.isoformat(), "expires_at": min(expires, expiry or expires).isoformat()}
    details["observation_window"] = scope
    job.save(update_fields=["reconciliation_details", "updated_at"])
    return {"scope": scope, "approved_payload": json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)}


def _recovery_identity(job, current, voucher, installation):
    return {"job_id": job.pk, "invoice_id": job.invoice_id, "shipment_id": job.order_id,
            "dataset_id": job.invoice.dataset_id, "workspace_revision": job.workspace_revision,
            "connection_id": job.connection_id, "company_guid": str(current.connection.dataset_observed_guid),
            "connector_id": str(current.identifier), "installation_id": str(installation),
            "credential_sha256": credential_fingerprint(current), "voucher_guid": voucher.external_id,
            "master_id": job.reconciliation_details["master_id"], "approval_sha256": job.invoice_snapshot["approval_sha256"],
            "original_report_sha256": job.reconciliation_details["report_sha256"],
            "original_claim_sha256": canonical_hash(job.reconciliation_details["synthetic_claim"])}


def authorize_invoice_recovery(*, job_id, actor_id, connector, installation_id, challenge_id):
    """The existing isolated lifecycle authority attests the current installation and company."""
    from .company_lifecycle import _current_proof, _grant, _locked_admin

    with _locked_job(connector, job_id) as (job, technical, current, context, _, _):
        brand, actor = _locked_admin(job.company_id, actor_id)
        voucher, _ = _observation_voucher(job, require_receipt=True)
        installation = guid(installation_id)
        if not installation:
            raise ValidationError("A current protected installation identity is required.")
        _current_proof(brand, challenge_id, technical, current, context.provenance)
        return _grant(RECOVER_OPTIONAL, brand, actor, challenge_id=str(challenge_id),
                      **_recovery_identity(job, current, voucher, installation))


def issue_recovery_observation(*, job_id, actor_id, connector, installation_id, authorization):
    from .company_lifecycle import LIFETIME, _current_proof, _open_grant
    from .fleet import prevent_new

    with _locked_job(connector, job_id) as (job, technical, current, context, _, payload):
        prevent_new(technical)
        grant, brand, actor = _open_grant(authorization, actor_id, RECOVER_OPTIONAL)
        installation = guid(installation_id)
        voucher, claim = _observation_voucher(job, require_receipt=True)
        if (brand.pk != job.company_id or not installation or any(grant.get(key) != value for key, value in
                _recovery_identity(job, current, voucher, installation).items())):
            raise ValidationError("The recovery grant is outside the current voucher or connector scope.")
        _current_proof(brand, grant["challenge_id"], technical, current, context.provenance)
        recovery_id = grant["operation_id"]
        if TallyInvoiceSyncAction.objects.filter(company_id=job.company_id, action=RECOVERY_WINDOW,
                                                details__operation_id=recovery_id).exists():
            raise ValidationError("This recovery grant was already consumed.")
        ticket = _issue_observation_window(job, voucher, payload, {**claim, "operation": RECOVER_OPTIONAL,
            "connector_id": str(current.identifier), "installation_id": str(installation), "recovery_id": recovery_id,
        }, expiry=parse_datetime(grant["authorized_at"]) + LIFETIME)
        TallyInvoiceSyncAction.objects.create(job=job, company_id=job.company_id, connection=technical, actor=actor, action=RECOVERY_WINDOW,
                    previous_status=job.status, new_status=job.status,
                    details={"operation_id": recovery_id, "authorization": grant, "window": ticket["scope"]})
        return ticket


def _classify_observation(job, voucher, snapshot, capture):
    candidates = capture["candidates"]
    if capture.get("complete") is not True:
        return "INCOMPLETE_CAPTURE", None, []
    if capture.get("ambiguous") is True or len(candidates) > 1:
        return "DUPLICATE_VOUCHER", None, []
    if not candidates:
        return "VOUCHER_MISSING", None, []
    row = candidates[0]
    identity = guid(row.get("voucher_guid"))
    if identity is None or str(identity) != voucher.external_id:
        return "VOUCHER_IDENTITY_UNVERIFIED", None, []
    collisions = TallyVoucher.objects.filter(company_id=job.company_id, connection__dataset_id=job.connection.dataset_id
        ).exclude(pk=voucher.pk).alias(identity=normalized_guid("external_id")).filter(
            Q(identity=identity.hex) | Q(reference_number=snapshot["external_reference"]),
        ).exists() or TallyInvoiceSyncJob.objects.filter(
            company_id=job.company_id, connection__dataset_id=job.connection.dataset_id,
        ).exclude(pk=job.pk).alias(identity=normalized_guid("tally_voucher_identifier")).filter(
            Q(identity=identity.hex) | Q(reconciliation_details__master_id=job.reconciliation_details["master_id"]),
        ).exists()
    if collisions:
        return "DUPLICATE_VOUCHER", None, []
    optional = row.get("optional")
    number = row.get("voucher_number")
    if type(row.get("master_id")) is not int or row["master_id"] != job.reconciliation_details["master_id"]:
        return "MASTER_ID_UNVERIFIED", optional, []
    if row.get("deleted") is True or row.get("cancelled") is True:
        return ("VOUCHER_DELETED" if row.get("deleted") is True else "VOUCHER_CANCELLED"), optional, []
    if (type(optional) is not bool or row.get("cancelled") is not False or row.get("deleted") is not False
        or not isinstance(number, str) or len(number) > 100):
        return "INCOMPLETE_VOUCHER_EVIDENCE", optional, []
    expected = observation_accounting(snapshot)
    observed = row.get("accounting")
    if not isinstance(observed, dict):
        return "INCOMPLETE_VOUCHER_EVIDENCE", optional, []
    def matches(key):
        if key not in expected or key not in observed:
            return False
        left, right = expected[key], observed[key]
        if key in {"lines", "tax_allocations"} and isinstance(left, list) and isinstance(right, list):
            return Counter(map(canonical_hash, left)) == Counter(map(canonical_hash, right))
        return canonical_hash(left) == canonical_hash(right)

    differences = sorted(key for key in expected.keys() | observed.keys() if not matches(key))
    party = observed.get("party_classification")
    if (any(key not in observed or observed[key] is None for key in expected)
        or not isinstance(party, dict) or any(party.get(key) is None for key in expected["party_classification"])):
        return "INCOMPLETE_VOUCHER_EVIDENCE", optional, differences
    if differences:
        return "ACCOUNTING_DISCREPANCY", optional, differences
    if optional and job.voucher_state == "REGULAR_VERIFIED":
        return "UNEXPECTED_OPTIONAL", optional, []
    return ("OPTIONAL_VERIFIED" if optional else "REGULAR_VERIFIED"), optional, []


def report_optional_observation(*, job_id, connector, report):
    from .company_lifecycle import _current_proof, _locked_admin
    from .invoice_reconciliation import OBSERVATION_ACTIONS

    if not isinstance(report, dict) or len(json.dumps(report, default=str)) > 131072:
        raise ValidationError("The observation report exceeds the supported evidence scope.")
    with _locked_job(connector, job_id) as (job, technical, current, _, snapshot, _):
        scope = report.get("scope") or {}
        if not isinstance(scope, dict):
            raise ValidationError("The observation is outside the original verified scope.")
        recovery = scope.get("operation") == RECOVER_OPTIONAL
        voucher, claim = _observation_voucher(job, require_receipt=recovery)
        details = job.reconciliation_details
        installation = guid(scope.get("installation_id"))
        if recovery:
            authority = job.actions.filter(company_id=job.company_id, connection=technical, action=RECOVERY_WINDOW,
                                          details__operation_id=scope.get("recovery_id"), details__window=scope).first()
            if not authority or not installation:
                raise ValidationError("The recovery window is outside the original verified scope.")
            grant = authority.details["authorization"]
            brand, _ = _locked_admin(job.company_id, grant["actor_id"])
            if any(grant.get(key) != value for key, value in _recovery_identity(job, current, voucher, installation).items()):
                raise ValidationError("The recovery credential or installation changed.")
        else:
            _original_observer(job, current, claim, installation)
        fixed = set(claim) - ({"operation", "connector_id", "installation_id"} if recovery else {"operation"})
        if (not guid(scope.get("observation_id")) or any(scope.get(key) != claim[key] for key in fixed)
            or scope.get("operation") not in {OBSERVE_OPTIONAL, RECOVER_OPTIONAL}):
            raise ValidationError("The observation is outside the original verified scope.")
        key = scope["observation_id"]
        digest = canonical_hash(report)
        actions = job.actions.filter(company_id=job.company_id, connection=technical, details__observation_id=key)
        replay = actions.filter(action__in=OBSERVATION_ACTIONS, details__report_sha256=digest).first()
        if replay:
            return replay.details["result"]
        if recovery:
            _current_proof(brand, grant["challenge_id"], technical, current, job.workspace_revision)
        window = details.get("observation_window")
        now = timezone.now()
        completed = actions.filter(action="SYNTHETIC_VOUCHER_OBSERVATION").first()
        conflict = (completed and completed.details["observation"]["scope"] == scope
                    and details.get("last_observation", {}).get("observation_id") == key and not window)
        if (scope != window and not conflict) or now >= parse_datetime(scope["expires_at"]):
            raise ValidationError("The observation window is stale or was not issued for this report.")
        capture = report.get("capture") or {}
        if not isinstance(capture, dict):
            raise ValidationError("The capture lacks bounded current company evidence.")
        candidates = capture.get("candidates")
        try:
            observed_at = parse_datetime(report.get("observed_at") or "")
        except (ValueError, TypeError):
            observed_at = None
        if (not observed_at or timezone.is_naive(observed_at) or not parse_datetime(scope["issued_at"]) <= observed_at <= now
            or guid(capture.get("company_guid")) != technical.dataset_observed_guid
            or capture.get("company_name") != snapshot["tally_company_name"]
            or type(capture.get("complete")) is not bool or type(capture.get("ambiguous")) is not bool
            or not isinstance(candidates, list) or len(candidates) > 8 or any(not isinstance(row, dict) for row in candidates)):
            raise ValidationError("The capture lacks bounded current company evidence.")
        if conflict:
            finding = {"observation_id": key, "observed_at": observed_at.isoformat(), "outcome": "CONFLICTING_OBSERVATION",
                       "observed_optional": None, "fields": [], "observed_number": "", "number_verified": False}
            _save_observation(job, technical, finding, report, digest, current, "SYNTHETIC_OBSERVATION_CONFLICT")
            return finding
        outcome, optional, fields = _classify_observation(job, voucher, snapshot, capture)
        number = candidates[0].get("voucher_number") if len(candidates) == 1 and optional is not None else ""
        number = number.strip() if isinstance(number, str) and len(number) <= 100 else ""
        result = {"observation_id": key, "observed_at": observed_at.isoformat(), "outcome": outcome,
                  "observed_optional": optional if type(optional) is bool else None,
                  "fields": [field for field in fields if field in observation_accounting(snapshot)],
                  "observed_number": number, "number_verified": bool(number and outcome in {"OPTIONAL_VERIFIED", "REGULAR_VERIFIED"})}
        del details["observation_window"]
        if outcome in {"OPTIONAL_VERIFIED", "REGULAR_VERIFIED"} and job.status != "NEEDS_REVIEW":
            voucher.is_optional, voucher.voucher_number, voucher.last_seen_at = optional, number, observed_at
            voucher.save(update_fields=["is_optional", "voucher_number", "last_seen_at", "updated_at"])
            job.tally_voucher_number = number
        _save_observation(job, technical, result, report, digest, current)
        return result


def _save_observation(job, technical, result, report, digest, current, action="SYNTHETIC_VOUCHER_OBSERVATION"):
    previous = job.status
    outcome = result["outcome"]
    finding = outcome not in {"INCOMPLETE_CAPTURE", "OPTIONAL_VERIFIED", "REGULAR_VERIFIED"}
    if outcome != "INCOMPLETE_CAPTURE":
        job.reconciliation_details["last_observation"] = result
        if outcome in {"OPTIONAL_VERIFIED", "REGULAR_VERIFIED"} and previous != "NEEDS_REVIEW":
            regular = outcome == "REGULAR_VERIFIED"
            job.status = "SYNCED" if regular else "OPTIONAL_PENDING"
            job.voucher_state = "REGULAR_VERIFIED" if regular else "OPTIONAL_PENDING"
            job.reconciliation_status = "VERIFIED" if regular else "OPTIONAL_PENDING"
        elif finding:
            job.reconciliation_details["review_observation"] = result
            job.status, job.reconciliation_status = "NEEDS_REVIEW", "REQUIRED"
            job.error_code = outcome
            job.error_message = "Voucher observation requires accounting review. The original association is retained."
    result["review_required"] = job.status == "NEEDS_REVIEW"
    audit = TallyInvoiceSyncAction.objects.create(job=job, company_id=job.company_id, connection=technical, action=action,
        previous_status=previous, new_status=job.status, details={"observation_id": result["observation_id"],
        "report_sha256": digest, "result": result, "observation": report, "credential_sha256": credential_fingerprint(current)})
    if finding:
        job.reconciliation_details["review_observation_audit_id"] = audit.pk
        job.reconciliation_details.pop("review_decision_id", None)
    job.save(update_fields=["status", "voucher_state", "reconciliation_status", "reconciliation_details",
                            "tally_voucher_number", "error_code", "error_message", "updated_at"])
    correction = (previous == "NEEDS_REVIEW" and outcome in {"OPTIONAL_VERIFIED", "REGULAR_VERIFIED"}
                  and report["scope"].get("finding_audit_id") and job.reconciliation_details.get("review_observation", {}).get("outcome")
                  == "ACCOUNTING_DISCREPANCY" and job.reconciliation_details.get("review_decision_id"))
    if finding or correction:
        from .incidents import enqueue_work

        if not enqueue_work(job.company_id, "invoice", job.invoice_id):
            notice = {"brand_id": job.company_id, "dataset_id": technical.dataset_id, "workspace_revision": job.workspace_revision}
            title = "Invoice correction evidence ready" if correction else "Invoice accounting review"
            transaction.on_commit(lambda: _notify_invoice_finding(job.pk, audit.pk, notice, title), robust=True)


def _notify_invoice_finding(job_id, audit_id, notice, title="Invoice accounting review"):
    for user_id in get_user_model().objects.filter(brand_id=notice["brand_id"], role="ADMIN", is_active=True).values_list("pk", flat=True):
        notify_user_safely(user_id, title, "Open Tally Invoice Sync to review the retained accounting evidence.",
                           data={"type": "invoice_review", "job_id": str(job_id), "finding_id": str(audit_id)},
                           commercial_notice=notice)
