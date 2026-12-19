"""Recover an unsent installed invoice from a positively identified legacy reference collision."""

from datetime import datetime
from hashlib import sha256
from re import fullmatch
from xml.etree import ElementTree

from django.db.models import Q
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.business.datasets import commercial_operation
from apps.orders.models import DispatchInvoice

from . import fleet
from .connection_lifecycle import master_record_id
from .master_sync import require_actual_database
from .models import TallyInvoiceSyncAction, TallyInvoiceSyncJob, TallyVoucher
from .operating_scope import operational_connections
from .scheduling import active_request_administrator
from .services import (
    SUPERSEDED_BEFORE_SEND, _create_optional_sync_job, _current_dispatch_approval, canonical_hash,
    installed_optional_runtime, reviewed_optional_job, stopped_before_optional_send, uses_reviewed_bill_reference,
)


def historical_reference_evidence(snapshot, company_guid, provider_xml):
    if not isinstance(provider_xml, bytes) or not 0 < len(provider_xml) <= 8 * 1024 * 1024 or b"<!" in provider_xml:
        raise ValidationError("Provide the bounded XML result from the approved local Tally read.")
    try:
        root = ElementTree.fromstring(provider_xml)
        collection, = root.findall("./BODY/DATA/COLLECTION")
        voucher, = collection.findall("VOUCHER")
        status, = root.findall("./HEADER/STATUS")
        fields = {}
        for key in ("DATE", "MASTERID", "GUID", "REFERENCE", "PARTYLEDGERNAME"):
            field, = voucher.findall(key)
            fields[key] = (field.text or "").strip()
        voucher_date = datetime.strptime(fields["DATE"], "%Y%m%d").date().isoformat()
        master = int(fields["MASTERID"])
    except (ValueError, ElementTree.ParseError):
        raise ValidationError("Tally must return one identifiable older voucher at the original reference.") from None
    identity = master_record_id(fields["GUID"], company_guid)
    party = fields["PARTYLEDGERNAME"]
    if (root.tag != "ENVELOPE" or (status.text or "").strip() != "1"
            or not identity or master <= 0 or identity != f"{company_guid}-{master:08x}"
            or fields["REFERENCE"] != snapshot["external_reference"]
            or not party or party.casefold() == snapshot["ledger_name"].strip().casefold()
            or voucher_date >= snapshot["invoice_date"]):
        raise ValidationError("The existing Tally voucher cannot be distinguished from this invoice.")
    return {"old_reference": snapshot["external_reference"], "voucher_identity": identity,
            "master_id": master, "voucher_date": voucher_date, "provider_sha256": sha256(provider_xml).hexdigest()}


def reissue_unsent_reference_collision(invoice_id, job_id, actor, reference, provider_xml):
    """Local qualification procedure. The replacement starts in validation only."""
    baseline = require_actual_database()
    brand = baseline["commercial_testing_brand"]
    with commercial_operation(brand) as context:
        if not active_request_administrator(actor.pk, brand):
            raise PermissionDenied("An active administrator of the isolated workspace is required.")
        connection = operational_connections(brand, context=context).filter(pk=baseline["connection"]).first()
        runtime = installed_optional_runtime(connection) if connection else None
        state = fleet.state_for(connection) if runtime else None
        if (not state or not fleet.current_credential(state) or not state.installations.get(runtime["installation"])
                or any(entry.get("window") for entry in state.installations.values())):
            raise ValidationError("The original installed connector and an idle provider are required.")
        fleet.prevent_new(connection)
        invoice = DispatchInvoice.objects.select_for_update().filter(
            pk=invoice_id, dataset_id=context.dataset_id, customer__company_id=brand, review_status="APPROVED",
        ).first()
        if not invoice:
            raise ValidationError("Select the original approved invoice from this workspace.")
        original = invoice.approved_tally_snapshot
        jobs = TallyInvoiceSyncJob.objects.select_for_update().filter(
            Q(invoice=invoice) | Q(invoice__isnull=True, order=invoice.dispatch_order),
        )
        job = jobs.filter(pk=job_id, invoice=invoice, company_id=brand, connection=connection,
                          workspace_revision=context.provenance, order_id=invoice.dispatch_order_id).first()
        if (not job or not stopped_before_optional_send(job)
                or jobs.exclude(pk=job_id).exclude(SUPERSEDED_BEFORE_SEND, invoice=invoice, company_id=brand,
                                                   connection=connection, workspace_revision=context.provenance).exists()
                or not (job.invoice_snapshot == original or reviewed_optional_job(job))):
            raise ValidationError("All attempts must have stopped before sending.")
        snapshot = job.invoice_snapshot
        if (snapshot.get("external_reference") != f"stockflow-invoice-{invoice.pk}"
                or snapshot.get("tally_company_guid") != baseline["company_guid"]
                or not fullmatch(r"SF[A-Z2-7]{16}", reference)
                or TallyInvoiceSyncJob.objects.filter(connection=connection, invoice_snapshot__external_reference=reference).exists()
                or TallyVoucher.objects.filter(connection__dataset_id=context.dataset_id, company_id=brand,
                                               reference_number=reference).exists()):
            raise ValidationError("The original legacy reference and a fresh replacement reference are required.")
        evidence = historical_reference_evidence(snapshot, baseline["company_guid"], provider_xml)
        readiness = _current_dispatch_approval(
            invoice, connection, context, review_bill_wise=uses_reviewed_bill_reference(job),
        )
        if readiness["approval_facts"] != snapshot["approval_facts"]:
            raise ValidationError("The approved accounting evidence changed.")
        updated = {**snapshot, "external_reference": reference}
        updated.pop("approval_sha256")
        updated["approval_sha256"] = canonical_hash(updated)
        job.status, job.error_code = "FAILED", "SUPERSEDED_BEFORE_SEND"
        job.error_message = "The original reference belonged to an older Tally voucher. This invoice stopped before sending."
        job.save(update_fields=["status", "error_code", "error_message", "updated_at"])
        TallyInvoiceSyncAction.objects.create(
            job=job, company_id=brand, connection=connection, actor=actor,
            action="UNSENT_INVOICE_SUPERSEDED", previous_status="NEEDS_REVIEW", new_status=job.status,
            details={"approval_sha256": snapshot["approval_sha256"], "provider_evidence": evidence},
        )
        replacement = _create_optional_sync_job(invoice, context, connection, updated, actor, "MANUAL", replacement=True)
        TallyInvoiceSyncAction.objects.create(
            job=replacement, company_id=brand, connection=connection, actor=actor,
            action="OPTIONAL_REFERENCE_REISSUED", new_status=replacement.status,
            details={"previous_job_id": job.pk, "previous_approval_sha256": snapshot["approval_sha256"],
                     "approval_sha256": updated["approval_sha256"], "provider_evidence": evidence,
                     "source_epoch": baseline["epoch"], "observed_company_guid": baseline["company_guid"]},
        )
        return replacement
