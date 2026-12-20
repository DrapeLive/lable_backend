import hashlib
from base64 import b32encode
from collections import defaultdict
from copy import deepcopy
import json
import re
from secrets import token_bytes
import string
import uuid
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace

from django.conf import settings
from django.db import transaction
from django.db.models import F, Q, Sum
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError
from apps.business.subscriptions import feature_enabled, require_feature
from apps.business.datasets import commercial_operation, operating_context

from .diagnostics import diagnostic
from .connection_lifecycle import guid, master_record_id
from .operating_scope import accounting, operational_connections, require_operational_connection
from .models import (
    TallyAgentGroupAssignment,
    TallyBillOutstanding,
    TallyCompanyConnection,
    TallyCustomerOutstanding,
    TallyCustomerSalesLedger,
    TallyGstRegistration,
    TallyLedger,
    TallyLedgerGroup,
    TallyLedgerSyncJob,
    TallyLedgerSyncAction,
    TallyManagementAudit,
    TallyMappingRule,
    TallyInvoiceSyncJob,
    TallyInvoiceSyncAction,
    TallyOutstandingSnapshot,
    TallySyncBatch,
    TallySyncRun,
    TallyVoucher,
    TallyVoucherBatch,
    TallyStockMaster,
    TallyStockMasterConfiguration,
    TallyStockGroup,
    TallyUnitOfMeasure,
    TallyVoucherType,
    TallyTaxLedgerRule,
    TallyGstRate,
    TallyStockDeductionAuthorization,
)


def verified_company_identity_matches(connection):
    if connection.dataset_id:
        return bool(verified_company_guid(connection))
    identifier = str(connection.verified_company_identifier or "").strip()
    if not identifier:
        return False
    if identifier.casefold() in {
        str(connection.external_id or "").strip().casefold(),
        str(connection.name or "").strip().casefold(),
    }:
        return True
    try:
        uuid.UUID(identifier)
        return True
    except (ValueError, AttributeError):
        return False


def verified_company_guid(connection):
    identifier = str(connection.verified_company_identifier or "").strip()
    legacy_guid = guid(identifier)
    if not connection.dataset_id:
        return str(legacy_guid) if legacy_guid else ""
    observed = connection.dataset_observed_guid
    if (observed and observed == connection.dataset.verified_tally_company_guid
            and connection.dataset_verified_at and connection.dataset_verification_source == "CONNECTOR_XML"
            and (not identifier or legacy_guid == observed)):
        return str(observed)
    return ""


def test_company_allowlisted(connection, connector_identifier=None):
    identifier = str(connection.verified_company_identifier or "").strip().casefold()
    allowed = getattr(settings, "TALLY_TEST_COMPANY_IDENTIFIERS", frozenset())
    return bool(
        connection.is_test_company
        and identifier
        and identifier in allowed
        and verified_company_identity_matches(connection)
        and connection.test_connector_identifier
        and (
            connector_identifier is None
            or str(connection.test_connector_identifier) == str(connector_identifier)
        )
    )


def test_connection_authorized(connection, connector_identifier=None):
    return bool(settings.TALLY_TEST_IMPORT_ENABLED and test_company_allowlisted(connection, connector_identifier))


def _resolve_invoice_tax_rules(connection, lines, supplier_code, place_of_supply_code, treatment):
    """Resolve every line's explicit rate to imported GST/Cess ledgers."""
    from . import gst
    from .invoicing import money

    diagnostics = []
    allocations = []
    resolved_ledgers = []
    tax_rule_snapshots = []
    supplier = gst.gst_state_code(supplier_code)
    place = gst.gst_state_code(place_of_supply_code)
    taxable = str(treatment or "").upper() not in {gst.TREATMENT_EXEMPT, gst.TREATMENT_NIL}
    intra = bool(supplier and place and supplier == place)
    utgst = intra and place in gst.UTGST_STATE_CODES

    if not supplier or not place:
        diagnostics.append(diagnostic(
            "gst_state_required",
            "Supplier state and actual place of supply are required for rule-based GST resolution.",
            "error",
            "Verify supplier registration state and the invoice place of supply.",
            invoice_blocking=True,
        ))

    for index, line in enumerate(lines):
        amount = Decimal(str(line.get("amount") or 0))
        raw_rate = line.get("gst_rate")
        raw_cess = line.get("cess_rate")
        if taxable and settings.TALLY_RULE_ENGINE_ENABLED and raw_rate in (None, ""):
            diagnostics.append(diagnostic(
                "gst_rate_missing",
                f"Invoice line {index + 1} has no explicitly configured GST rate.",
                "error",
                "Set the rate from an approved item/tax configuration; no rate is inferred.",
                invoice_blocking=True,
            ))
            continue
        if taxable and raw_cess in (None, ""):
            diagnostics.append(diagnostic(
                "cess_rate_missing",
                f"Invoice line {index + 1} has no explicit Cess applicability/rate.",
                "error",
                "Set Cess to 0 when not applicable, or configure the approved Cess rate.",
                invoice_blocking=True,
            ))
            continue
        try:
            gst_rate = Decimal(str(raw_rate or 0))
            cess_rate = Decimal(str(raw_cess or 0))
        except (InvalidOperation, ValueError, TypeError):
            diagnostics.append(diagnostic(
                "gst_rate_invalid",
                f"Invoice line {index + 1} contains an invalid GST/Cess rate.",
                "error",
                "Use explicit numeric rates between 0 and 100.",
                invoice_blocking=True,
            ))
            continue
        if (not gst_rate.is_finite() or not cess_rate.is_finite()
                or gst_rate < 0 or gst_rate > 100 or cess_rate < 0 or cess_rate > 100):
            diagnostics.append(diagnostic(
                "gst_rate_invalid",
                f"Invoice line {index + 1} GST/Cess rate is outside 0–100.",
                "error",
                "Use explicit numeric rates between 0 and 100.",
                invoice_blocking=True,
            ))
            continue
        if not taxable and (gst_rate or cess_rate):
            diagnostics.append(diagnostic(
                "exempt_supply_tax_ledgers",
                f"Exempt/nil invoice line {index + 1} has a non-zero tax rate.",
                "error",
                "Confirm its GST treatment and approved rate.",
                invoice_blocking=True,
            ))
            continue

        components = []
        if gst_rate:
            if not supplier or not place:
                continue
            cgst_rate_val = line.get("cgst_rate")
            sgst_rate_val = line.get("sgst_rate")
            igst_rate_val = line.get("igst_rate")
            if intra:
                if cgst_rate_val is not None:
                    try:
                        cgst_rate_val = Decimal(str(cgst_rate_val))
                    except (InvalidOperation, ValueError, TypeError):
                        cgst_rate_val = None
                if sgst_rate_val is not None:
                    try:
                        sgst_rate_val = Decimal(str(sgst_rate_val))
                    except (InvalidOperation, ValueError, TypeError):
                        sgst_rate_val = None
                if cgst_rate_val is not None and sgst_rate_val is not None:
                    components.extend((("CGST", cgst_rate_val), ("UTGST" if utgst else "SGST", sgst_rate_val)))
                elif settings.TALLY_RULE_ENGINE_ENABLED:
                    diagnostics.append(diagnostic("gst_rate_missing", "Independent local GST components are missing.",
                        "error", "Import verified component rates for the invoice date.", invoice_blocking=True))
                    continue
            else:
                if igst_rate_val is not None:
                    try:
                        igst_rate_val = Decimal(str(igst_rate_val))
                    except (InvalidOperation, ValueError, TypeError):
                        igst_rate_val = None
                if igst_rate_val is not None:
                    components.append(("IGST", igst_rate_val))
                elif settings.TALLY_RULE_ENGINE_ENABLED:
                    diagnostics.append(diagnostic("gst_rate_missing", "Independent IGST evidence is missing.",
                        "error", "Import verified IGST for the invoice date.", invoice_blocking=True))
                    continue
        if cess_rate:
            components.append(("CESS", cess_rate))

        for tax_kind, rate in components:
            result = resolve_tax_ledger_rules(connection, tax_kind, rate, place)
            diagnostics.extend(result["diagnostics"])
            tax_snapshot = result.get("snapshot", {})
            tax_rule_snapshots.append({"line_index": index, **tax_snapshot})
            if result.get("resolved_ledger") is None:
                continue
            allocation = {
                "kind": tax_kind,
                "ledger": result["resolved_ledger"],
                "ledger_id": tax_snapshot["tax_ledger_id"],
                "rate": str(rate),
                "amount": str(money(amount * rate / Decimal(100))),
                "rule_id": result["matched_rule_id"],
            }
            allocations.append(allocation)
            resolved_ledgers.append({
                "kind": tax_kind,
                "ledger": allocation["ledger"],
                "ledger_id": allocation["ledger_id"],
                "rate": allocation["rate"],
            })

    return allocations, resolved_ledgers, tax_rule_snapshots, diagnostics


def dispatch_invoice_items(selected_lines, *, quantities_in_pieces=False):
    """Project dispatched sets or invoice pieces at the original per-piece price."""
    from apps.orders.utils import line_piece_count

    items = []
    subtotal = Decimal("0")
    for item, quantity in selected_lines:
        pieces = 1 if quantities_in_pieces else line_piece_count(item)
        line_total = Decimal(item.item_price) * quantity * pieces
        subtotal += line_total
        items.append(
            {
                "order_item_id": item.id,
                "item_name": item.item_name,
                "quantity": quantity,
                **({"quantity_is_pieces": True} if quantities_in_pieces else {}),
                "item_price": str(item.item_price),
                "size_group": item.size_group,
                "item_type": item.item_type,
                "size": item.size,
                "piece_count": pieces,
                "discount": "0.00",
                "tax": "0.00",
                "line_total": str(line_total),
            }
        )
    return items, subtotal


def _attach_dispatch_evidence(items, readiness):
    mapped_lines = {line.get("order_item_id"): line for line in readiness["lines"]}
    evidence = {
        "dispatch_evidence_required": True,
        **{key: readiness[key] for key in (
            "connection_id", "company_id", "dataset_id", "workspace", "workspace_revision", "accounting",
            "approval_facts", "accounting_config", "freshness", "grouped_lines", "tax_allocations", "subtotal", "total",
        )},
        **{key: readiness[key] for key in ("selected_sales_ledger", "selected_voucher_type", "selected_voucher_class")
           if readiness.get(key)},
        **({"sales_rule": readiness["invoice_snapshot"]["sales_rule"]}
           if (readiness.get("invoice_snapshot") or {}).get("sales_rule") else {}),
    }
    return [{**item, "dispatch_evidence": {**evidence, "line": mapped_lines.get(item["order_item_id"])}} for item in items]


@transaction.atomic
def create_dispatch_invoice(order, dispatched_at=None, selected_sets=None, readiness=None, *,
                            quantities_in_pieces=False, preparation_digest=None, order_items=None):
    from apps.orders.models import Order, DispatchInvoice, DispatchInvoiceAudit

    dispatched_at = dispatched_at or timezone.now()
    root = order
    while root.split_from_id:
        root = root.split_from
    Order.objects.select_for_update().get(pk=root.pk)
    if not quantities_in_pieces:
        existing = DispatchInvoice.objects.filter(dispatch_order=order).first()
        if existing:
            return existing
    sequence = (
        DispatchInvoice.objects.select_for_update()
        .filter(original_order=root)
        .count()
        + 1
    )
    items_by_id = {item.pk: item for item in (order.items.all() if order_items is None else order_items)}
    lines = (
        (items_by_id[item_id], sets)
        for item_id, sets in sorted((selected_sets or {}).items())
        if sets > 0 and item_id in items_by_id
    ) if selected_sets is not None else ((item, item.quantity) for item in items_by_id.values())
    items, subtotal = dispatch_invoice_items(lines, quantities_in_pieces=quantities_in_pieces)
    if readiness and readiness.get("accounting_required") and readiness.get("lines"):
        items = _attach_dispatch_evidence(items, readiness)
    total = Decimal(readiness["total"]) if items and items[0].get("dispatch_evidence") else subtotal
    invoice = DispatchInvoice.objects.create(
        original_order=root,
        dispatch_order=order,
        customer=order.customer,
        dataset_id=order.dataset_id,
        invoice_number=f"INV-{root.id}-{sequence:02d}",
        sequence=sequence,
        item_snapshot=items,
        subtotal=subtotal,
        tax=total - subtotal,
        total=total,
        dispatched_at=dispatched_at,
    )
    DispatchInvoiceAudit.objects.create(
        invoice=invoice,
        action="INVOICE_GENERATED",
        new_status=invoice.review_status,
        details={
            "dispatch_order_id": order.id,
            "dispatch_evidence_required": bool(readiness and readiness.get("accounting_required")),
            **({"preview_digest": preparation_digest} if preparation_digest else {}),
        },
    )
    if readiness and (readiness.get("remember_sales_ledger") or readiness.get("remember_voucher_type")):
        config = readiness["invoice_snapshot"]["accounting_config"]
        defaults = {"ledger_id": config["sales_ledger_id"]}
        if readiness.get("remember_voucher_type"):
            defaults["voucher_type_id"] = config["voucher_type_id"]
        TallyCustomerSalesLedger.objects.update_or_create(
            customer_id=order.customer_id, defaults=defaults,
        )
    return invoice


@transaction.atomic
def enqueue_dispatch_invoice(
    invoice, requested_by=None, source="AUTO", connection=None, job_type="STANDARD",
    confirmed_at=None, sync_intent=None,
):
    customer = invoice.customer
    brand_id = customer.company_id or (customer.agent.user.brand_id if customer.agent_id else None)
    with commercial_operation(brand_id) as context:
        if not context.available or invoice.dataset_id != context.dataset_id:
            return None
        if invoice.dataset_id is not None:
            approved_connection = (invoice.approved_tally_snapshot or {}).get("connection_id")
            if connection is not None and approved_connection is not None and approved_connection != connection.pk:
                raise ValidationError("The approved invoice belongs to a historical technical connection.")
            if sync_intent not in (None, "OPTIONAL"):
                raise ValidationError({"invoice": ["regular_sales_intent_rejected"]})
            return prepare_invoice_sync_job(invoice, requested_by, source=source, connection=connection)
        return _enqueue_dispatch_invoice(invoice, requested_by, source, connection, job_type, confirmed_at, sync_intent)


def _enqueue_dispatch_invoice(invoice, requested_by, source, connection, job_type, confirmed_at, sync_intent):
    from apps.orders.models import DispatchInvoice
    invoice = DispatchInvoice.objects.select_for_update(of=("self",)).select_related(
        "customer__tally_ledger__connection", "customer__agent__user"
    ).get(pk=invoice.pk)
    frozen_intent = str((invoice.approved_tally_snapshot or {}).get("sync_intent") or "REGULAR").upper()
    sync_intent = str(sync_intent or frozen_intent).upper()
    if invoice.review_status != "APPROVED":
        return None
    if connection is None and invoice.approved_tally_snapshot:
        connection = TallyCompanyConnection.objects.filter(
            pk=invoice.approved_tally_snapshot.get("connection_id"), is_enabled=True
        ).first()
    if connection is None and invoice.customer.tally_ledger_id:
        connection = invoice.customer.tally_ledger.connection
    if connection is None and invoice.dataset_id is None:
        brand_id = invoice.customer.company_id or (
            invoice.customer.agent.user.brand_id if invoice.customer.agent_id else None
        )
        connection = operational_connections(brand_id).first() if brand_id else None
    if connection is None or not connection.is_enabled or (source == "AUTO" and not connection.auto_invoice_sync_enabled):
        return None
    if connection.dataset_id != invoice.dataset_id:
        raise ValidationError("The invoice and Tally connection belong to different datasets.")
    require_operational_connection(connection)
    approved_connection = (invoice.approved_tally_snapshot or {}).get("connection_id")
    if invoice.dataset_id is not None and approved_connection is not None and approved_connection != connection.pk:
        raise ValidationError("The approved invoice belongs to a historical technical connection.")
    if sync_intent not in {"REGULAR", "OPTIONAL"}:
        raise ValidationError({"sync_intent": "Select REGULAR or OPTIONAL."})
    if frozen_intent == "OPTIONAL" and sync_intent != "OPTIONAL":
        raise ValidationError({"sync_intent": "An approved Optional Sales invoice cannot become a Regular Sales job."})
    if sync_intent == "OPTIONAL" and (
        job_type != "TEST_IMPORT"
        or not settings.TALLY_OPTIONAL_VOUCHER_ENABLED
        or not test_connection_authorized(connection)
    ):
        raise ValidationError({"sync_intent": "Optional vouchers are available only for explicitly authorized local test connections."})
    ledger = TallyLedger.objects.filter(connection=connection).filter(
        Q(pk=invoice.customer.tally_ledger_id) | Q(customer=invoice.customer)
    ).first()
    if invoice.approved_tally_snapshot:
        ledger = TallyLedger.objects.filter(
            pk=invoice.approved_tally_snapshot.get("ledger_id"), connection=connection
        ).first()
    company_id = invoice.customer.company_id or (invoice.customer.agent.user.brand_id if invoice.customer.agent_id else None)
    if connection.company_id != company_id:
        raise ValidationError("The invoice and Tally connection belong to different companies.")
    snapshot = _outbound_invoice_snapshot(invoice, connection, ledger)
    errors = invoice_validation_errors(snapshot)
    errors.extend(
        issue["code"]
        for issue in snapshot.get("rule_diagnostics", [])
        if issue.get("invoice_blocking")
    )
    sales_ledger_name = str((snapshot.get("accounting_config") or {}).get("sales_ledger") or "").strip()
    if sales_ledger_name:
        sales_ledger = TallyLedger.objects.filter(
            connection=connection, name=sales_ledger_name
        ).select_related("parent_group").first()
        if sales_ledger is None:
            errors.append("sales_ledger_not_imported")
        elif sales_ledger_classification(sales_ledger) != "eligible":
            errors.append("sales_ledger_classification_invalid")
    numbering_issue = voucher_numbering_issue(connection, connection.accounting_config)
    if numbering_issue:
        errors.append(numbering_issue)
    errors = sorted(set(errors))
    # Legacy validation callers retain their queue label. Connector claims require explicit read-back.
    status_value = "MAPPING_REQUIRED" if errors else "QUEUED"
    prefix = "test-import" if job_type == "TEST_IMPORT" else "dispatch-invoice"
    if sync_intent == "OPTIONAL":
        frozen_config = snapshot.get("accounting_config") or {}
        if (not frozen_config.get("optional_voucher_enabled")
                or not frozen_config.get("optional_voucher_type_id")):
            raise ValidationError({"sync_intent": "The approved invoice snapshot has no explicit Optional voucher policy."})
        optional_type = TallyVoucherType.objects.filter(
            pk=frozen_config["optional_voucher_type_id"],
            connection=connection,
            company=connection.company,
        ).first()
        if optional_type is None:
            raise ValidationError({"sync_intent": "The approved Optional voucher type is no longer imported for this connection."})
        frozen_config["voucher_type_id"] = optional_type.pk
        frozen_config["voucher_type"] = optional_type.name
        snapshot["sync_intent"] = "OPTIONAL"
        snapshot["optional_voucher"] = optional_type.name
    else:
        snapshot["sync_intent"] = "REGULAR"
    revision = operating_context(connection.company_id).provenance
    job, created = TallyInvoiceSyncJob.objects.get_or_create(
        connection=connection,
        idempotency_key=f"{prefix}:{invoice.id}",
        defaults={
            "workspace_revision": revision,
            "company": connection.company,
            "order": invoice.dispatch_order,
            "invoice": invoice,
            "customer": invoice.customer,
            "ledger": ledger,
            "invoice_number": invoice.invoice_number,
            "invoice_snapshot": snapshot,
            "rule_snapshot": snapshot.get("rule_snapshot", {}),
            "status": status_value,
            "error_message": ", ".join(errors),
            "request_source": source,
            "job_type": job_type,
            "invoice_representation": snapshot.get("invoice_representation", ""),
            "sync_intent": sync_intent,
            "voucher_state": "UNKNOWN",
            "optional_voucher": snapshot.get("optional_voucher", ""),
            "test_import_confirmed_at": confirmed_at,
            "requested_by": requested_by,
        },
    )
    if job.workspace_revision != revision:
        return None
    if not created:
        if job.sync_intent != sync_intent:
            raise ValidationError({"sync_intent": "This invoice already has a queued job with a different sync intent."})
        if _snapshot_references_stale_masters(job.invoice_snapshot, connection):
            previous_status = job.status
            job.status = "NEEDS_REVIEW"
            job.error_code = "snapshot_refresh_required"
            job.error_message = (
                "Masters changed since this job was created; "
                "re-approve the invoice to create a fresh job."
            )
            job.save(update_fields=["status", "error_code", "error_message", "updated_at"])
            TallyInvoiceSyncAction.objects.create(
                job=job, company=connection.company, connection=connection,
                actor=requested_by, action="SNAPSHOT_INVALIDATED",
                previous_status=previous_status, new_status="NEEDS_REVIEW",
                details={**_caller_details(requested_by), "invoice_id": invoice.id},
            )
            return None
        if job is None:
            status_value = "MAPPING_REQUIRED" if errors else "QUEUED"
            job, _ = TallyInvoiceSyncJob.objects.get_or_create(
                connection=connection,
                idempotency_key=f"{prefix}:{invoice.id}",
                defaults={
                    "workspace_revision": revision,
                    "company": connection.company,
                    "order": invoice.dispatch_order,
                    "invoice": invoice,
                    "customer": invoice.customer,
                    "ledger": ledger,
                    "invoice_number": invoice.invoice_number,
                    "invoice_snapshot": snapshot,
                    "rule_snapshot": snapshot.get("rule_snapshot", {}),
                    "status": status_value,
                    "error_message": ", ".join(errors),
                    "request_source": source,
                    "job_type": job_type,
                    "invoice_representation": snapshot.get("invoice_representation", ""),
                    "sync_intent": sync_intent,
                    "voucher_state": "UNKNOWN",
                    "optional_voucher": snapshot.get("optional_voucher", ""),
                    "test_import_confirmed_at": confirmed_at,
                    "requested_by": requested_by,
                },
            )
            TallyInvoiceSyncAction.objects.create(
                job=job,
                company=connection.company,
                connection=connection,
                actor=requested_by,
                action="AUTO_ENQUEUED" if source == "AUTO" else "SYNC_REQUESTED",
                previous_status="",
                new_status=job.status,
                details={"invoice_id": invoice.id, "snapshot_refreshed": True},
            )
            return job
        return job
    TallyInvoiceSyncAction.objects.create(
        job=job,
        company=connection.company,
        connection=connection,
        actor=requested_by,
        action="AUTO_ENQUEUED" if source == "AUTO" else "SYNC_REQUESTED",
        previous_status="",
        new_status=job.status,
        details={"invoice_id": invoice.id},
    )
    return job


def _caller_details(auth):
    """Extract auditable caller metadata without mutating actor FK constraints."""
    from django.contrib.auth import get_user_model
    user = get_user_model()
    if auth is None:
        return {"caller_type": "none", "caller_id": None, "caller_identifier": ""}
    if isinstance(auth, user):
        return {"caller_type": "user", "caller_id": auth.pk, "caller_name": str(auth)}
    try:
        identifier = getattr(auth, "identifier", None) or str(auth.pk)
    except Exception:
        identifier = type(auth).__name__
    return {"caller_type": type(auth).__name__, "caller_id": None,
            "caller_identifier": str(identifier)[:120]}


def _snapshot_references_stale_masters(snapshot, connection):
    """Check whether a snapshot's master ID references no longer exist on the connection."""
    from .models import TallyLedger
    ledger_id = snapshot.get("ledger_id")
    if ledger_id is not None and not isinstance(ledger_id, int):
        ledger_id = None
    if ledger_id is not None and not TallyLedger.objects.filter(pk=ledger_id, connection=connection).exists():
        return True
    for line in snapshot.get("grouped_lines", []):
        stock_master_id = line.get("stock_master_id")
        if isinstance(stock_master_id, int) and stock_master_id is not None:
            from .models import TallyStockMaster
            if not TallyStockMaster.objects.filter(pk=stock_master_id, connection=connection).exists():
                return True
    config = snapshot.get("accounting_config") or {}
    voucher_type_id = config.get("voucher_type_id")
    if isinstance(voucher_type_id, int) and voucher_type_id is not None:
        from .models import TallyVoucherType
        if not TallyVoucherType.objects.filter(pk=voucher_type_id, connection=connection).exists():
            return True
    sales_ledger_id = config.get("sales_ledger_id")
    if isinstance(sales_ledger_id, int) and sales_ledger_id is not None and sales_ledger_id != ledger_id:
        if not TallyLedger.objects.filter(pk=sales_ledger_id, connection=connection).exists():
            return True
    for tax_ledger in config.get("tax_ledgers", []):
        lid = tax_ledger.get("ledger_id")
        if isinstance(lid, int) and lid is not None and not TallyLedger.objects.filter(pk=lid, connection=connection).exists():
            return True
    return False


def _dispatch_master_selection(invoice, field):
    if invoice and invoice.item_snapshot:
        return (invoice.item_snapshot[0].get("dispatch_evidence") or {}).get(field)
    return None


def dispatch_voucher_config(connection, config, voucher_type):
    selected = {**config, "voucher_type_id": voucher_type["id"], "voucher_type": voucher_type["name"]}
    if installed_optional_profile(connection) and config.get("optional_voucher_enabled") is True:
        selected.update(optional_voucher_type_id=voucher_type["id"], optional_voucher_name=voucher_type["name"])
    return selected


def _optional_invoice_policy(connection, config=None, *, invoice=None):
    config = config if config is not None else (connection.accounting_config or {})
    if invoice and ((snapshot := invoice.approved_tally_snapshot or {}).get("controlled_execution_review")
                    or snapshot.get("execution_setup_check")):
        return TallyVoucherType.objects.filter(pk=snapshot["approval_facts"]["voucher"]["id"], connection=connection,
            company_id=connection.company_id, numbering_method__iexact="Automatic").first()
    if invoice and (rule := _dispatch_master_selection(invoice, "sales_rule")) and config.get("optional_voucher_enabled") is True:
        return TallyVoucherType.objects.filter(pk=rule["voucher_type_id"], connection=connection,
            company_id=connection.company_id, numbering_method__iexact="Automatic").first()
    if installed_optional_profile(connection) and config.get("optional_voucher_enabled") is True:
        if selected := _dispatch_master_selection(invoice, "selected_voucher_type"):
            config = dispatch_voucher_config(connection, config, selected)
        return TallyVoucherType.objects.filter(
            pk=config.get("voucher_type_id"), connection=connection, company_id=connection.company_id,
            name=config.get("voucher_type"), numbering_method__iexact="Automatic",
        ).first()
    if not settings.TALLY_OPTIONAL_VOUCHER_ENABLED or not config.get("optional_voucher_enabled"):
        return None
    voucher_id = config.get("optional_voucher_type_id")
    if not voucher_id or not test_connection_authorized(connection):
        return None
    voucher = TallyVoucherType.objects.filter(
        pk=voucher_id, connection=connection, company=connection.company
    ).first()
    if voucher is None or not voucher.is_inventory_voucher:
        return None
    return voucher


def installed_optional_profile(connection):
    from .master_sync import active_actual_baseline

    baseline = active_actual_baseline()
    profile = baseline.get("optional_sales")
    if (getattr(settings, "TALLY_ACTUAL_DOCKER_QUALIFICATION", False)
            and isinstance(profile, dict) and profile.get("prepare") is True
            and baseline.get("connection") == connection.pk and baseline.get("dataset") == connection.dataset_id
            and baseline.get("company_guid") == str(connection.dataset_observed_guid)):
        return profile
    from .master_sync import ACTUAL_SETUP
    from .prepared_sync import active_test_scope

    preview = active_test_scope(operating_context(connection.company_id))
    if (preview.get("optional_sales_preview") is True and preview.get("profile") == ACTUAL_SETUP
            and preview.get("connection") == connection.pk and preview.get("dataset") == connection.dataset_id
            and preview.get("company_guid") == str(connection.dataset_observed_guid)):
        return {"prepare": True}
    return None


def no_gst_invoice_test_allowed(connection):
    if connection.is_test_company and connection.verified_company_identifier and verified_company_identity_matches(connection):
        return True
    profile = installed_optional_profile(connection)
    if not profile or profile.get("no_gst_test") is not True or not verified_company_guid(connection):
        return False
    context = operating_context(connection.company_id)
    from .master_sync import active_actual_baseline

    baseline = active_actual_baseline()
    return context.available and context.dataset_id == connection.dataset_id and context.provenance == baseline.get("workspace_revision")


def installed_no_gst_accounting_evidence(connection, config, *, voucher=None):
    profile = installed_optional_profile(connection) or {}
    proof = profile.get("no_gst_accounting_invoice")
    if (not isinstance(proof, dict) or profile.get("no_gst_test") is not True
            or config.get("invoice_tax_mode") != "NO_GST_TEST" or config.get("invoice_representation") != "ACCOUNTING"
            or config.get("sync_intent") != "OPTIONAL" or config.get("optional_voucher_enabled") is not True
            or config.get("invoice_approval_policy", "MANUAL") != "MANUAL" or connection.auto_invoice_sync_enabled
            or config.get("tally_stock_deduction_allowed") is True or not no_gst_invoice_test_allowed(connection)):
        return None
    from .master_sync import active_actual_baseline

    baseline = active_actual_baseline()
    if (not baseline.get("epoch") or proof.get("source_epoch") != baseline["epoch"]
            or not re.fullmatch(r"[a-f0-9]{64}", str(proof.get("readback_sha256", "")))):
        return None
    try:
        voucher_date = date.fromisoformat(proof["voucher_date"])
    except (KeyError, TypeError, ValueError):
        return None
    if voucher_date.isoformat() != proof["voucher_date"] or voucher_date > timezone.localdate():
        return None
    voucher = voucher or TallyVoucherType.objects.filter(
        pk=config.get("voucher_type_id"), connection=connection, company_id=connection.company_id,
    ).first()
    identity = master_record_id(proof.get("voucher_type_guid"), connection.dataset_observed_guid)
    if (not identity or not voucher or voucher.connection_id != connection.pk or voucher.company_id != connection.company_id
            or voucher.pk != config.get("voucher_type_id") or voucher.name != config.get("voucher_type")
            or voucher.numbering_method.casefold() != "automatic"
            or master_record_id(voucher.external_id, connection.dataset_observed_guid) != identity):
        return None
    return {"voucher_type_guid": identity, "voucher_date": proof["voucher_date"],
            "readback_sha256": proof["readback_sha256"], "source_epoch": proof["source_epoch"]}


def installed_optional_job(job, connection):
    from .optional_execution_authority import approved_job

    if job and (job.invoice_snapshot.get("controlled_execution_review") or job.invoice_snapshot.get("execution_setup_check")):
        return (job.sync_intent == "OPTIONAL" and approved_job(job, connection)
                and job.test_import_confirmed_at and job.actions.filter(action="OPTIONAL_SEND_REQUESTED",
                    details__approval_sha256=job.invoice_snapshot.get("approval_sha256")).exists())
    profile = installed_optional_profile(connection)
    if not profile or not job or job.sync_intent != "OPTIONAL":
        return False
    digest = job.invoice_snapshot.get("approval_sha256")
    if not digest:
        return False
    if profile.get("job_id"):
        return profile["job_id"] == job.pk and profile.get("approval_sha256") == digest
    return bool(installed_optional_runtime(connection) and job.test_import_confirmed_at and job.actions.filter(
        action="OPTIONAL_SEND_REQUESTED", details__approval_sha256=digest,
    ).exists())


def installed_optional_runtime(connection):
    from .optional_execution_authority import runtime

    profile = installed_optional_profile(connection) or {}
    if profile.get("manual_execution") is not True or profile.get("job_id"):
        return runtime(connection)
    from .master_sync import active_actual_baseline

    baseline = active_actual_baseline()
    runtime = baseline.get("manual_customer_refresh") or {}
    context = operating_context(connection.company_id)
    if (not context.available or context.paused or context.mode != "TALLY"
            or context.provenance != baseline.get("workspace_revision")
            or context.dataset_id != connection.dataset_id
            or not all(runtime.get(key) for key in ("installation", "data_directory", "provider_version"))):
        return None
    return runtime


def installed_optional_uses_creation_date(connection, gst_profile=None):
    if gst_profile:
        return gst_profile.get("recurring_opt_in") is True
    profile = installed_optional_profile(connection) or {}
    return profile.get("manual_execution") is True and not profile.get("job_id")


def installed_optional_requests(connection, revision, *, contract):
    jobs = TallyInvoiceSyncJob.objects.filter(
        company_id=connection.company_id, connection=connection, workspace_revision=revision,
        invoice__dataset_id=connection.dataset_id, sync_intent="OPTIONAL", job_type="TEST_IMPORT",
        reconciliation_only=False, test_import_confirmed_at__isnull=False,
    ).filter(Q(request_source="MANUAL") | Q(request_source="AUTO", invoice_snapshot__has_key="operation_profile"))
    if contract not in {"2", "3"}:
        jobs = jobs.exclude(invoice_snapshot__has_key="operation_profile")
    if contract != "3":
        tracked = (
            Q(invoice_snapshot__has_key="bill_wise", invoice_snapshot__bill_wise=True)
            | Q(invoice_snapshot__installed_gst_item_invoice__has_key="bill_wise",
                invoice_snapshot__installed_gst_item_invoice__bill_wise=True)
        )
        jobs = jobs.exclude(tracked, invoice_snapshot__has_key="bill_allocation_policy",
                            invoice_snapshot__bill_allocation_policy="TALLY")
    return jobs


def queue_installed_optional_invoice(job, actor, *, automatic=False):
    from . import fleet
    from .master_sync import require_actual_database
    from .scheduling import active_request_administrator

    runtime = installed_optional_runtime(job.connection)
    if not runtime or not active_request_administrator(actor.pk, job.company_id):
        raise ValidationError({"invoice": ["optional_send_unavailable"]})
    if not runtime.get("controlled_review"):
        require_actual_database()
    state = fleet.state_for(job.connection)
    entry = state.installations.get(runtime["installation"], {}) if state else {}
    if not entry.get("secret") or entry.get("revoked") or not fleet.current_credential(state):
        raise ValidationError({"invoice": ["optional_connector_not_enrolled"]})
    if installed_optional_job(job, job.connection):
        return job
    expected_source = "AUTO" if automatic else "MANUAL"
    if (job.status != "VALIDATION_ONLY" or job.attempt_count or job.reconciliation_details
            or job.request_source != expected_source or job.test_import_confirmed_at
            or automatic and (not job.invoice_snapshot.get("operation_profile")
                or job.invoice_snapshot.get("import_policy") != "AUTO" or not job.connection.auto_invoice_sync_enabled)):
        raise ValidationError({"invoice": ["original_invoice_attempt_requires_review"]})
    fleet.prevent_new(job.connection)
    context = operating_context(job.company_id)
    readiness = _current_dispatch_approval(job.invoice, job.connection, context,
        review_bill_wise=uses_reviewed_bill_reference(job), fresh=not job.invoice_snapshot.get("operation_profile"))
    if readiness["approval_facts"] != job.invoice_snapshot.get("approval_facts"):
        raise ValidationError({"invoice": ["approved_snapshot_accounting_changed"]})
    TallyInvoiceSyncAction.objects.create(
        job=job, company_id=job.company_id, connection=job.connection, actor=actor,
        action="OPTIONAL_SEND_REQUESTED", previous_status=job.status, new_status="QUEUED",
        details={"approval_sha256": job.invoice_snapshot["approval_sha256"]},
    )
    job.status, job.test_import_confirmed_at = "QUEUED", timezone.now()
    job.save(update_fields=["status", "test_import_confirmed_at", "updated_at"])
    return job


def installed_gst_item_pilot(connection, config, *, party_ledger=None):
    profile = installed_optional_profile(connection) or {}
    proof = profile.get("gst_item_pilot")
    recurring = not isinstance(proof, dict) and bool(installed_optional_runtime(connection))
    proofs = profile.get("verified_gst_item_profiles", []) if recurring else [proof]
    from .master_sync import active_actual_baseline

    baseline = active_actual_baseline()
    context = operating_context(connection.company_id)
    if (not proofs or context.provenance != baseline.get("workspace_revision")
            or context.dataset_id != connection.dataset_id or context.paused or context.mode != "TALLY"
            or (config.get("invoice_representation"), config.get("invoice_tax_mode"), config.get("sync_intent")) != (
                "INVENTORY", "NORMAL_GST", "OPTIONAL",
            ) or config.get("optional_voucher_enabled") is not True or connection.auto_invoice_sync_enabled
            or config.get("invoice_approval_policy", "MANUAL") != "MANUAL"):
        return None
    matches = [
        item for item in proofs if isinstance(item, dict)
        and item.get("source_epoch") == baseline.get("epoch")
        and (config.get("voucher_type_id"), config.get("sales_ledger_id"), config.get("invoice_stock_catalog_id")) == (
            item.get("voucher_type_id"), item.get("sales_ledger_id"), item.get("stock_identity"),
        )
        and (not recurring or config.get("voucher_class", item.get("voucher_class")) == item.get("voucher_class"))
        and re.fullmatch(r"[a-f0-9]{64}", str(item.get("native_voucher_sha256", "")))
    ]
    if len(matches) == 1:
        if not recurring:
            return matches[0]
        selected = {**matches[0], "recurring_opt_in": True}
        if party_ledger and party_ledger.connection_id == connection.pk and party_ledger.company_id == connection.company_id:
            identity = master_record_id(party_ledger.external_id, connection.dataset_observed_guid)
            evidence = (profile.get("gst_party_bill_wise") or {}).get(identity)
            if identity and evidence is None:
                evidence = TallyInvoiceSyncJob.objects.filter(
                    Q(status="NEEDS_REVIEW", error_code="REHEARSAL_STOPPED") | SUPERSEDED_BEFORE_SEND,
                    company_id=connection.company_id, connection=connection, workspace_revision=context.provenance,
                    ledger=party_ledger, reconciliation_details__party_bill_wise__party_identity=identity,
                    reconciliation_details__party_bill_wise__source_epoch=baseline["epoch"],
                ).order_by("pk").values_list("reconciliation_details__party_bill_wise", flat=True).first()
            if (identity and isinstance(evidence, dict) and evidence.get("source_epoch") == baseline.get("epoch")
                    and type(evidence.get("bill_wise")) is bool
                    and re.fullmatch(r"[a-f0-9]{64}", str(evidence.get("provider_sha256", "")))):
                selected.update(bill_wise=evidence["bill_wise"], party_bill_wise_proof={
                    "party_identity": identity, **{key: evidence[key] for key in ("bill_wise", "source_epoch", "provider_sha256")},
                })
        return selected


@transaction.atomic
def approve_dispatch_invoice(invoice, actor=None, company=None, *, source="MANUAL"):
    brand_id = invoice.customer.company_id or (invoice.customer.agent.user.brand_id if invoice.customer.agent_id else None)
    with commercial_operation(brand_id) as context:
        return _approve_dispatch_invoice(invoice, actor, company, source, context)


def _approve_dispatch_invoice(invoice, actor, company, source, context):
    from apps.orders.models import DispatchInvoice, DispatchInvoiceAudit

    if source not in {"MANUAL", "AUTO"}:
        raise ValidationError({"source": "Select MANUAL or AUTO."})
    locked = DispatchInvoice.objects.select_for_update(of=("self",)).select_related(
        "dispatch_order", "customer__agent__user"
    ).get(pk=invoice.pk)
    if locked.review_status not in {"APPROVED", "AWAITING_REVIEW"}:
        raise ValidationError({"invoice": ["invoice_not_awaiting_review"]})
    if locked.dispatch_order.status != "DISPATCHED":
        raise ValidationError({"invoice": ["only_finalized_dispatches_can_be_approved"]})
    company = company or locked.customer.company or (
        locked.customer.agent.user.brand if locked.customer.agent_id else None
    )
    owner_id = locked.customer.company_id or (
        locked.customer.agent.user.brand_id if locked.customer.agent_id else None
    )
    if company is None or owner_id != company.pk:
        raise ValidationError({"invoice": ["invoice_belongs_to_another_company"]})
    if source == "MANUAL" and not (
        actor and actor.is_active and actor.role == "ADMIN" and (actor.brand_id == company.pk or actor.is_superuser)
    ):
        raise ValidationError({"invoice": ["invoice_approval_unauthorized"]})
    if not context.available or context.mode == "STANDALONE" or context.dataset_id != locked.dataset_id:
        raise ValidationError({"invoice": ["invoice_outside_tally_workspace"]})
    if locked.review_status == "APPROVED":
        return locked
    from .invoice_setup_verification import PREPARED

    if locked.audit_events.filter(action=PREPARED).exists():
        from .optional_execution_authority import (
            BUSINESS_APPROVED, business_approval, business_review_draft, ready,
        )
        from .scheduling import active_request_administrator

        connection = operational_connections(company.pk, context=context).select_for_update(of=("self",)).first()
        if (source != "MANUAL" or not connection or not active_request_administrator(actor.pk, context.brand_id)
                or invoice_operation_jobs(locked).exists()):
            raise ValidationError("Only a current administrator can approve this prepared invoice before sending.")
        row = business_review_draft(locked, connection, context)
        if not ready(locked, connection, context):
            if not business_approval(locked):
                DispatchInvoiceAudit.objects.create(invoice=locked, actor=actor, action=BUSINESS_APPROVED,
                    old_status="AWAITING_REVIEW", new_status="APPROVED", details={"candidate_sha256": row["sha256"]})
            return locked
        snapshot = _seal_prepared_invoice(locked, context, actor)
        if snapshot["import_policy"] == "AUTO":
            prepare_invoice_sync_job(locked, actor, source="AUTO")
        return locked
    connections = operational_connections(company.pk, context=context)
    # Automatic approval must leave physical dispatch free to commit if its accounting evidence is locked.
    ledger = TallyLedger.objects.select_for_update(of=("self",), nowait=source == "AUTO").select_related("connection").filter(
        company=company, connection__in=connections, connection__dataset_id=locked.dataset_id
    ).filter(Q(pk=locked.customer.tally_ledger_id) | Q(customer=locked.customer)).first()
    if ledger is None:
        raise ValidationError({"customer": "A confirmed customer-ledger mapping is required before approval."})
    connection = TallyCompanyConnection.objects.select_for_update(of=("self",), nowait=source == "AUTO").get(pk=ledger.connection_id)
    config = connection.accounting_config or {}
    policy = str(config.get("invoice_approval_policy") or "MANUAL").upper()
    if policy not in {"MANUAL", "AUTO"}:
        raise ValidationError({"invoice_approval_policy": "Select MANUAL or AUTO."})
    if source == "AUTO" and policy != "AUTO":
        raise ValidationError({"invoice": ["automatic_approval_not_configured"]})
    optional = _optional_invoice_policy(connection, config, invoice=locked)
    managed = locked.dataset_id is not None
    configured_intent = str(config.get("sync_intent") or ("OPTIONAL" if managed else "REGULAR")).upper()
    if configured_intent not in {"REGULAR", "OPTIONAL"}:
        raise ValidationError({"invoice": ["invalid_sync_intent"]})
    if managed and configured_intent != "OPTIONAL":
        raise ValidationError({"invoice": ["regular_sales_intent_rejected"]})
    if (source == "AUTO" or connection.auto_invoice_sync_enabled or config.get("optional_voucher_enabled")) and configured_intent == "OPTIONAL" and optional is None:
        raise ValidationError({"invoice": ["optional_voucher_policy_required"]})
    if source == "AUTO" and configured_intent != "OPTIONAL":
        raise ValidationError({"invoice": ["optional_voucher_policy_required"]})
    if managed:
        readiness = _current_dispatch_approval(locked, connection, context)
        locked.item_snapshot = readiness["frozen_items"]
        frozen = readiness["invoice_snapshot"]
        frozen.update(
            invoice_id=locked.pk, invoice_number=locked.invoice_number, original_order_id=locked.original_order_id,
            external_reference=new_optional_invoice_reference(), idempotency_key=f"dispatch-invoice:{locked.pk}",
            company_id=company.pk, dataset_id=locked.dataset_id, workspace=context.event_scope,
            approval_facts=readiness["approval_facts"], freshness=readiness["freshness"],
            accounting_config_audit_id=readiness["accounting_config_audit_id"],
        )
    else:
        mapped_items = freeze_invoice_stock_mappings(locked, connection)
        freeze_invoice_gst(locked, connection, ledger, mapped_items=mapped_items)
        readiness = invoice_readiness(locked, connection, ledger, mapped_items=mapped_items)
        if not readiness["ready"]:
            raise ValidationError({
                "invoice": [issue["code"] for issue in readiness["blocking"]],
                "details": readiness["blocking"],
            })
        frozen = _outbound_invoice_snapshot(locked, connection, ledger, mapped_items=mapped_items)
    if _snapshot_references_stale_masters(frozen, connection):
        raise ValidationError({"invoice": ["approved_snapshot_masters_missing"]})
    if configured_intent == "OPTIONAL":
        frozen["operation"] = "OPTIONAL_SALES"
        frozen["sync_intent"] = "OPTIONAL"
        frozen["voucher_state"] = "OPTIONAL_PENDING"
        frozen["optional_voucher"] = frozen["accounting_config"]["voucher_type"]
        frozen["bill_allocation_policy"] = "TALLY"
        frozen["bill_allocations"] = []
    else:
        frozen["sync_intent"] = "REGULAR"
        frozen["voucher_state"] = "UNKNOWN"
    frozen.update({
        "approval_source": source,
        "approval_policy": policy,
        "import_policy": "AUTO" if connection.auto_invoice_sync_enabled else "MANUAL",
        "workspace_revision": context.provenance,
    })
    previous = locked.review_status
    locked.review_status = "APPROVED"
    locked.approved_by = actor if source == "MANUAL" else None
    locked.approved_at = timezone.now()
    locked.tax = frozen["tax"]
    locked.total = frozen["total"]
    locked.gst_registration_type = frozen["customer_gst_registration_type"]
    locked.place_of_supply = frozen["place_of_supply"]
    locked.place_of_supply_code = frozen["place_of_supply_code"]
    locked.supply_classification, locked.gst_treatment, locked.intra_state, _ = classify_invoice_gst(frozen)
    frozen["approved_at"] = locked.approved_at.isoformat()
    frozen["approval_id"] = actor.pk if actor is not None and source == "MANUAL" else None
    if managed:
        frozen["approval_sha256"] = canonical_hash(frozen)
    locked.approved_tally_snapshot = frozen
    locked.save(update_fields=[
        "review_status", "approved_by", "approved_at", "tax", "total", "approved_tally_snapshot",
        "item_snapshot", "gst_registration_type", "place_of_supply", "place_of_supply_code",
        "supply_classification", "gst_treatment", "intra_state",
    ])
    DispatchInvoiceAudit.objects.create(
        invoice=locked,
        actor=actor if source == "MANUAL" else None,
        action="INVOICE_APPROVED",
        old_status=previous,
        new_status="APPROVED",
        details={
            "dispatch_order_id": locked.dispatch_order_id,
            "approval_source": source,
            "approval_policy": policy,
            "sync_intent": frozen["sync_intent"],
            "optional_voucher": frozen.get("optional_voucher", ""),
            "approval_sha256": frozen.get("approval_sha256"),
        },
    )
    if managed and connection.auto_invoice_sync_enabled:
        prepare_invoice_sync_job(locked, actor if source == "MANUAL" else None, source="AUTO", connection=connection)
    return locked


def _seal_prepared_invoice(invoice, context, actor):
    from apps.orders.models import DispatchInvoiceAudit
    from .optional_execution_authority import authorize_business_approval

    snapshot = authorize_business_approval(invoice, context, actor, "MANUAL")
    invoice.review_status = "APPROVED"
    invoice.approved_by = actor
    invoice.approved_at = timezone.now()
    invoice.approved_tally_snapshot = snapshot
    invoice.save(update_fields=["review_status", "approved_by", "approved_at", "approved_tally_snapshot"])
    DispatchInvoiceAudit.objects.create(invoice=invoice, actor=actor, action="INVOICE_APPROVED",
        old_status="AWAITING_REVIEW", new_status="APPROVED",
        details={"approval_sha256": snapshot["approval_sha256"],
                 **({"controlled_execution": snapshot["controlled_execution_review"]}
                    if "controlled_execution_review" in snapshot else {"execution_setup_check": snapshot["execution_setup_check"]})})
    return snapshot


@transaction.atomic
def prepare_invoice_sync_job(invoice, requested_by=None, *, source="MANUAL", connection=None, execute=False,
                             reviewed_draft=None):
    if source not in {"MANUAL", "AUTO"}:
        raise ValidationError({"source": "Select MANUAL or AUTO."})
    brand_id = invoice.customer.company_id or (invoice.customer.agent.user.brand_id if invoice.customer.agent_id else None)
    with commercial_operation(brand_id) as context:
        return _prepare_invoice_sync_job(invoice, requested_by, source, connection, context, execute=execute,
                                         reviewed_draft=reviewed_draft)


SUPERSEDED_BEFORE_SEND = Q(status="FAILED", error_code="SUPERSEDED_BEFORE_SEND")


def new_optional_invoice_reference():
    return "SF" + b32encode(token_bytes(10)).decode("ascii")


def dispatch_invoice_job_key(invoice_id, digest, *, replacement=False, retry_of=None):
    if retry_of is not None:
        return f"dispatch-invoice:{invoice_id}:retry:{retry_of}"
    return f"dispatch-invoice:{invoice_id}:{digest}" if replacement else f"dispatch-invoice:{invoice_id}"


def _bill_wise_correction(original, profile):
    """Only the bill reference representation may differ from the original approval."""
    old = original.get("installed_gst_item_invoice") or {}
    if (not old.get("recurring_opt_in") or not profile or old.get("bill_wise") is not False
            or profile.get("bill_wise") is not True or original["approval_facts"].get("installed_gst_item_invoice") != old):
        return None
    proof = profile.get("party_bill_wise_proof") or {}
    if (proof.get("party_identity") != original["approval_facts"]["ledger_guid"]
            or proof.get("source_epoch") != old["source_epoch"] or proof.get("bill_wise") is not True
            or not re.fullmatch(r"[a-f0-9]{64}", str(proof.get("provider_sha256", "")))
            or profile != {**old, "bill_wise": True, "party_bill_wise_proof": proof}):
        return None
    snapshot = {**original, "installed_gst_item_invoice": profile,
                "approval_facts": {**original["approval_facts"], "installed_gst_item_invoice": profile}}
    snapshot.pop("approval_sha256", None)
    return {**snapshot, "approval_sha256": canonical_hash(snapshot)}


def _reviewed_bill_wise_job(job):
    correction = job.invoice_snapshot.get("installed_gst_item_invoice")
    original = job.invoice.approved_tally_snapshot
    if _bill_wise_correction(original, correction) != job.invoice_snapshot:
        return False
    previous_id = job.actions.filter(
        company_id=job.company_id, connection_id=job.connection_id, action="OPTIONAL_BILL_WISE_REVIEWED",
        details__approval_sha256=job.invoice_snapshot["approval_sha256"],
        details__previous_approval_sha256=original["approval_sha256"],
    ).values_list("details__previous_job_id", flat=True).first()
    return previous_id is not None and TallyInvoiceSyncJob.objects.filter(
        SUPERSEDED_BEFORE_SEND, pk=previous_id, company_id=job.company_id, connection_id=job.connection_id,
        invoice_id=job.invoice_id, workspace_revision=job.workspace_revision, invoice_snapshot=original,
    ).exists()


def reviewed_optional_job(job):
    if _reviewed_bill_wise_job(job):
        return True
    snapshot = job.invoice_snapshot
    reference = snapshot.get("external_reference", "")
    if not re.fullmatch(r"SF[A-Z2-7]{16}", reference):
        return False
    action = job.actions.filter(
        company_id=job.company_id, connection_id=job.connection_id, action="OPTIONAL_REFERENCE_REISSUED",
        details__approval_sha256=snapshot.get("approval_sha256"),
    ).first()
    if not action:
        return False
    evidence = action.details.get("provider_evidence") or {}
    legacy_reference = f"stockflow-invoice-{job.invoice_id}"
    if (evidence.get("old_reference") != legacy_reference
            or action.details.get("observed_company_guid") != snapshot.get("tally_company_guid")
            or not re.fullmatch(r"[a-f0-9]{64}", str(evidence.get("provider_sha256", "")))):
        return False
    previous = TallyInvoiceSyncJob.objects.filter(
        SUPERSEDED_BEFORE_SEND, pk=action.details.get("previous_job_id"), company_id=job.company_id,
        connection_id=job.connection_id, invoice_id=job.invoice_id, workspace_revision=job.workspace_revision,
    ).first()
    if (not previous or previous.invoice_snapshot.get("approval_sha256") != action.details.get("previous_approval_sha256")
            or previous.invoice_snapshot.get("external_reference") != legacy_reference
            or not (previous.invoice_snapshot == job.invoice.approved_tally_snapshot or _reviewed_bill_wise_job(previous))):
        return False
    payload = {**previous.invoice_snapshot, "external_reference": reference}
    payload.pop("approval_sha256")
    return {**payload, "approval_sha256": canonical_hash(payload)} == snapshot


def uses_reviewed_bill_reference(job):
    return (reviewed_optional_job(job) and
            job.invoice_snapshot.get("installed_gst_item_invoice")
            != job.invoice.approved_tally_snapshot.get("installed_gst_item_invoice"))


def _prepare_invoice_sync_job(invoice, requested_by, source, connection, context, *, execute=False, reviewed_draft=None):
    from apps.orders.models import DispatchInvoice, DispatchInvoiceAudit

    locked = DispatchInvoice.objects.select_for_update(of=("self",)).get(pk=invoice.pk)
    if reviewed_draft is not None:
        from .invoice_setup_verification import stored_shipment_preparation

        draft = stored_shipment_preparation(locked)
        if (not execute or source != "MANUAL" or not draft.get("preparation_only")
                or canonical_hash(draft) != reviewed_draft):
            raise ValidationError("This invoice changed. Refresh it and review the amounts before syncing to Tally.")
    if locked.review_status != "APPROVED":
        from .optional_execution_authority import business_approval

        if not execute or source != "MANUAL" or locked.review_status != "AWAITING_REVIEW":
            return None
        if not requested_by or (reviewed_draft is None and not business_approval(locked)):
            return None
        _seal_prepared_invoice(locked, context, requested_by)
    snapshot = locked.approved_tally_snapshot or {}
    if (snapshot.get("sync_intent") != "OPTIONAL" or snapshot.get("operation") != "OPTIONAL_SALES"
        or not snapshot.get("optional_voucher")):
        raise ValidationError({"invoice": ["regular_sales_intent_rejected"]})
    if (context.legacy or not context.available or context.mode != "TALLY" or context.paused
        or locked.dataset_id != context.dataset_id or snapshot.get("company_id") != context.brand_id
        or snapshot.get("dataset_id") != context.dataset_id or snapshot.get("workspace") != context.event_scope
        or snapshot.get("workspace_revision") != context.provenance):
        raise ValidationError({"invoice": ["invoice_outside_tally_workspace"]})
    if source == "MANUAL" and not (
        requested_by and requested_by.is_active and requested_by.role == "ADMIN"
        and (requested_by.brand_id == context.brand_id or requested_by.is_superuser)
    ):
        raise ValidationError({"invoice": ["invoice_preparation_unauthorized"]})
    if connection is not None and connection.pk != snapshot.get("connection_id"):
        raise ValidationError({"invoice": ["invoice_connection_changed"]})
    connection = operational_connections(context.brand_id, context=context).select_for_update(of=("self",)).filter(
        pk=snapshot.get("connection_id"),
    ).first()
    if connection is None or snapshot.get("tally_company_guid") != verified_company_guid(connection):
        raise ValidationError({"invoice": ["invoice_connection_changed"]})
    if source == "AUTO" and (not connection.auto_invoice_sync_enabled or snapshot.get("import_policy") != "AUTO"):
        return None
    if _optional_invoice_policy(connection, invoice=locked) is None:
        raise ValidationError({"invoice": ["optional_policy_missing"]})
    digest = snapshot.get("approval_sha256")
    if (not digest or digest != canonical_hash({k: v for k, v in snapshot.items() if k != "approval_sha256"})
        or not DispatchInvoiceAudit.objects.filter(
            invoice=locked, action="INVOICE_APPROVED", details__approval_sha256=digest,
        ).exists()):
        raise ValidationError({"invoice": ["approved_snapshot_identity_invalid"]})
    related = invoice_operation_jobs(locked).select_for_update(of=("self",))
    existing = list(related.exclude(SUPERSEDED_BEFORE_SEND, company_id=context.brand_id,
                                    workspace_revision=context.provenance, connection=connection,
                                    invoice=locked).order_by("pk")[:2])
    if existing:
        job = existing[0]
        if (len(existing) == 1 and job.company_id == context.brand_id and job.connection_id == connection.pk
            and job.workspace_revision == context.provenance and job.sync_intent == "OPTIONAL"
            and (job.invoice_snapshot == snapshot or source == "MANUAL" and reviewed_optional_job(job))):
            if execute and source == "MANUAL" and can_retry_unsent_live_invoice(job):
                return _replace_unsent_live_invoice(job, locked, context, connection, requested_by)
            return job
        raise ValidationError({"invoice": ["earlier_invoice_job_requires_review"]})
    readiness = _current_dispatch_approval(locked, connection, context, fresh=not snapshot.get("operation_profile"))
    if readiness["approval_facts"] != snapshot.get("approval_facts"):
        raise ValidationError({"invoice": ["approved_snapshot_accounting_changed"]})
    job = _create_optional_sync_job(locked, context, connection, snapshot, requested_by, source)
    if source == "AUTO" and snapshot.get("operation_profile"):
        return queue_installed_optional_invoice(job, requested_by, automatic=True)
    return job


def _create_optional_sync_job(invoice, context, connection, snapshot, requested_by, source, *, replacement=False,
                              retry_of=None):
    digest = snapshot["approval_sha256"]
    job = TallyInvoiceSyncJob.objects.create(
        company_id=context.brand_id, connection=connection, workspace_revision=context.provenance,
        order_id=invoice.dispatch_order_id, invoice=invoice, customer_id=invoice.customer_id,
        ledger_id=snapshot["ledger_id"], invoice_number=invoice.invoice_number,
        idempotency_key=dispatch_invoice_job_key(invoice.pk, digest, replacement=replacement, retry_of=retry_of),
        invoice_snapshot=snapshot,
        rule_snapshot=snapshot["rule_snapshot"], request_source=source, requested_by=requested_by,
        status="VALIDATION_ONLY", job_type="TEST_IMPORT", sync_intent="OPTIONAL",
        invoice_representation=snapshot["invoice_representation"], optional_voucher=snapshot["optional_voucher"],
    )
    TallyInvoiceSyncAction.objects.create(
        job=job, company_id=context.brand_id, connection=connection, actor=requested_by,
        action="AUTO_ENQUEUED" if source == "AUTO" else "SYNC_REQUESTED",
        new_status=job.status, details={"invoice_id": invoice.pk, "approval_sha256": digest},
    )
    return job


def _current_dispatch_approval(invoice, connection, context, *, review_bill_wise=False, fresh=True):
    from .dispatch_readiness import dispatch_accounting_readiness, dispatch_freshness_policy

    approved = invoice.approved_tally_snapshot or {}
    if approved.get("execution_setup_check"):
        from .optional_execution_authority import business_review_draft, live_setup

        row = business_review_draft(invoice, connection, context)
        if row["sha256"] != approved.get("candidate_sha256"):
            raise ValidationError("The original reviewed invoice changed.")
        if fresh:
            current = live_setup(invoice, connection, context, row, lock=True)
            if (not current or current.details["allocation"] != approved["stock_allocation"]
                    or approved.get("bill_allocation_policy") != "TALLY"
                    and current.details["bill_wise"] is not approved["bill_wise"]):
                raise ValidationError("The connector must confirm the current invoice and stock details before sending.")
        return {"invoice_snapshot": approved, "approval_facts": approved["approval_facts"]}
    if reviewed := approved.get("controlled_execution_review"):
        from .optional_execution_authority import decision

        current = decision(invoice, connection, context, fresh=fresh, lock=True, reviewed_id=reviewed)
        if (not current or current.pk != reviewed
                or approved.get("wire_sha256") != current.details.get("xml_sha256")):
            raise ValidationError("This Optional invoice no longer matches the exact execution approval.")
        return {"invoice_snapshot": approved, "approval_facts": approved["approval_facts"]}

    mapped = _dispatch_mapped_items(invoice, connection)
    if not mapped or any(not row["dispatch_evidence"].get("approval_facts") for row in mapped):
        raise ValidationError({"invoice": ["dispatch_evidence_missing"]})
    frozen = [row["dispatch_evidence"] for row in mapped]
    basis = frozen[0]
    fields = ("approval_facts", "grouped_lines", "tax_allocations", "subtotal", "total",
              "selected_sales_ledger", "selected_voucher_type", "selected_voucher_class")
    if any(any(row.get(key) != basis.get(key) for key in fields) for row in frozen):
        raise ValidationError({"invoice": ["dispatch_evidence_inconsistent"]})
    selected_sets = {row["order_item_id"]: row["quantity"] for row in invoice.item_snapshot}
    if len(selected_sets) != len(mapped) or invoice.discount or any(
        str(original.get(field)) != str(line.get(field))
        for original, line in zip(invoice.item_snapshot, mapped)
        for field in ("order_item_id", "quantity", "piece_count", "item_price", "discount", "tax")
    ):
        raise ValidationError({"invoice": ["dispatch_evidence_line_changed"]})
    readiness = dispatch_accounting_readiness(
        context, invoice.dispatch_order_id, selected_sets, freshness=dispatch_freshness_policy(context),
        dispatched_at=invoice.dispatched_at, invoice_created_at=invoice.created_at,
        sales_ledger_id=(basis.get("selected_sales_ledger") or {}).get("id"),
        voucher_type_id=(basis.get("selected_voucher_type") or {}).get("id"),
        voucher_class=basis.get("selected_voucher_class"),
        apply_sales_rules=bool(basis.get("sales_rule")),
        quantities_in_pieces=invoice.item_snapshot[0].get("quantity_is_pieces") is True,
    )
    if not readiness["ready"]:
        raise ValidationError({"invoice": [issue["code"] for issue in readiness["blocking"]],
                               "details": readiness["blocking"]})
    if review_bill_wise:
        correction = _bill_wise_correction(
            invoice.approved_tally_snapshot, readiness["approval_facts"].get("installed_gst_item_invoice"),
        )
        if correction is None or basis["approval_facts"] != invoice.approved_tally_snapshot["approval_facts"]:
            raise ValidationError({"invoice": ["The verified bill-wise evidence changed."]})
        basis = {**basis, "approval_facts": correction["approval_facts"]}
    if (readiness["connection_id"] != connection.pk or any(readiness.get(key) != basis.get(key) for key in fields)
        or readiness["invoice_snapshot"].get("sales_rule") != basis.get("sales_rule")
        or Decimal(readiness["subtotal"]) != invoice.subtotal or Decimal(readiness["total"]) != invoice.total):
        raise ValidationError({"invoice": ["dispatch_evidence_accounting_changed"]})
    readiness["frozen_items"] = mapped
    return readiness


def refresh_unapproved_dispatch_accounting(invoice, actor, context):
    """Revalidate an unsent draft under the current setup, preserving the shipment."""
    from apps.orders.models import DispatchInvoiceAudit
    from .dispatch_readiness import dispatch_accounting_readiness, dispatch_freshness_policy, verified_item_invoice_setups
    from .invoice_setup_verification import PREPARED

    if invoice.audit_events.filter(action=PREPARED).exists():
        from .optional_execution_authority import refresh_unsent_bill_policy

        return refresh_unsent_bill_policy(invoice, actor, context)

    if (invoice.review_status != "AWAITING_REVIEW" or invoice.approved_tally_snapshot or invoice.approved_at
            or invoice.dispatch_order.status != "DISPATCHED" or invoice.discount
            or invoice_operation_jobs(invoice).exists()):
        raise ValidationError("Only a dispatched invoice awaiting its first approval can use the current setup.")
    rows = _dispatch_evidence_rows(invoice)
    if not rows or not context.managed or context.mode != "TALLY" or invoice.dataset_id != context.dataset_id:
        raise ValidationError("The original dispatch evidence must belong to the current Tally workspace.")
    original = rows[0]["dispatch_evidence"]
    if not _invoice_requires_dispatch_evidence(invoice) or not original.get("approval_facts"):
        raise ValidationError("The original dispatch proof is required to update the invoice.")
    connection = operational_connections(context.brand_id, context=context).select_for_update(of=("self",)).filter(
        pk=original.get("connection_id"), company_id=context.brand_id, dataset_id=context.dataset_id,
    ).first()
    if connection is None or TallyVoucher.objects.filter(company_id=context.brand_id, connection=connection,
                                                         reference_number=f"stockflow-invoice-{invoice.pk}").exists():
        raise ValidationError("The original connection and an invoice with no Tally voucher are required.")
    try:
        _current_dispatch_approval(invoice, connection, context)
    except ValidationError as error:
        if error.detail.get("invoice") != ["dispatch_evidence_config_changed"]:
            raise
    else:
        return invoice

    config = connection.accounting_config or {}
    selections = {key: config.get(key) for key in ("sales_ledger_id", "voucher_type_id", "voucher_class")}
    presets = [preset for preset in verified_item_invoice_setups(context, connection)
               if all(config.get(key) == preset[key] for key in (
                   "invoice_representation", "sales_ledger_id", "voucher_type_id", "invoice_stock_catalog_id",
               ))]
    if not selections["voucher_class"] and len(presets) == 1:
        selections["voucher_class"] = presets[0]["voucher_class"]
    selected_sets = {row["order_item_id"]: row["quantity"] for row in rows}
    readiness = dispatch_accounting_readiness(
        context, invoice.dispatch_order_id, selected_sets, freshness=dispatch_freshness_policy(context),
        dispatched_at=invoice.dispatched_at, invoice_created_at=invoice.created_at,
        quantities_in_pieces=rows[0].get("quantity_is_pieces") is True, **selections,
    )
    if not readiness["ready"]:
        raise ValidationError({"invoice": [issue["message"] for issue in readiness["blocking"]]})
    party_fields = ("ledger_id", "ledger_guid", "company_guid")
    mapped = {line["order_item_id"]: line for line in readiness["lines"]}
    shipment_fields = ("quantity", "piece_count", "item_price", "discount", "tax", "line_total",
                       "item_name", "item_type", "size_group", "size")
    if (readiness["connection_id"] != connection.pk or len(rows) != len(mapped) or mapped.keys() != selected_sets.keys()
            or Decimal(readiness["subtotal"]) != invoice.subtotal
            or any(readiness["approval_facts"][key] != original["approval_facts"].get(key) for key in party_fields)
            or any(str(row.get(key)) != str(mapped[row["order_item_id"]].get(key)) for row in rows for key in shipment_fields)):
        raise ValidationError("The dispatched lines or the original customer ledger changed. Review the shipment before proceeding.")
    total = Decimal(readiness["total"])
    DispatchInvoiceAudit.objects.create(
        invoice=invoice, actor=actor, action="INVOICE_ACCOUNTING_REFRESHED",
        old_status=invoice.review_status, new_status=invoice.review_status,
        details={"previous_dispatch_items": rows, "previous_total": str(invoice.total), "total": str(total)},
    )
    invoice.item_snapshot = _attach_dispatch_evidence(rows, readiness)
    invoice.tax = total - invoice.subtotal
    invoice.total = total
    invoice.save(update_fields=["item_snapshot", "tax", "total"])
    return invoice


def stopped_before_optional_send(job, *, superseded=False):
    scope = job.reconciliation_details.get("synthetic_claim")
    report_digest = job.reconciliation_details.get("report_sha256")
    report = {"scope": scope, "status": "NEEDS_REVIEW"}
    if proof := job.reconciliation_details.get("party_bill_wise"):
        report["party_bill_wise"] = proof
    expected = ("FAILED", "SUPERSEDED_BEFORE_SEND") if superseded else ("NEEDS_REVIEW", "REHEARSAL_STOPPED")
    return ((job.status, job.error_code) == expected
            and job.attempt_count == 1 and not job.verified_at and not job.tally_voucher_identifier
            and not job.reconciliation_details.get("creation_receipt")
            and installed_optional_job(job, job.connection) and bool(scope)
            and report_digest == canonical_hash(report)
            and job.actions.filter(company_id=job.company_id, connection_id=job.connection_id,
                                   action="INVOICE_REVIEW", previous_status="CLAIMED", new_status="NEEDS_REVIEW",
                                   details__report_sha256=report_digest).exists())


def can_retry_unsent_live_invoice(job):
    return bool(job.invoice_id and job.invoice_snapshot.get("execution_setup_check")
                and job.invoice_snapshot == job.invoice.approved_tally_snapshot
                and stopped_before_optional_send(job) and installed_optional_runtime(job.connection))


def _replace_unsent_live_invoice(job, invoice, context, connection, actor):
    from .fleet import prevent_new

    prevent_new(connection)
    snapshot = invoice.approved_tally_snapshot
    if TallyVoucher.objects.filter(company_id=context.brand_id, connection__dataset_id=context.dataset_id,
                                  reference_number=snapshot["external_reference"]).exists():
        raise ValidationError("An existing Tally voucher requires reconciliation.")
    _current_dispatch_approval(invoice, connection, context, fresh=False)
    digest = snapshot["approval_sha256"]
    job.status, job.error_code = "FAILED", "SUPERSEDED_BEFORE_SEND"
    job.error_message = "The original attempt stopped before sending. A new attempt uses the same invoice reference."
    job.save(update_fields=["status", "error_code", "error_message", "updated_at"])
    replacement = _create_optional_sync_job(invoice, context, connection, snapshot, actor, "MANUAL", retry_of=job.pk)
    TallyInvoiceSyncAction.objects.create(
        job=replacement, company_id=context.brand_id, connection=connection, actor=actor,
        action="UNSENT_LIVE_INVOICE_RETRIED", new_status=replacement.status,
        details={"previous_job_id": job.pk, "approval_sha256": digest},
    )
    return replacement


def unsent_live_retry_parent(job):
    if not job.invoice_snapshot.get("execution_setup_check"):
        return None
    previous_id = job.actions.filter(company_id=job.company_id, connection_id=job.connection_id,
        action="UNSENT_LIVE_INVOICE_RETRIED", details__approval_sha256=job.invoice_snapshot.get("approval_sha256"),
    ).values_list("details__previous_job_id", flat=True).first()
    if not previous_id:
        return None
    previous = TallyInvoiceSyncJob.objects.filter(SUPERSEDED_BEFORE_SEND, pk=previous_id, pk__lt=job.pk,
        invoice_id=job.invoice_id, company_id=job.company_id, connection_id=job.connection_id,
        workspace_revision=job.workspace_revision, invoice_snapshot=job.invoice_snapshot).first()
    return previous.pk if previous and stopped_before_optional_send(previous, superseded=True) else None


def can_review_unsent_optional_bill_wise(job):
    if not job.invoice_id or not stopped_before_optional_send(job) or not installed_optional_runtime(job.connection):
        return False
    profile = installed_gst_item_pilot(job.connection, job.invoice_snapshot["accounting_config"], party_ledger=job.ledger)
    return _bill_wise_correction(job.invoice_snapshot, profile) is not None


def invoice_operation_jobs(invoice):
    return TallyInvoiceSyncJob.objects.filter(
        Q(invoice=invoice) | Q(invoice__isnull=True, order_id=invoice.dispatch_order_id),
    )


def review_unsent_optional_bill_wise(invoice, actor, context):
    from .fleet import prevent_new

    original = invoice.approved_tally_snapshot
    jobs = list(invoice_operation_jobs(invoice).exclude(
              SUPERSEDED_BEFORE_SEND, company_id=context.brand_id, workspace_revision=context.provenance,
              connection_id=original.get("connection_id"), invoice=invoice).select_for_update(of=("self",))[:2])
    if (len(jobs) == 1 and jobs[0].invoice_id == invoice.pk and jobs[0].company_id == context.brand_id
            and jobs[0].workspace_revision == context.provenance and reviewed_optional_job(jobs[0])):
        return invoice
    if invoice.review_status != "APPROVED" or len(jobs) != 1 or not stopped_before_optional_send(jobs[0]):
        raise ValidationError("Only a connector attempt that stopped before sending can be returned for review.")
    job = jobs[0]
    connection = operational_connections(context.brand_id, context=context).select_for_update(of=("self",)).filter(
        pk=job.connection_id,
    ).first()
    if (not connection or not installed_optional_runtime(connection)
            or job.company_id != context.brand_id or invoice.dataset_id != context.dataset_id
            or job.workspace_revision != context.provenance or job.invoice_snapshot != original
            or job.order_id != invoice.dispatch_order_id or job.customer_id != invoice.customer_id):
        raise ValidationError("The original workspace is required to review the bill reference.")
    prevent_new(connection)
    if TallyVoucher.objects.filter(
        company_id=context.brand_id, connection__dataset_id=context.dataset_id,
        reference_number=original["external_reference"],
    ).exists():
        raise ValidationError("An existing Tally voucher requires reconciliation.")
    readiness = _current_dispatch_approval(invoice, connection, context, review_bill_wise=True)
    updated = _bill_wise_correction(original, readiness["approval_facts"]["installed_gst_item_invoice"])
    job.status, job.error_code = "FAILED", "SUPERSEDED_BEFORE_SEND"
    job.error_message = "The connector stopped before sending. The bill reference was reviewed separately."
    job.save(update_fields=["status", "error_code", "error_message", "updated_at"])
    TallyInvoiceSyncAction.objects.create(
        job=job, company_id=context.brand_id, connection=connection, actor=actor,
        action="UNSENT_INVOICE_SUPERSEDED", previous_status="NEEDS_REVIEW", new_status=job.status,
        details={"approval_sha256": job.invoice_snapshot["approval_sha256"]},
    )
    prepared = _create_optional_sync_job(invoice, context, connection, updated, actor, "MANUAL", replacement=True)
    TallyInvoiceSyncAction.objects.create(
        job=prepared, company_id=context.brand_id, connection=connection, actor=actor,
        action="OPTIONAL_BILL_WISE_REVIEWED", new_status=prepared.status,
        details={"previous_job_id": job.pk, "previous_approval_sha256": original["approval_sha256"],
                 "approval_sha256": updated["approval_sha256"]},
    )
    return invoice


def _outbound_invoice_snapshot(invoice, connection, ledger, *, mapped_items=None, selected_sales_ledger=None,
                               selected_voucher_type=None, voucher_class=None, config_override=None):
    """Build the immutable, server-authoritative outbound invoice payload."""
    from .invoicing import group_invoice_items, applicable_tax_ledgers, money
    if invoice.approved_tally_snapshot:
        frozen = deepcopy(invoice.approved_tally_snapshot)
        if frozen.get("connection_id") != connection.pk:
            raise ValidationError("The approved invoice belongs to a different Tally connection.")
        if _snapshot_references_stale_masters(frozen, connection):
            frozen.setdefault("rule_diagnostics", []).append(diagnostic(
                "approved_snapshot_masters_missing",
                "The approved invoice references masters that are no longer imported.",
                "error",
                "Re-approve the invoice from fresh verified masters.",
                invoice_blocking=True,
            ))
        return frozen
    if selected_sales_ledger is None and invoice.pk and invoice.item_snapshot:
        selected_sales_ledger = _dispatch_master_selection(invoice, "selected_sales_ledger")
    if selected_voucher_type is None and invoice.pk:
        selected_voucher_type = _dispatch_master_selection(invoice, "selected_voucher_type")
    if voucher_class is None and invoice.pk:
        voucher_class = _dispatch_master_selection(invoice, "selected_voucher_class")
    items = mapped_items
    if items is None:
        items = resolve_invoice_stock_mappings(invoice, connection) if invoice.review_status != "APPROVED" else deepcopy(invoice.item_snapshot)
    rule_result = resolve_mapping_rules(SimpleNamespace(item_snapshot=items), connection)
    rule_diagnostics = rule_result.get("diagnostics", [])
    if settings.TALLY_RULE_ENGINE_ENABLED:
        for index, result in enumerate(rule_result.get("lines", [])):
            if index >= len(items):
                break
            values = result.get("snapshot", {}).get("resolved_values", {})
            if values.get("stock_master_id") and (
                mapped_items is None or items[index].get("stock_mapping_status") == "VERIFIED"
            ):
                if items[index].get("stock_mapping_status") == "VERIFIED" and items[index].get("verified_tally_stock_identity") != values.get("verified_tally_identity"):
                    rule_diagnostics.append(diagnostic(
                        "mapping_rule_ambiguous",
                        "The explicit stock mapping rule conflicts with the approved stock-master configuration.",
                        "error",
                        "Resolve the stock-master mapping conflict before approval.",
                        invoice_blocking=True,
                    ))
                if mapped_items is None:
                    items[index].update({
                        "stock_mapping_status": "VERIFIED",
                        "verified_tally_stock_identity": values["verified_tally_identity"],
                        "tally_stock_item_name": values["tally_stock_item_name"],
                        "hsn": values["hsn"],
                        "unit": values["unit"],
                        "stock_master_id": values["stock_master_id"],
                    })
            if values.get("sales_ledger_id"):
                items[index]["sales_ledger_id"] = values["sales_ledger_id"]
                items[index]["sales_ledger"] = values["sales_ledger_name"]
                if selected_sales_ledger and values["sales_ledger_id"] != selected_sales_ledger["id"]:
                    rule_diagnostics.append(diagnostic(
                        "dispatch_sales_ledger_rule_conflict",
                        "The selected Sales ledger conflicts with an accounting rule for this invoice line.",
                        "error", "Select the ledger required by the active rule.", invoice_blocking=True,
                    ))
            if values.get("inventory_group_id"):
                items[index]["inventory_group_id"] = values["inventory_group_id"]
                items[index]["inventory_group_name"] = values["inventory_group_name"]
    grouped_lines = group_invoice_items(items)
    config = deepcopy(config_override if config_override is not None else connection.accounting_config or {})
    if selected_sales_ledger:
        config.update(sales_ledger_id=selected_sales_ledger["id"], sales_ledger=selected_sales_ledger["name"])
    if selected_voucher_type:
        config = dispatch_voucher_config(connection, config, selected_voucher_type)
    if voucher_class:
        config["voucher_class"] = voucher_class
    config["invoice_representation"] = str(
        config.get("invoice_representation") or config.get("voucher_mode") or ""
    ).upper()
    config["sync_intent"] = str(config.get("sync_intent") or "REGULAR").upper()
    installed_evidence = installed_no_gst_accounting_evidence(connection, config)
    if installed_evidence:
        config["accounting_voucher_verified"] = True
    pilot = installed_gst_item_pilot(connection, config, party_ledger=ledger)
    if (not pilot or voucher_class != pilot["voucher_class"]
            or not pilot.get("recurring_opt_in") and invoice.dispatch_order_id != pilot["order_id"]):
        pilot = None
    if pilot and pilot.get("recurring_opt_in"):
        from .dispatch_readiness import verified_gst_class_tax_ledgers

        config["tax_ledgers"] = verified_gst_class_tax_ledgers(connection, config, pilot)
    date_evidence = pilot or installed_evidence
    if date_evidence and installed_optional_uses_creation_date(connection, pilot):
        invoice_date = timezone.localdate(
            invoice.created_at or invoice.dispatched_at, timezone.get_default_timezone(),
        ).isoformat()
    elif date_evidence:
        invoice_date = date_evidence["voucher_date"]
    else:
        invoice_date = timezone.localdate(invoice.dispatched_at).isoformat()
    supplier_registration = resolve_supplier_registration(connection, config)
    supplier_code = supplier_registration["state_code"] or config.get("supplier_state_code", "")
    customer_code = invoice.place_of_supply_code or invoice.customer.place_of_supply_code or invoice.customer.state_code
    treatment = invoice.gst_treatment or invoice.customer.gst_treatment
    tax_rule_snapshots = []
    if config.get("invoice_tax_mode") == "NO_GST_TEST":
        config["tax_ledgers"] = []
        tax_allocations = []
    elif settings.TALLY_RULE_ENGINE_ENABLED and config_override is None:
        tax_allocations, resolved_tax_ledgers, tax_rule_snapshots, tax_diagnostics = _resolve_invoice_tax_rules(
            connection, grouped_lines, supplier_code, customer_code, treatment
        )
        config["tax_ledgers"] = resolved_tax_ledgers
        rule_diagnostics.extend(tax_diagnostics)
    else:
        config["tax_ledgers"] = applicable_tax_ledgers(config, supplier_code, customer_code, treatment)
        tax_allocations = [
            {"ledger": str(t["ledger"]), "rate": str(t["rate"]),
             "amount": str(money((invoice.subtotal - invoice.discount) * Decimal(str(t["rate"])) / 100))}
            for t in config["tax_ledgers"] if t.get("ledger") and t.get("rate") is not None
        ] if invoice.review_status != "APPROVED" or invoice.tax else []
    tax = sum((Decimal(t["amount"]) for t in tax_allocations), Decimal(0))
    if invoice.review_status == "APPROVED":
        tax = invoice.tax
    total = invoice.subtotal - invoice.discount + tax
    rule_snapshot = {
        "source": "sales_rule" if config_override is not None else
                  "rule_engine" if settings.TALLY_RULE_ENGINE_ENABLED else "legacy_config",
        "mapping": rule_result.get("snapshot", {}),
        "mapping_lines": [r.get("snapshot", {}) for r in rule_result.get("lines", [])],
        "tax": tax_rule_snapshots,
        "diagnostics": rule_diagnostics,
        "version": 1,
    }
    rule_snapshot["snapshot_hash"] = _compute_snapshot_hash(rule_snapshot)
    if ledger is not None:
        customer_classification = customer_ledger_classification(ledger)
        if customer_classification == "invalid":
            rule_diagnostics.append(diagnostic(
                "customer_ledger_classification_invalid",
                f"Customer ledger '{ledger.name}' is not classified as a customer ledger.",
                "error",
                "Verify the customer ledger is under the Sundry Debtors group in Tally.",
                invoice_blocking=True,
            ))
        elif customer_classification == "unverified":
            rule_diagnostics.append(diagnostic(
                "customer_ledger_classification_unverified",
                f"Customer ledger '{ledger.name}' has no group hierarchy data.",
                severity="error",
                action="Re-import Tally ledgers so the customer ledger group is available.",
                invoice_blocking=True,
            ))
    return {
        "invoice_id": invoice.id,
        "invoice_number": invoice.invoice_number,
        "dispatch_order_id": invoice.dispatch_order_id,
        "original_order_id": invoice.original_order_id,
        "invoice_date": invoice_date,
        **({"installed_no_gst_accounting_evidence": installed_evidence} if installed_evidence else {}),
        **({"installed_gst_item_invoice": pilot} if pilot else {}),
        "approved_at": invoice.approved_at.isoformat() if invoice.approved_at else None,
        "approval_id": invoice.approved_by_id,
        "customer_id": invoice.customer_id,
        "customer_name": invoice.customer.name,
        "customer_gstin": invoice.customer.gst,
        "ledger_id": ledger.id if ledger else None,
        "ledger_name": ledger.name if ledger else "",
        "connection_id": connection.id,
        "grouped_lines": grouped_lines,
        "items": items,
        "subtotal": str(invoice.subtotal),
        "discount": str(invoice.discount),
        "tax": str(tax),
        "tax_allocations": tax_allocations,
        "rule_snapshot": rule_snapshot,
        "rule_diagnostics": rule_diagnostics,
        "tax_configuration_present": bool(config.get("tax_ledgers")),
        "total": str(total if invoice.review_status != "APPROVED" else invoice.total),
        "dispatched_at": invoice.dispatched_at.isoformat(),
        "external_reference": f"stockflow-invoice-{invoice.id}",
        "idempotency_key": f"dispatch-invoice:{invoice.id}",
        "invoice_representation": config.get("invoice_representation", ""),
        "sync_intent": config.get("sync_intent", "REGULAR"),
        "accounting_voucher_verified": bool(config.get("accounting_voucher_verified")),
        "tally_stock_deduction_allowed": bool(config.get("tally_stock_deduction_allowed")),
        "accounting_config": config,
        "invoice_tax_mode": str(config.get("invoice_tax_mode", "NORMAL_GST")).strip().upper(),
        "tally_company_name": connection.name or connection.external_id,
        "tally_company_identifier": connection.external_id,
        "tally_company_guid": verified_company_guid(connection),
        "customer_gst_registration_type": (
            invoice.gst_registration_type or invoice.customer.gst_registration_type
        ),
        "customer_pan": invoice.customer.pan,
        "customer_state": invoice.customer.state,
        "customer_state_code": invoice.customer.state_code,
        "customer_country": invoice.customer.country,
        "supplier_state": supplier_registration["state"] or (connection.accounting_config or {}).get("supplier_state", ""),
        "supplier_state_code": supplier_registration["state_code"] or (connection.accounting_config or {}).get("supplier_state_code", ""),
        "supplier_gstin": supplier_registration["gstin"] or (connection.accounting_config or {}).get("supplier_gstin", ""),
        "supply_classification": (
            invoice.supply_classification or invoice.customer.supply_classification
        ),
        "gst_treatment": invoice.gst_treatment or invoice.customer.gst_treatment,
        "place_of_supply": (
            invoice.place_of_supply
            or invoice.customer.place_of_supply
            or invoice.customer.state
        ),
        "place_of_supply_code": (
            invoice.place_of_supply_code
            or invoice.customer.place_of_supply_code
            or invoice.customer.state_code
        ),
    }


def invoice_validation_errors(snapshot):
    errors = []
    config = snapshot.get("accounting_config") or {}
    for field in ("voucher_type", "sales_ledger"):
        if not config.get(field):
            errors.append(field)
    representation = str(config.get("invoice_representation") or config.get("voucher_mode") or "").upper()
    if representation not in {"ACCOUNTING", "INVENTORY"}:
        errors.append("invoice_representation_missing")
    elif representation == "ACCOUNTING" and not config.get("accounting_voucher_verified"):
        errors.append("invoice_representation_unverified")
    if not snapshot.get("ledger_id"):
        errors.append("customer_ledger_mapping")
    lines = snapshot.get("grouped_lines") or []
    if not lines:
        errors.append("invoice_lines")
    invoice_tax_mode = str(
        snapshot.get("invoice_tax_mode")
        or config.get("invoice_tax_mode")
        or "NORMAL_GST"
    ).strip().upper()
    for line in lines:
        if line.get("mapping_conflict"):
            errors.append("price_group_stock_conflict")
        if Decimal(str(line.get("amount") or 0)) != (
            Decimal(str(line.get("rate") or 0)) * Decimal(str(line.get("quantity_pieces") or 0))
        ).quantize(Decimal("0.01")):
            errors.append("invoice_line_reconciliation")
        if Decimal(str(line.get("discount") or 0)) or Decimal(str(line.get("tax") or 0)):
            errors.append("unsupported_line_adjustments")
        if (line.get("stock_mapping_status") != "VERIFIED" or not line.get("verified_tally_stock_identity")
            or not line.get("hsn") or not line.get("unit")):
            errors.append("verified_stock_master_hsn_unit")
        if settings.TALLY_RULE_ENGINE_ENABLED and invoice_tax_mode == "NORMAL_GST" and line.get("gst_rate") in (None, ""):
            errors.append("gst_rate_missing")
        if settings.TALLY_RULE_ENGINE_ENABLED and invoice_tax_mode == "NORMAL_GST" and line.get("cess_rate") in (None, ""):
            errors.append("cess_rate_missing")
        if line.get("state_cess_rate") not in (None, "") and Decimal(str(line["state_cess_rate"])) != 0:
            errors.append("state_cess_unsupported")
        if Decimal(str(line.get("quantity_pieces") or 0)) <= 0 or Decimal(str(line.get("rate") or 0)) <= 0:
            errors.append("positive_quantity_rate")
    subtotal = sum((Decimal(str(line.get("amount") or 0)) for line in lines), Decimal(0))
    taxes = sum((Decimal(str(t.get("amount") or 0)) for t in snapshot.get("tax_allocations", [])), Decimal(0))
    discount = Decimal(str(snapshot.get("discount") or 0))
    if discount:
        errors.append("discount_allocation_required")
    if taxes != Decimal(str(snapshot.get("tax") or 0)):
        errors.append("explicit_tax_allocations")
    if subtotal != Decimal(str(snapshot.get("subtotal") or 0)):
        errors.append("invoice_subtotal_reconciliation")
    if subtotal - discount + taxes != Decimal(str(snapshot.get("total") or 0)):
        errors.append("invoice_total_reconciliation")
    if invoice_tax_mode == "NO_GST_TEST" and (snapshot.get("tax_allocations") or config.get("tax_ledgers")):
        errors.append("no_gst_test_tax_allocations")
    errors.extend(gst_classification_errors(snapshot))
    errors.extend(
        issue["code"] for issue in snapshot.get("rule_diagnostics", [])
        if issue.get("invoice_blocking")
    )
    return sorted(set(errors))


def sales_ledger_classification(ledger):
    """Classify an imported ledger using shared ancestry rules."""
    if ledger.is_customer or ledger.party_type == "CUSTOMER" or ledger.customer_id:
        return "invalid"
    classification = f"{ledger.group_path} {ledger.parent_group.name if ledger.parent_group else ''}".upper()
    if not classification.strip():
        return "unverified"
    if "SUNDRY DEBTORS" in classification:
        return "invalid"
    return "eligible" if any(word in classification for word in ("SALES", "INCOME")) else "invalid"


def tax_ledger_classification(ledger):
    if ledger.is_customer or ledger.party_type == "CUSTOMER" or ledger.customer_id:
        return False
    classification = f"{ledger.group_path} {ledger.parent_group.name if ledger.parent_group else ''}".upper()
    if "SUNDRY DEBTORS" in classification:
        return False
    return "DUTIES & TAXES" in classification or "DUTIES AND TAXES" in classification


def customer_ledger_classification(ledger):
    """Classify a ledger as a valid customer ledger (Sundry Debtors ancestry)."""
    if not (ledger.is_customer or ledger.party_type == "CUSTOMER" or ledger.customer_id):
        return "invalid"
    classification = f"{ledger.group_path} {ledger.parent_group.name if ledger.parent_group else ''}".upper()
    if not classification.strip():
        return "unverified"
    return "eligible" if "SUNDRY DEBTORS" in classification else "invalid"


def resolve_supplier_registration(connection, config):
    """Resolve the applicable supplier GSTIN from verified Tally registrations.

    A manually configured GSTIN keeps working as an explicit override. Otherwise
    the verified, active registration whose effective date has arrived is used;
    multiple matching GSTINs are reported as ambiguous rather than guessed.
    """
    config = config or {}
    configured_gstin = str(config.get("supplier_gstin") or "").strip().upper()
    configured_code = str(config.get("supplier_state_code") or "").strip()
    if configured_gstin:
        return {
            "gstin": configured_gstin,
            "state": str(config.get("supplier_state") or "").strip(),
            "state_code": configured_code.zfill(2) if configured_code else "",
            "source": "config",
            "candidates": [configured_gstin],
        }

    today = timezone.localdate()
    rows = TallyGstRegistration.objects.filter(
        connection=connection,
        company=connection.company,
        verified_at__isnull=False,
        is_active=True,
        gstin__gt="",
    ).filter(
        Q(effective_from__isnull=True) | Q(effective_from__lte=today)
    ).order_by("-effective_from", "-last_seen_at")

    latest = {}
    run = None
    from .master_sync import verified_masters_enabled

    if verified_masters_enabled(connection.pk):
        from .stock_mapping import current_master_run, seen_in_master_run, verified_master_baseline

        run = current_master_run(connection, operating_context(connection.company_id))
    for row in rows:
        if run and verified_master_baseline(run) and not seen_in_master_run(row, run):
            continue
        latest.setdefault(row.gstin, row)
    candidates = list(latest.values())
    if not candidates:
        return {"gstin": "", "state": "", "state_code": configured_code, "source": "none", "candidates": []}

    if configured_code:
        preferred = [row for row in candidates if row.gstin[:2] == configured_code.zfill(2)]
        if len(preferred) == 1:
            candidates = preferred
    if len(candidates) != 1:
        return {
            "gstin": "",
            "state": "",
            "state_code": configured_code,
            "source": "ambiguous",
            "candidates": sorted(row.gstin for row in candidates),
        }

    row = candidates[0]
    return {
        "gstin": row.gstin,
        "state": row.state,
        "state_code": row.gstin[:2],
        "source": "tally",
        "candidates": [row.gstin],
    }


def voucher_numbering_issue(connection, config):
    voucher_type_id = (config or {}).get("voucher_type_id")
    voucher_name = str((config or {}).get("voucher_type") or "").strip()
    matches = TallyVoucherType.objects.filter(connection=connection)
    if voucher_type_id:
        matches = matches.filter(pk=voucher_type_id)
    else:
        matches = matches.filter(name=voucher_name)
    if matches.count() != 1:
        return "voucher_numbering_unverified"
    voucher = matches.first()
    if voucher is None:
        return "voucher_numbering_unverified"
    numbering = str(voucher.numbering_method or "").strip().lower()
    if numbering in ("", "default", "none", "not found", "not applicable", "unknown"):
        return "voucher_numbering_unverified"
    return None if "automatic" in numbering else "voucher_numbering_invalid"


def first_gst_rate_conflict(rows):
    grouped = defaultdict(list)
    for rate in rows:
        key = (rate.stock_master_id, rate.stock_group_id, rate.component, rate.source_priority)
        for previous in grouped[key]:
            if (previous.rate != rate.rate
                    and (previous.effective_from or date.min) <= (rate.effective_to or date.max)
                    and (rate.effective_from or date.min) <= (previous.effective_to or date.max)
                    and not any(getattr(previous, field) and getattr(rate, field)
                                and getattr(previous, field) != getattr(rate, field)
                                for field in ("supply_classification", "place_of_supply_code"))):
                return previous, rate
        grouped[key].append(rate)
    return None


def accounting_config_readiness(connection, config, *, for_setup=False):
    """Return structured readiness checklist for accounting configuration.

    Returns dict with:
      - ready: bool
      - issues: list of {code, message, severity, action}
    """
    from . import gst
    from .models import TallyVoucherType, TallyLedger, TallyGstRate, TallyStockDeductionAuthorization
    from .restored_invoice_setup import reference_for_setup

    issues = []
    config = config or {}
    pilot = installed_gst_item_pilot(connection, config)
    optional_setup = for_setup and installed_optional_profile(connection)
    setup_reference = reference_for_setup(connection, config) if optional_setup else None
    selected_catalog_item = setup_reference["stock_item"] if setup_reference else None

    invoice_tax_mode = str(config.get("invoice_tax_mode") or "NORMAL_GST").strip().upper()
    if invoice_tax_mode not in {"NORMAL_GST", "NO_GST_TEST"}:
        invoice_tax_mode = "NORMAL_GST"

    def add(
        code,
        message,
        severity="error",
        action="Review accounting configuration.",
        invoice_blocking=None,
    ):
        issues.append(diagnostic(code, message, severity, action, invoice_blocking))

    reference_only = setup_reference and not pilot
    if reference_only:
        runtime_ready = bool(installed_optional_runtime(connection))
        add("connector_invoice_execution_held",
            "Sending is held until the invoice date and stock effect are verified." if runtime_ready
            else "Sending to Tally is unavailable with this read-only connector.",
            action="Verify GST evidence for the invoice date and approve the Optional invoice stock-effect check." if runtime_ready
            else "Sending requires a write-enabled enrollment, GST evidence for the invoice date and stock-effect approval.")

    identity_matches = verified_company_identity_matches(connection)
    if not identity_matches and not connection.verified_company_identifier:
        add(
            "company_identity_not_verified",
            "Tally company identity has not been verified.",
            action="Verify the connected Tally company before using this configuration.",
        )
    elif not identity_matches:
        add(
            "company_identity_mismatch",
            "The verified Tally company identity does not match this connection.",
            action="Re-sync and verify the Tally company identity.",
        )

    # Check the candidate configuration, not the previously saved mode.
    if invoice_tax_mode == "NO_GST_TEST" and not no_gst_invoice_test_allowed(connection):
        add("invoice_tax_mode", "No-GST invoices require a verified test company or an approved isolated test workspace.")

    voucher_type = str(config.get("voucher_type") or "").strip()
    voucher_type_id = config.get("voucher_type_id")
    sales_ledger = str(config.get("sales_ledger") or "").strip()
    sales_ledger_id = config.get("sales_ledger_id")
    representation = str(config.get("invoice_representation") or config.get("voucher_mode") or "").upper()
    voucher_mode = representation
    needs_inventory_capability = not (invoice_tax_mode == "NO_GST_TEST" and representation == "ACCOUNTING")
    unit = str(config.get("unit") or "").strip()
    supplier_state = str(config.get("supplier_state") or "").strip()
    supplier_state_code = str(config.get("supplier_state_code") or "").strip()
    supplier_gstin = str(config.get("supplier_gstin") or "").strip().upper()
    resolved_supplier = resolve_supplier_registration(connection, config)
    supplier_state = resolved_supplier["state"] or supplier_state
    supplier_state_code = resolved_supplier["state_code"] or supplier_state_code
    supplier_gstin = resolved_supplier["gstin"] or supplier_gstin

    voucher = None
    voucher_matches = TallyVoucherType.objects.filter(connection=connection, company=connection.company)
    if voucher_type_id:
        voucher_matches = voucher_matches.filter(pk=voucher_type_id)
    elif voucher_type:
        voucher_matches = voucher_matches.filter(name=voucher_type)
    else:
        voucher_matches = voucher_matches.none()
    voucher = None
    if not voucher_type and not voucher_type_id:
        add("voucher_type_missing", "Voucher type is required.", action="Select a voucher type from imported Tally masters.")
    else:
        voucher = voucher_matches.first() if voucher_matches.count() == 1 else None
        if voucher is None:
            add(
                "voucher_type_not_imported" if not voucher_matches.exists() else "voucher_type_ambiguous",
                f"Voucher type '{voucher_type or voucher_type_id}' was not uniquely found in imported Tally masters.",
                action="Sync Tally masters and select an imported voucher type.",
            )

    if voucher is not None:
        if needs_inventory_capability and voucher.is_inventory_voucher is None and not (pilot or setup_reference):
            add(
                "voucher_inventory_capability_unverified",
                f"Tally did not report whether voucher type '{voucher_type}' is an inventory voucher.",
                severity="error",
                action="Confirm the voucher type is inventory-capable in Tally.",
                invoice_blocking=True,
            )
        elif needs_inventory_capability and voucher.is_inventory_voucher is False:
            add(
                "voucher_type_not_inventory",
                f"Voucher type '{voucher_type}' is not marked as an inventory voucher in Tally.",
                action="Choose an inventory-capable Sales voucher type from imported Tally masters.",
            )
        numbering_issue = voucher_numbering_issue(connection, config)
        if numbering_issue == "voucher_numbering_unverified":
            add(
                "voucher_numbering_unverified",
                f"Voucher type '{voucher_type}' reports '{voucher.numbering_method or 'unknown'}'; this does not establish its actual numbering mode.",
                severity="warning",
                action="Confirm the current voucher type's Automatic numbering in TallyPrime. XML None/Default is inconclusive; a past voucher number does not prove current settings.",
                invoice_blocking=True,
            )
        elif numbering_issue == "voucher_numbering_invalid":
            add(
                "voucher_numbering_invalid",
                f"Voucher type '{voucher_type}' uses numbering method '{voucher.numbering_method}', not automatic numbering.",
                action="Select a voucher type configured for automatic invoice numbering.",
            )

    if config.get("optional_voucher_enabled") is True:
        optional_type_id = config.get("optional_voucher_type_id")
        optional_type = TallyVoucherType.objects.filter(
            pk=optional_type_id, company=connection.company, connection=connection
        ).first() if optional_type_id else None
        same_setup_type = for_setup and optional_type is not None and voucher is not None and optional_type.pk == voucher.pk
        if optional_type is None:
            add("optional_voucher_policy_violation", "Optional voucher policy does not reference an imported voucher type.", action="Select an imported voucher type ID.")
        elif needs_inventory_capability and not same_setup_type and optional_type.is_inventory_voucher is None and not (pilot or setup_reference):
            add("optional_capability_unverified", "Optional voucher inventory capability is unverified.", action="Verify the voucher type in the local Tally test company.")
        elif needs_inventory_capability and not same_setup_type and optional_type.is_inventory_voucher is False:
            add("optional_capability_unverified", "Optional voucher type is not inventory-capable.", action="Select a verified inventory-capable voucher type.")
        numbering = str(optional_type.numbering_method or "").strip().lower() if optional_type else ""
        if optional_type and numbering in ("", "default", "none", "not found", "not applicable") and not config.get("optional_voucher_numbering_verified"):
            add("optional_finalization_unverified", "Optional voucher numbering mode is unverified.", action="Verify numbering behavior in TallyPrime before Optional imports.")
        elif optional_type and numbering not in ("", "default", "none", "not found", "not applicable") and "automatic" not in numbering:
            add("optional_finalization_unverified", "Optional voucher numbering is not automatic.", action="Select a voucher type with an approved numbering mode.")

    if not representation:
        add("invoice_representation_missing", "Invoice representation must be explicitly selected.", action="Choose Accounting Invoice or Inventory Invoice after verification.")
    elif representation == "ACCOUNTING":
        if not config.get("accounting_voucher_verified") and not installed_no_gst_accounting_evidence(connection, config, voucher=voucher):
            add("invoice_representation_unverified", "Accounting Invoice representation has not been validated for this Tally company.", action="Keep invoice approval blocked until its line/tax representation is verified in the test company.")
    elif representation == "INVENTORY":
        auth = TallyStockDeductionAuthorization.objects.filter(
            company=connection.company, connection=connection
        ).first()
        if not (setup_reference or config.get("tally_stock_deduction_allowed") is True
                or (auth and auth.is_authorized)):
            add("tally_stock_deduction_not_allowed",
                "Stock-effect approval is required before sending an Optional GST Item Invoice." if pilot else
                "An Item Invoice can deduct stock in Tally and requires explicit administrator approval.",
                action="Enable 'Allow Optional GST stock-effect testing' in Invoice Setup. The connector compares closing stock before and after sending." if pilot else
                "Enable 'Allow Tally stock deduction' in Invoice Setup after confirming the test company accepts negative stock.",
                invoice_blocking=True,
            )
    elif representation != "INVENTORY":
        add("invoice_mode_mismatch", f"Unsupported invoice representation '{representation}'.", action="Select an explicitly supported representation.")
    if config.get("party_ledger_required", True) is not True:
        add("party_ledger_required", "Invoice configuration must require a customer ledger.", action="Enable the customer ledger requirement.")

    ledger = None
    sales_matches = TallyLedger.objects.filter(connection=connection, company=connection.company)
    if sales_ledger_id:
        sales_matches = sales_matches.filter(pk=sales_ledger_id)
    elif sales_ledger:
        sales_matches = sales_matches.filter(name=sales_ledger)
    else:
        sales_matches = sales_matches.none()
    if not sales_ledger and not sales_ledger_id:
        if for_setup and installed_optional_profile(connection):
            add("sales_ledger_at_dispatch", "Select the customer's Sales ledger during dispatch.", severity="info",
                action="You can also save a default Sales ledger in this draft.", invoice_blocking=False)
        else:
            add("sales_ledger_missing", "Sales ledger is required.", action="Select a sales ledger from imported Tally ledgers.")
    else:
        ledger = sales_matches.select_related("parent_group").first() if sales_matches.count() == 1 else None
        if ledger is None:
            add(
                "sales_ledger_not_imported" if not sales_matches.exists() else "sales_ledger_ambiguous",
                f"Sales ledger '{sales_ledger or sales_ledger_id}' was not uniquely found in imported Tally ledgers.",
                action="Sync Tally ledgers and select an imported ledger.",
            )

    if ledger is not None:
        classification = sales_ledger_classification(ledger)
        if classification == "unverified":
            add(
                "sales_ledger_classification_unverified",
                f"Sales ledger '{sales_ledger}' has no imported ledger group classification.",
                severity="warning",
                action="Re-import Tally ledgers so the ledger group is available.",
            )
        elif classification == "invalid":
            add(
                "sales_ledger_classification_invalid",
                f"Ledger '{sales_ledger}' is a customer ledger or is not under a Sales or income ledger group.",
                action="Select a sales ledger classified under Sales accounts.",
            )

    shared_id = config.get("invoice_stock_master_id")
    if shared_id:
        shared_master = TallyStockMaster.objects.filter(
            connection=connection, pk=shared_id
        ).first()
        if shared_master is None:
            add(
                "invoice_stock_master_missing",
                "The selected invoice stock item no longer exists in imported masters.",
                action="Re-import masters and select the invoice stock item again.",
            )
        else:
            missing = []
            if not shared_master.hsn:
                missing.append("HSN/SAC")
            if not shared_master.unit:
                missing.append("base unit")
            if missing:
                add(
                    "invoice_stock_master_incomplete",
                    f"Saving is allowed, but invoices are blocked: '{shared_master.name}' has no {' and '.join(missing)} in imported Tally data.",
                    action=f"Enter {' and '.join(missing)} for '{shared_master.name}' in TallyPrime, then re-import stock masters.",
                )
    if voucher_mode == "INVENTORY" and not unit:
        add("default_unit_missing", "A default inventory unit is required.", action="Set the default Tally inventory unit.")

    masters = TallyStockMaster.objects.filter(connection=connection)
    master_total = masters.count()
    if master_total == 0 and not setup_reference:
        from .master_sync import CATALOG_PROFILES, _rows, active_actual_baseline

        scope = active_actual_baseline()
        from .prepared_sync import active_test_scope

        context = operating_context(connection.company_id)
        restored = active_test_scope(context)
        if not scope and restored:
            scope = {**restored, "workspace_revision": context.provenance}
        descriptive_catalog = (scope.get("connection") == connection.pk and scope.get("profile") in CATALOG_PROFILES
            and _rows(connection.pk, scope.get("workspace_revision")).filter(
                component="stock_masters", source__version__in=CATALOG_PROFILES, recovery_reason="",
            ).exists())
        if descriptive_catalog and optional_setup and config.get("optional_voucher_enabled"):
            from .dispatch_readiness import (
                _catalog_stock_proof, _partial_dispatch_checkpoints, dispatch_evidence_status, dispatch_freshness_policy,
            )

            context = operating_context(connection.company_id)
            contract = pilot or installed_no_gst_accounting_evidence(connection, config, voucher=voucher)
            proof = _catalog_stock_proof(context, connection, _partial_dispatch_checkpoints(
                connection, context, components=("stock_masters",),
            ), config=config) if contract else None
            if proof:
                policy = dispatch_freshness_policy(context) or {}
                if dispatch_evidence_status(proof["observed_at"], policy.get("stock_master"), timezone.now()) == "fresh":
                    selected_catalog_item = {
                        "external_id": proof["identity"], "name": proof["name"], "unit": proof["unit"],
                    }
                    if not installed_optional_uses_creation_date(connection, pilot):
                        selected_catalog_item["voucher_date"] = contract["voucher_date"]
                else:
                    add("invoice_stock_evidence_stale", "The selected invoice item needs fresh verification.",
                        action="Refresh the approved stock item evidence before sending Optional invoices.")
            else:
                add("invoice_stock_item_unverified", "The selected item needs verification for this invoice setup.",
                    action="Select the stock item and voucher type verified for the chosen invoice format.")
        else:
            add(
                "stock_masters_not_imported",
                "The imported stock catalog is available for browsing. Invoice stock verification is pending."
                if descriptive_catalog else "No Tally stock masters have been imported for this connection.",
                severity="warning",
                action="Verify stock tax evidence and accounting mappings before inventory invoice sync."
                if descriptive_catalog else "Run a stock master sync before inventory invoice sync.",
            )
    elif master_total:
        verified_ids = TallyStockMasterConfiguration.objects.filter(
            connection=connection, is_active=True, mapping_status="VERIFIED",
        ).values_list("verified_stock_master_id", flat=True)
        unmapped = masters.exclude(pk__in=[i for i in verified_ids if i]).count()
        if unmapped:
            add(
                "stock_mapping_coverage",
                f"{unmapped} of {master_total} imported Tally stock masters have no verified mapping.",
                severity="warning",
                action="Verify stock master mappings before syncing inventory invoices.",
            )
        hsn_missing = masters.filter(hsn="").count()
        if hsn_missing:
            add(
                "stock_item_hsn_missing",
                f"{hsn_missing} imported Tally stock masters have no HSN/SAC code.",
                severity="warning",
                action="Enter HSN codes in Tally and re-import stock masters.",
            )
        unit_missing = masters.filter(unit="").count()
        if unit_missing:
            add(
                "stock_item_unit_missing",
                f"{unit_missing} imported Tally stock masters have no base unit.",
                severity="warning",
                action="Fix base units in Tally and re-import stock masters.",
            )
        balance_unknown = masters.filter(closing_balance__isnull=True).count()
        if balance_unknown:
            add(
                "stock_balance_unknown",
                f"Tally did not report a closing balance for {balance_unknown} stock masters.",
                severity="info",
                action="Confirm opening/closing balances in Tally; not required for invoice sync.",
                invoice_blocking=False,
            )

    if invoice_tax_mode == "NORMAL_GST":
        if not supplier_state_code:
            add("supplier_state_code_missing", "Supplier GST state code is required for GST classification.", action="Set the supplier GST state in accounting configuration.")
        elif supplier_state_code.zfill(2) not in gst.INDIAN_STATES:
            add("supplier_state_code_unknown", f"Supplier GST state code '{supplier_state_code}' is unknown.", action="Choose a valid Indian GST state/UT code.")
        if resolved_supplier["source"] == "ambiguous":
            add(
                "supplier_gstin_ambiguous",
                "Multiple active GST registrations apply: " + ", ".join(resolved_supplier["candidates"]) + ".",
                action="Select the supplier state or keep only the applicable GST registration active in Tally.",
            )
        elif not supplier_gstin:
            add("supplier_gstin_missing", "No verified supplier GST registration was imported from Tally.", action="Sync Tally masters so the company GST registration is imported; do not infer it.")
        else:
            _, supplier_gstin_errors = gst.validate_state_and_gstin(
                supplier_state, supplier_state_code, supplier_gstin
            )
            for error in supplier_gstin_errors:
                if error != "state_code_matches_gstin":
                    add(error, "Supplier GSTIN does not validate against the configured state.", action="Verify the supplier GST registration details.")

    # GST rate readiness: ensure rates can be determined from Tally GSTDETAILS.LIST
    # without inventing values. Fail closed if no rate source exists.
    # For NO_GST_TEST mode, GST rate extraction is not required.
    gst_rate_rows = TallyGstRate.objects.filter(
        company=connection.company, connection=connection, is_active=True
    )
    config_gst_rate = bool(config.get("gst_rate"))
    config_master_gst_rate = TallyStockMasterConfiguration.objects.filter(
        connection=connection, is_active=True, gst_rate__isnull=False
    ).exists()
    if invoice_tax_mode == "NORMAL_GST":
        if not gst_rate_rows.exists() and not config_gst_rate and not config_master_gst_rate and not (pilot or setup_reference):
            add(
                "gst_rate_not_extracted",
                "No GST rates have been extracted from Tally GSTDETAILS.LIST and no fallback GST rate is configured. GST rate cannot be determined for the invoice date.",
                severity="error",
                action="Sync stock items and stock groups from Tally so GST rates are extracted, or configure a GST rate in accounting configuration or stock master mapping. Do not assume a GST rate.",
                invoice_blocking=True,
            )
        elif first_gst_rate_conflict(gst_rate_rows):
            add(
                "gst_rate_conflict",
                "Conflicting GST rates exist for the same tax component with overlapping effective-date intervals. Rates must be reconciled before GST can be determined.",
                severity="error",
                action="Review and resolve conflicting GST rates in Tally or accounting configuration.",
                invoice_blocking=True,
            )

    if invoice_tax_mode == "NORMAL_GST" and settings.TALLY_RULE_ENGINE_ENABLED:
        active_tax_rules = TallyTaxLedgerRule.objects.filter(
            connection=connection, company=connection.company, is_active=True
        ).select_related("ledger")
        if not active_tax_rules.exists():
            add(
                "tax_ledger_rule_no_match",
                "No explicit tax-ledger rules are configured for this connection.",
                action="Create GST/Cess rules linked to imported ledger IDs.",
            )
        for rule in active_tax_rules:
            if rule.ledger_id is None:
                add("tax_ledger_rule_incomplete", f"Tax rule '{rule.rule_name}' has no imported ledger.")
            elif rule.ledger.connection_id != connection.pk or not tax_ledger_classification(rule.ledger):
                add("tax_ledger_classification_invalid", f"Tax rule '{rule.rule_name}' does not reference an eligible ledger in this connection.")
            if not rule.rate_thresholds:
                add("tax_ledger_rate_invalid", f"Tax rule '{rule.rule_name}' has no explicit rate range.")
    elif invoice_tax_mode == "NORMAL_GST":
        tax_ledgers = config.get("tax_ledgers") or []
        if not isinstance(tax_ledgers, list):
            add("tax_ledgers_invalid", "Tax ledger configuration must be a list.", action="Re-save the accounting configuration.")
            tax_ledgers = []
        if not tax_ledgers:
            add(
                "tax_ledgers_missing",
                "No tax ledgers are configured. This is allowed only for exempt, nil, or non-GST supplies.",
                severity="warning",
                action="Add imported tax ledgers when GST applies.",
            )
        seen_tax_ledgers = set()
        for tax in tax_ledgers:
            if not isinstance(tax, dict) or not tax.get("ledger_id"):
                add("tax_ledger_missing_name", "Every tax ledger must reference an imported ledger ID.", action="Select an imported GST ledger.")
                continue
            ledger_id = tax["ledger_id"]
            if ledger_id in seen_tax_ledgers:
                add("tax_ledger_duplicate", f"Tax ledger ID '{ledger_id}' is configured more than once.", action="Remove duplicate tax ledgers.")
            seen_tax_ledgers.add(ledger_id)
            imported_tax_ledger = TallyLedger.objects.filter(
                connection=connection, company=connection.company, pk=ledger_id
            ).select_related("parent_group").first()
            if imported_tax_ledger is None:
                add("tax_ledger_not_imported", f"Tax ledger ID '{ledger_id}' is not imported for this connection.")
            elif not tax_ledger_classification(imported_tax_ledger):
                add("tax_ledger_classification_invalid", f"Ledger ID '{ledger_id}' is not an eligible Duties & Taxes ledger.")
            kind = str(tax.get("kind") or "").upper()
            if kind not in {"CGST", "SGST", "UTGST", "UGST", "IGST", "CESS"}:
                add("tax_ledger_kind_invalid", f"Tax ledger ID '{ledger_id}' needs an explicit GST/Cess kind.")
            try:
                rate = Decimal(str(tax.get("rate") or 0))
                if not rate.is_finite() or rate < 0 or rate > 100:
                    add("tax_ledger_rate_invalid", f"Tax ledger ID '{ledger_id}' needs an explicit rate between 0 and 100.")
            except Exception:
                add("tax_ledger_rate_invalid", f"Tax ledger ID '{ledger_id}' has an invalid rate.")

    ready = not any(i["invoice_blocking"] for i in issues)
    result = {"ready": ready, "issues": issues}
    if optional_setup:
        result["optional_sales_setup"] = {
            "manual_send_configured": bool(not reference_only and installed_optional_runtime(connection)
                                           and config.get("optional_voucher_enabled")),
            "uses_invoice_creation_date": installed_optional_uses_creation_date(connection, pilot),
            "invoice_representation": representation,
            "invoice_tax_mode": invoice_tax_mode,
            "stock_item": selected_catalog_item,
            **({"test_reference": {"date": setup_reference["date"], "voucher_class": setup_reference["voucher_class"]}}
               if setup_reference else {}),
        }
    return result


def auto_configure_accounting(connection, actor=None):
    """Derive accounting configuration from imported Tally masters.

    Only unambiguous, verified choices are applied automatically; anything
    missing or ambiguous is returned as a review issue. Manual values are
    never overwritten. Tax rates are never invented here.
    """
    config = dict(connection.accounting_config or {})
    issues = []

    if not config.get("voucher_type_id") and not config.get("voucher_type"):
        candidates = list(TallyVoucherType.objects.filter(
            connection=connection, company=connection.company, is_inventory_voucher=True
        ).order_by("name"))
        if not candidates:
            issues.append({
                "code": "voucher_type_unavailable",
                "message": "No imported voucher type has verified inventory capability.",
                "severity": "error",
                "action": "Sync voucher types and verify inventory capability in TallyPrime.",
                "invoice_blocking": True,
            })
        else:
            issues.append({
                "code": "voucher_type_selection_required",
                "message": "Imported voucher types are candidates only; no voucher type was selected.",
                "severity": "error",
                "action": "Select the intended imported voucher type explicitly.",
                "invoice_blocking": True,
                "candidates": [{"id": c.id, "name": c.name} for c in candidates],
            })

    if not config.get("sales_ledger_id") and not config.get("sales_ledger"):
        eligible = [
            ledger
            for ledger in TallyLedger.objects.filter(connection=connection).select_related("parent_group")
            if sales_ledger_classification(ledger) == "eligible"
        ]
        if not eligible:
            issues.append({
                "code": "sales_ledger_unavailable",
                "message": "No ledger under a Sales/Income group found in imported Tally ledgers.",
                "severity": "error",
                "action": "Sync Tally ledgers or select the sales ledger manually.",
                "invoice_blocking": True,
            })
        elif len(eligible) == 1:
            issues.append({
                "code": "sales_ledger_selection_required",
                "message": f"Ledger '{eligible[0].name}' is eligible but the sales ledger is never chosen automatically.",
                "severity": "error",
                "action": "Select the sales ledger explicitly in accounting configuration.",
                "invoice_blocking": True,
                "candidates": [{"id": eligible[0].id, "name": eligible[0].name}],
            })
        else:
            issues.append({
                "code": "sales_ledger_ambiguous",
                "message": "Multiple sales ledgers exist under Sales/Income groups in Tally.",
                "severity": "error",
                "action": "Select which sales ledger StockFlow should use.",
                "invoice_blocking": True,
                "candidates": [{"id": ledger.id, "name": ledger.name} for ledger in eligible],
            })

    if not config.get("unit"):
        units = list(TallyUnitOfMeasure.objects.filter(connection=connection))
        if not units:
            issues.append({
                "code": "unit_unavailable",
                "message": "No units of measure found in imported Tally masters.",
                "severity": "error",
                "action": "Sync Tally masters or set the default unit manually.",
                "invoice_blocking": True,
            })
        else:
            issues.append({
                "code": "unit_selection_required",
                "message": "Imported units are candidates only; no default unit was selected.",
                "severity": "error",
                "action": "Select the default inventory unit explicitly.",
                "invoice_blocking": True,
                "candidates": [{"id": unit.id, "name": unit.name} for unit in units],
            })

    if not config.get("supplier_state_code"):
        issues.append({
            "code": "supplier_state_code_missing",
            "message": "Supplier GST state is not exposed by Tally master sync and must be set once.",
            "severity": "error",
            "action": "Set the supplier GST state in accounting configuration.",
            "invoice_blocking": True,
        })

    config.setdefault("party_ledger_required", True)
    config.setdefault("tax_ledgers", [])
    connection.accounting_config = config

    readiness = accounting_config_readiness(connection, config)
    remaining = [i for i in readiness["issues"] if i["invoice_blocking"]]
    issue_codes = {i["code"] for i in issues}
    all_issues = issues + [
        i for i in readiness["issues"] if i["code"] not in issue_codes
    ]
    if remaining:
        state = "INCOMPLETE" if not config.get("sales_ledger") or not config.get("voucher_type") else "NEEDS_REVIEW"
    else:
        state = "AUTO_CONFIGURED"
    connection.accounting_config_state = state
    connection.save(update_fields=["accounting_config", "accounting_config_state", "updated_at"])
    TallyManagementAudit.objects.create(
        company=connection.company,
        connection=connection,
        action="ACCOUNTING_AUTO_CONFIGURED",
        actor=actor,
        details={"config": config, "state": state, "issues": all_issues},
    )
    return {
        "config": config,
        "state": state,
        "ready": readiness["ready"],
        "issues": all_issues,
    }


def refresh_accounting_config_state(connection):
    """Invalidate verification when imported masters changed underneath the config."""
    if connection.accounting_config_state not in ("AUTO_CONFIGURED", "VERIFIED"):
        return connection.accounting_config_state
    config = connection.accounting_config or {}
    readiness = accounting_config_readiness(connection, config, for_setup=True)
    if not readiness["ready"]:
        connection.accounting_config_state = "STALE"
        connection.save(update_fields=["accounting_config_state", "updated_at"])
    return connection.accounting_config_state


def invoice_readiness(invoice, connection, ledger=None, *, mapped_items=None, include_snapshot=False,
                      selected_sales_ledger=None, selected_voucher_type=None, voucher_class=None, config_override=None):
    """Return structured readiness checklist for a specific invoice.

    Uses existing invoice validation plus accounting configuration readiness.
    Returns dict with:
      - ready: bool (no blocking errors)
      - blocking: list of {code, message, severity, action}
      - warnings: list of non-blocking {code, message, severity, action}
    """
    from . import gst
    snapshot = _outbound_invoice_snapshot(invoice, connection, ledger, mapped_items=mapped_items,
                                         selected_sales_ledger=selected_sales_ledger, selected_voucher_type=selected_voucher_type,
                                         voucher_class=voucher_class, config_override=config_override)
    errors = set(invoice_validation_errors(snapshot))
    config_issues = accounting_config_readiness(connection, snapshot["accounting_config"])["issues"]

    code_map = {
        "voucher_type": ("voucher_type_missing", "Voucher type is required in accounting config.", "error", "Configure accounting for this connection."),
        "sales_ledger": ("sales_ledger_missing", "Sales ledger is required in accounting config.", "error", "Configure accounting for this connection."),
        "inventory_voucher_mode": ("voucher_mode_not_inventory", "Voucher mode must be INVENTORY.", "error", "Set voucher mode to INVENTORY in accounting config."),
        "customer_ledger_mapping": ("customer_ledger_missing", "Customer is not linked to a Tally ledger.", "error", "Create or link a Tally ledger for this customer."),
        "invoice_lines": ("invoice_lines_missing", "Invoice has no lines.", "error", "Add items to the invoice."),
        "verified_stock_master_hsn_unit": ("stock_mapping_incomplete", "One or more lines lack verified stock master, HSN, or unit.", "error", "Verify stock master mappings for all lines."),
        "positive_quantity_rate": ("invalid_quantity_rate", "Quantity and rate must be positive.", "error", "Correct invoice line quantities and rates."),
        "state_cess_unsupported": ("state_cess_unsupported", "This invoice requires a State Cess allocation.", "error", "Use a qualified State Cess configuration before preparing or sending this invoice."),
        "discount_allocation_required": ("discount_not_allocated", "Discount requires explicit tax allocation.", "error", "Allocate discount across tax lines."),
        "explicit_tax_allocations": ("tax_allocations_mismatch", "Tax allocations do not match invoice tax total.", "error", "Review tax allocations."),
        "no_gst_test_tax_allocations": ("no_gst_test_tax_allocations", "A no-GST test invoice must have no tax allocations.", "error", "Review invoice tax mode."),
        "invoice_total_reconciliation": ("total_mismatch", "Invoice total does not reconcile with lines and taxes.", "error", "Verify line amounts and tax allocations."),
        "invoice_representation_missing": ("invoice_representation_missing", "Invoice representation is not explicitly selected.", "error", "Select a verified Accounting or Inventory representation."),
        "invoice_representation_unverified": ("invoice_representation_unverified", "Accounting Invoice output has not been verified in this Tally company.", "error", "Keep approval blocked until the representation is tested and read back."),
        "gst_rate_missing": ("gst_rate_missing", "An invoice line has no explicitly configured GST rate.", "error", "Set the rate in an approved item/tax mapping; no rate is inferred."),
        "cess_rate_missing": ("cess_rate_missing", "An invoice line has no explicit Cess applicability/rate.", "error", "Set Cess to 0 when not applicable, or configure its approved rate."),
        "gst_rate_invalid": ("gst_rate_invalid", "An invoice line has an invalid GST/Cess rate.", "error", "Correct the configured rate."),
        "supplier_gstin_missing": ("supplier_gstin_missing", "Supplier GSTIN is missing.", "error", "Verify the supplier registration details."),
        "gst_state_required": ("gst_state_missing", "Supplier or customer GST state is missing.", "error", "Set supplier state and customer place of supply."),
        "invalid_gst_treatment": ("gst_treatment_invalid", "Customer GST treatment is invalid.", "error", "Set a valid GST registration type for the customer."),
        "exempt_supply_with_tax_ledgers": ("exempt_supply_tax_ledgers", "Exempt/nil supply cannot have tax ledgers.", "error", "Remove tax ledgers for exempt supply."),
        "non_domestic_supply": ("non_domestic_supply", "Non-domestic supply not supported.", "error", "Only domestic supply is supported."),
        "intra_state_requires_cgsgsgst": ("intra_state_cgst_sgst", "Intra-state supply requires CGST/SGST ledgers.", "error", "Add CGST and SGST tax ledgers."),
        "igst_on_intra_state": ("igst_on_intra_state", "IGST not applicable for intra-state supply.", "error", "Use CGST/SGST for intra-state supply."),
        "inter_state_requires_igst": ("inter_state_igst", "Inter-state supply requires IGST ledger.", "error", "Add IGST tax ledger."),
        "cgstsgst_on_inter_state": ("cgst_sgst_on_inter_state", "CGST/SGST not applicable for inter-state supply.", "error", "Use IGST for inter-state supply."),
    }

    issues = []
    seen_codes = set()

    def add(code, message, severity, action, invoice_blocking=None):
        if code in seen_codes:
            return
        seen_codes.add(code)
        issues.append(diagnostic(code, message, severity, action, invoice_blocking))

    for issue in config_issues:
        add(
            issue["code"],
            issue["message"],
            issue["severity"],
            issue["action"],
            issue["invoice_blocking"],
        )

    for issue in snapshot.get("rule_diagnostics", []):
        add(
            issue["code"], issue["message"], issue["severity"], issue["action"],
            issue.get("invoice_blocking"),
        )

    for code in sorted(errors):
        if code in {"voucher_type", "sales_ledger", "inventory_voucher_mode"}:
            continue
        mapped = code_map.get(code, (code, code, "error", "Review configuration."))
        add(mapped[0], mapped[1], mapped[2], mapped[3])

    treatment = gst.normalize_gst_registration_type(
        snapshot.get("gst_treatment") or snapshot.get("customer_gst_registration_type")
    )
    if not snapshot.get("customer_gstin") and treatment == gst.TREATMENT_UNREGISTERED:
        add(
            "unregistered_customer_no_gstin",
            "Customer is unregistered and has no GSTIN. Applicable GST is still calculated from the supply.",
            "warning",
            "Confirm the customer registration and place of supply.",
        )

    blocking = [i for i in issues if i["invoice_blocking"]]
    warnings = [i for i in issues if not i["invoice_blocking"]]

    return {
        "ready": not blocking,
        "blocking": blocking,
        "warnings": warnings,
        "grouped_lines": snapshot["grouped_lines"],
        "ledger_name": snapshot["ledger_name"],
        "total": snapshot["total"],
        "tax_allocations": snapshot["tax_allocations"],
        "rule_snapshot": snapshot.get("rule_snapshot", {}),
        **({"snapshot": snapshot} if include_snapshot else {}),
    }


def _tax_ledger_names(config):
    return [
        str(t.get("kind") or "").strip().upper()
        for t in (config or {}).get("tax_ledgers", [])
    ]


def classify_invoice_gst(snapshot):
    """Return (classification, treatment, intra_state, errors).

    Blocks approval when the supply classification cannot be determined
    safely: missing supplier/customer state, unknown GST registration type,
    or tax-ledger mix that cannot be reconciled with the supply.
    """
    config = snapshot.get("accounting_config") or {}
    if (snapshot.get("invoice_tax_mode") or config.get("invoice_tax_mode")) == "NO_GST_TEST":
        return "", "", None, []
    from .gst import classify_supply, normalize_gst_registration_type, \
        validate_state_and_gstin, \
        SUPPLY_DOMESTIC, TREATMENT_TAXABLE, TREATMENT_UNREGISTERED, \
        TREATMENT_EXEMPT, TREATMENT_NIL, TREATMENT_COMPOSITION
    errors = []
    supplier_code = snapshot.get("supplier_state_code") or ""
    supplier_gstin = str(snapshot.get("supplier_gstin") or "").strip().upper()
    customer_code = (
        snapshot.get("place_of_supply_code") or snapshot.get("customer_state_code") or ""
    )
    treatment_raw = snapshot.get("gst_treatment") or ""
    registration_type = snapshot.get("customer_gst_registration_type") or ""
    classification, treatment, reason = classify_supply(
        supplier_state_code=supplier_code,
        customer_state_code=customer_code,
        customer_treatment=treatment_raw,
    )
    if not supplier_code or not customer_code:
        errors.append("gst_state_required")
    if not supplier_gstin:
        errors.append("supplier_gstin_missing")
    else:
        _, supplier_errors = validate_state_and_gstin(
            snapshot.get("supplier_state") or "", supplier_code, supplier_gstin
        )
        errors.extend(error for error in supplier_errors if error != "state_code_matches_gstin")
    normalized = normalize_gst_registration_type(treatment_raw)
    if treatment_raw and normalized not in {
        TREATMENT_TAXABLE, TREATMENT_UNREGISTERED, TREATMENT_EXEMPT,
        TREATMENT_NIL, TREATMENT_COMPOSITION,
    }:
        errors.append("invalid_gst_treatment")
    # REGULAR registered customers must have a valid GSTIN
    reg_type = normalize_gst_registration_type(registration_type)
    if reg_type == "REGULAR" and not snapshot.get("customer_gstin"):
        errors.append("regular_customer_requires_gstin")
    # GSTIN format and state consistency
    _, gstin_errors = validate_state_and_gstin(
        snapshot.get("customer_state") or "",
        snapshot.get("customer_state_code") or "",
        snapshot.get("customer_gstin") or "",
    )
    errors.extend(e for e in gstin_errors if e != "state_code_matches_gstin")
    ledgers = _tax_ledger_names(snapshot.get("accounting_config"))
    if treatment in {TREATMENT_EXEMPT, TREATMENT_NIL} and ledgers:
        errors.append("exempt_supply_with_tax_ledgers")
    if classification != SUPPLY_DOMESTIC:
        errors.append("non_domestic_supply")
    if supplier_code and customer_code:
        intra_state = supplier_code == customer_code
    else:
        intra_state = True
    if not ledgers and treatment not in {TREATMENT_EXEMPT, TREATMENT_NIL}:
        errors.append("intra_state_requires_cgsgsgst" if intra_state else "inter_state_requires_igst")
    if intra_state and ledgers:
        names = {n for n in ledgers if n}
        cgsg = "CGST" in names and bool({"SGST", "UTGST", "UGST"} & names)
        if not cgsg:
            errors.append("intra_state_requires_cgsgsgst")
        if "IGST" in names:
            errors.append("igst_on_intra_state")
    if not intra_state and ledgers:
        names = {n for n in ledgers if n}
        if "IGST" not in names:
            errors.append("inter_state_requires_igst")
        if {"CGST", "SGST", "UTGST", "UGST"} & names:
            errors.append("cgstsgst_on_inter_state")
    return classification, treatment, intra_state, errors


def gst_classification_errors(snapshot):
    return classify_invoice_gst(snapshot)[3]


UNRESOLVED_LEDGER_ATTEMPT = Q(status__in=("CLAIMED", "PROCESSING", "AWAITING_RECONCILIATION", "NEEDS_REVIEW",
                                         "UNKNOWN_OUTCOME")) | (Q(status="FAILED") & ~Q(error_code="VALIDATION_FAILED"))


def ledger_validation_errors(snapshot):
    errors = []
    if not str(snapshot.get("name") or "").strip():
        errors.append("customer_name")
    if not snapshot.get("group"):
        errors.append("ledger_group")
    if snapshot.get("duplicate_name"):
        errors.append("duplicate_ledger_name")
    if snapshot.get("duplicate_gstin"):
        errors.append("duplicate_ledger_gstin")
    if snapshot.get("dataset_id") and not snapshot.get("group_guid"):
        errors.append("verified_ledger_group")
    if snapshot.get("invalid_gst_registration_type") or (snapshot.get("gstin") and not snapshot.get("gst_registration_type")):
        errors.append("gst_registration_type")
    return sorted(set(errors))


def ledger_snapshot_digest(snapshot):
    return hashlib.sha256(json.dumps(snapshot, sort_keys=True).encode()).hexdigest()


def enqueue_ledger_sync_job(customer, requested_by=None, connection=None):
    brand_id = customer.company_id or (customer.agent.user.brand_id if customer.agent_id else None)
    if not feature_enabled(brand_id, "tally"):
        return None
    with commercial_operation(brand_id) as context:
        if context.mode != "TALLY" or not context.available or customer.dataset_id != context.dataset_id:
            return None
        from apps.customers.models import Customer
        customer = Customer.objects.select_for_update().get(pk=customer.pk)
        if not customer.is_active or customer.dataset_id != context.dataset_id:
            return None
        if connection is None:
            connection = operational_connections(brand_id, context=context).first()
        if connection is None:
            return None
        from .customer_workflow import company_customers
        if (connection.company_id != brand_id or connection.dataset_id != customer.dataset_id
                or not context.scope(company_customers(brand_id)).filter(pk=customer.pk).exists()):
            raise ValidationError("Customer and Tally connection must belong to the same workspace.")
        require_operational_connection(connection)
        if customer.source != "LEGACY" or _ledger_already_linked(customer, connection):
            raise ValidationError("Ledger synchronization can only create an unlinked StockFlow customer ledger.")
        return _enqueue_ledger_sync_job(customer, requested_by, connection, context.provenance)


def _ledger_already_linked(customer, connection):
    return customer.tally_ledger_id is not None or TallyLedger.objects.filter(
        company_id=connection.company_id, connection=connection, customer=customer,
    ).exists()


def ledger_create_snapshot(customer, connection, revision):
    from .gst import tally_gst_registration_type

    name = customer.name.strip()
    gstin = (customer.gst or "").strip().upper()
    registration = tally_gst_registration_type(customer.gst_registration_type)
    config = connection.accounting_config or {}
    group_name = str(config.get("ledger_group") or "").strip()
    selected_group = config.get("ledger_group_id")
    match = {"pk": selected_group} if selected_group else {"name__iexact": group_name}
    groups = list(TallyLedgerGroup.objects.filter(
        company_id=connection.company_id, connection=connection, **match,
    ).order_by("pk")[:2])
    if selected_group and groups:
        group_name = groups[0].name
    group_guid = master_record_id(groups[0].external_id, connection.dataset_observed_guid) if len(groups) == 1 else None
    ledgers = TallyLedger.objects.filter(company_id=connection.company_id, connection=connection)
    competing = TallyLedgerSyncJob.objects.filter(Q(status="QUEUED") | UNRESOLVED_LEDGER_ATTEMPT,
        company_id=connection.company_id, connection=connection, workspace_revision=revision, operation="CREATE",
    ).exclude(customer_id=customer.pk)
    return {
        "customer_id": customer.id,
        "company_id": connection.company_id,
        "dataset_id": connection.dataset_id,
        "connection_id": connection.pk,
        "workspace_revision": revision,
        "operation": "CREATE",
        "company_guid": str(connection.dataset_observed_guid or ""),
        "name": name,
        "gstin": gstin,
        "address": customer.address,
        "state": customer.state,
        "country": customer.country,
        "pincode": customer.pincode,
        "pan": customer.pan,
        "gst_registration_type": registration,
        "invalid_gst_registration_type": bool(customer.gst_registration_type and not registration),
        "group": groups[0].name if len(groups) == 1 else group_name,
        "group_guid": str(group_guid) if group_guid else "",
        "duplicate_name": ledgers.filter(name__iexact=name).exists() or competing.filter(customer_name__iexact=name).exists(),
        "duplicate_gstin": bool(gstin) and (ledgers.filter(gstin__iexact=gstin).exists() or competing.filter(gstin__iexact=gstin).exists()),
    }


def ledger_create_job_findings(job):
    if (job.operation != "CREATE" or job.job_type != "STANDARD" or job.ledger_id
            or not job.customer.is_active or job.customer.source != "LEGACY"
            or _ledger_already_linked(job.customer, job.connection)):
        return ["create_only_unlinked_customer"]
    snapshot = ledger_create_snapshot(job.customer, job.connection, job.workspace_revision)
    if snapshot != job.ledger_snapshot:
        return ["stale_ledger_snapshot", *ledger_validation_errors(snapshot)]
    return ledger_validation_errors(snapshot)


def _enqueue_ledger_sync_job(customer, requested_by, connection, revision):
    tenant_jobs = TallyLedgerSyncJob.objects.filter(company_id=connection.company_id, customer=customer)
    unsettled = tenant_jobs.filter(UNRESOLVED_LEDGER_ATTEMPT).order_by("-pk").first()
    if unsettled is not None:
        if unsettled.connection_id == connection.pk and unsettled.workspace_revision == revision:
            return unsettled
        raise ValidationError("A previous ledger attempt needs reconciliation before another CREATE is allowed.")
    jobs = tenant_jobs.filter(connection=connection, workspace_revision=revision, operation="CREATE", job_type="STANDARD")
    snapshot = ledger_create_snapshot(customer, connection, revision)
    digest = ledger_snapshot_digest(snapshot)
    key = f"ledger-create:{customer.id}:{digest}"
    errors = ledger_validation_errors(snapshot)
    jobs.filter(status="QUEUED").exclude(idempotency_key=key).update(
        status="VALIDATION_REQUIRED", error_code="STALE_SNAPSHOT", error_message="Request approval for the current snapshot.",
    )
    job, created = TallyLedgerSyncJob.objects.get_or_create(
        connection=connection,
        idempotency_key=key,
        defaults={
            "workspace_revision": revision,
            "company": connection.company,
            "customer": customer,
            "operation": "CREATE",
            "customer_name": snapshot["name"],
            "gstin": snapshot["gstin"],
            "ledger_snapshot": snapshot,
            "status": "VALIDATION_REQUIRED" if errors else "AWAITING_APPROVAL",
            "error_message": ", ".join(errors),
            "requested_by": requested_by,
        },
    )
    if job.workspace_revision != revision:
        return None
    if not created:
        # An explicit resubmission must not reset an uncertain or completed write.
        return job
    TallyLedgerSyncAction.objects.create(
        job=job,
        company=connection.company,
        connection=connection,
        actor=requested_by,
        action="SYNC_REQUESTED",
        previous_status="",
        new_status=job.status,
        details={"customer_id": customer.id, "operation": "CREATE"},
    )
    return job


def apply_verified_ledger_readback(*, job_id, connector, evidence):
    """Commit a trusted, correlated readback. The public connector route still holds writes."""
    from apps.customers.models import Customer
    from .customer_workflow import ancestry

    with commercial_operation(connector.company.pk) as context:
        current = type(connector).objects.select_for_update().filter(
            pk=connector.pk, connection_id=connector.connection_id, token_hash=connector.token_hash,
            is_active=True, revoked_at__isnull=True, is_preparation_only=False,
        ).exclude(token_hash="").first()
        if current is None or context.mode != "TALLY" or not context.managed:
            raise ValidationError("Verified ledger evidence requires a current registered connector.")
        connection = require_operational_connection(current.connection)
        job = TallyLedgerSyncJob.objects.select_for_update().filter(
            pk=job_id, company_id=context.brand_id, connection=connection, workspace_revision=context.provenance,
            customer__dataset_id=context.dataset_id, operation="CREATE", job_type="STANDARD",
            claimed_by=str(connector.identifier), approved_at__isnull=False, approved_by__isnull=False,
        ).first()
        if (job is None or job.attempt_count < 1 or any(evidence.get(key) != value for key, value in {
                    "job_id": job_id, "customer_id": job.customer_id, "company_id": context.brand_id,
                    "dataset_id": context.dataset_id, "connection_id": connection.pk, "workspace_revision": context.provenance,
                    "operation": "CREATE",
                    "claim_attempt": job.attempt_count, "company_guid": str(connection.dataset_observed_guid),
                }.items())):
            raise ValidationError("Ledger evidence does not belong to the current authorized claim.")
        digest = hashlib.sha256(json.dumps(evidence, sort_keys=True).encode()).hexdigest()
        if job.status == "SYNCED_VERIFIED" and job.reconciliation_details.get("receipt_sha256") == digest:
            return job
        now = timezone.now()
        if job.status not in ("CLAIMED", "PROCESSING") or not job.claim_expires_at or job.claim_expires_at <= now:
            raise ValidationError("The ledger claim is no longer current.")
        company_guid = connection.dataset_observed_guid
        ledger_guid = master_record_id(evidence.get("ledger_guid"), company_guid)
        master_id = evidence.get("import_master_id")
        fields = ("name", "gstin", "address", "state", "country", "pincode", "pan", "gst_registration_type", "group_guid")
        if (not ledger_guid or type(master_id) is not int or master_id < 1 or evidence.get("ledger_master_id") != master_id
                or any(evidence.get(field) != job.ledger_snapshot.get(field) for field in fields)):
            raise ValidationError("Verified ledger readback must match the approved accounting data and created master.")
        customer = Customer.objects.select_for_update().get(pk=job.customer_id, company_id=context.brand_id)
        if not customer.is_active or customer.source != "LEGACY" or _ledger_already_linked(customer, connection):
            raise ValidationError("The original customer has a conflicting ledger association.")
        scoped = TallyLedger.objects.filter(company_id=job.company_id, connection=connection)
        identified_ids = [pk for pk, external_id in scoped.values_list("pk", "external_id")
                          if master_record_id(external_id, company_guid) == ledger_guid]
        identified = list(scoped.select_for_update().filter(pk__in=identified_ids))
        colliding = scoped.filter(Q(name__iexact=evidence["name"]) | (
            Q(gstin__iexact=evidence["gstin"]) if evidence["gstin"] else Q(pk__in=[])
        )).exclude(pk__in=identified_ids)
        if (len(identified) > 1 or colliding.exists()
                or any(row.customer_id or Customer.objects.filter(tally_ledger=row).exists() for row in identified)):
            raise ValidationError("The verified ledger has a conflicting local identity or association.")
        groups = list(TallyLedgerGroup.objects.select_for_update().filter(company_id=job.company_id, connection=connection,
                                                      name__iexact=job.ledger_snapshot["group"]))
        if len(groups) != 1 or master_record_id(groups[0].external_id, company_guid) != evidence["group_guid"]:
            raise ValidationError("The exact verified parent group is unavailable.")
        group = groups[0]
        if identified:
            ledger = identified[0]
            if (ledger.parent_group_id != group.pk or not ledger.is_customer
                    or any(getattr(ledger, field) != evidence[field] for field in fields if field != "group_guid")):
                raise ValidationError("The retained local ledger projection differs from readback.")
        else:
            ledger = scoped.create(company_id=job.company_id, connection=connection, external_id=ledger_guid,
                parent_group=group, group_path=group.path, is_customer=True, party_type="CUSTOMER", source_transport="XML",
                **{field: evidence[field] for field in fields if field != "group_guid"})
        ledger.customer = customer
        ledger.link_source = "MANUAL"
        ledger.mapping_method = "MANUAL"
        ledger.save(update_fields=["customer", "link_source", "mapping_method", "updated_at"])
        group_map = {row.pk: row for row in TallyLedgerGroup.objects.filter(company_id=job.company_id, connection=connection)}
        customer.tally_ledger = ledger
        customer.tally_ancestry = ancestry(group, group_map)
        customer.tally_synced_at = now
        customer.import_status = "ACTIVE"
        customer.save(update_fields=["tally_ledger", "tally_ancestry", "tally_synced_at", "import_status"])
        previous = job.status
        job.status = "SYNCED_VERIFIED"
        job.tally_ledger_identifier = ledger_guid
        job.ledger = ledger
        job.verified_at = now
        job.claim_expires_at = None
        job.reconciliation_details = {"receipt_sha256": digest, "verified": True}
        job.save(update_fields=["status", "ledger", "tally_ledger_identifier", "verified_at", "claim_expires_at",
                                "reconciliation_details", "updated_at"])
        TallyLedgerSyncAction.objects.create(job=job, company_id=job.company_id, connection=connection,
            action="VERIFIED_READBACK", previous_status=previous, new_status=job.status)
        return job


def resolve_gst_rate_for_invoice(
    connection,
    stock_master,
    invoice_date,
    component,
    supply_classification="",
    place_of_supply_code="",
):
    """Resolve the applicable GST rate for a stock master from structured Tally GSTDETAILS.LIST data.

    Selection rules (in order):
      1. Rate must belong to the given stock master and connection.
      2. Rate must be active (is_active=True).
      3. effective_from must be on or before invoice_date.
      4. effective_to, if set, must be on or after invoice_date.
      5. component must match (CGST/SGST/IGST/UTGST/UGST/CESS).
      6. supply_classification, if set on the rate, must match.
      7. place_of_supply_code, if set on the rate, must match.
      8. Lowest source_priority wins.

    Conflicts (multiple different rates for the same component/date after filtering)
    are flagged by returning a tuple (rate, conflict) where conflict is a list of
    conflicting rates. Returns (None, []) when no rate applies.
    """
    from django.utils import timezone as _tz

    if stock_master is None:
        return None, []

    if invoice_date is None:
        return None, []
    if isinstance(invoice_date, str):
        from datetime import date as _date
        try:
            invoice_date = _date.fromisoformat(invoice_date)
        except ValueError:
            return None, []

    qs = TallyGstRate.objects.filter(
        company=connection.company,
        connection=connection,
        stock_master=stock_master,
        is_active=True,
        component=component,
        effective_from__lte=invoice_date,
    ).filter(
        Q(effective_to__isnull=True) | Q(effective_to__gte=invoice_date)
    )
    qs = qs.filter(Q(supply_classification="") | Q(supply_classification=supply_classification))
    qs = qs.filter(Q(place_of_supply_code="") | Q(place_of_supply_code=place_of_supply_code))

    qs = qs.order_by("source_priority", "rate")
    rates = list(qs)
    if not rates:
        return None, []

    priority = min(r.source_priority for r in rates)
    rates = [r for r in rates if r.source_priority == priority]
    distinct_rates = sorted({str(r.rate) for r in rates})
    if len(distinct_rates) > 1:
        return None, [{"component": component, "rate": str(r.rate), "source": r.source, "effective_from": str(r.effective_from)} for r in rates]
    return rates[0].rate, []


def _resolved_gst_rate_for_invoice_item(invoice, connection, master, config, *, invoice_date=None):
    """Resolve CGST and SGST rates independently for an invoice line item.

    Prefers structured Tally GSTDETAILS.LIST data (TallyGstRate), resolved by
    invoice date, component (CGST/SGST/IGST), source priority, supply context
    and place of supply. Falls back to the configured flat gst_rate, then to
    the item snapshot.

    Returns a dict with cgst_rate, sgst_rate, igst_rate and total_gst_rate.
    Callers must treat None values as "rate not determined".
    For NO_GST_TEST mode, all rates are None.
    """
    if invoice_date is None and (dispatched_at := getattr(invoice, "dispatched_at", None)) is not None:
        invoice_date = timezone.localdate(dispatched_at) if timezone.is_aware(dispatched_at) else dispatched_at.date()

    invoice_tax_mode = str(
        (connection.accounting_config or {}).get("invoice_tax_mode", "NORMAL_GST")
    ).strip().upper()
    if invoice_tax_mode == "NO_GST_TEST":
        return {
            "cgst_rate": None,
            "sgst_rate": None,
            "igst_rate": None,
            "total_gst_rate": None,
        }

    supplier = resolve_supplier_registration(connection, connection.accounting_config)["state_code"]
    place = invoice.place_of_supply_code or invoice.customer.place_of_supply_code or invoice.customer.state_code
    context = invoice.supply_classification or invoice.customer.supply_classification or "DOMESTIC"
    cgst_rate, _cgst_conflicts = resolve_gst_rate_for_invoice(
        connection, master, invoice_date, "CGST", context, place,
    )
    sgst_rate, _sgst_conflicts = resolve_gst_rate_for_invoice(
        connection, master, invoice_date, "SGST", context, place,
    )
    igst_rate, _igst_conflicts = resolve_gst_rate_for_invoice(
        connection, master, invoice_date, "IGST", context, place,
    )

    result = {
        "cgst_rate": str(cgst_rate) if cgst_rate is not None else None,
        "sgst_rate": str(sgst_rate) if sgst_rate is not None else None,
        "igst_rate": str(igst_rate) if igst_rate is not None else None,
        "rate_conflicts": (
            _igst_conflicts if supplier and place and supplier != place
            else _cgst_conflicts + _sgst_conflicts
        ),
    }

    if supplier and place and supplier == place and cgst_rate is not None and sgst_rate is not None:
        result["total_gst_rate"] = str((cgst_rate + sgst_rate).quantize(Decimal("0.01")))
    elif supplier and place and supplier != place and igst_rate is not None:
        result["total_gst_rate"] = str(igst_rate)
    elif config and config.gst_rate is not None:
        result["total_gst_rate"] = str(config.gst_rate)
    else:
        result["total_gst_rate"] = None
    return result


def resolve_invoice_stock_mappings(invoice, connection, *, require_explicit=False, setup_stock_master=None, invoice_date=None):
    """Resolve and freeze explicit item/category/default stock mappings."""
    from apps.orders.models import OrderItem
    from .stock_mapping import explicit_mapping_issue, invoice_setup_stock_master, piece_unit, stock_master_identity_issue, valid_hsn

    snapshot = []
    shared = setup_stock_master or invoice_setup_stock_master(connection)
    accounting_config = connection.accounting_config or {}
    shared_id = shared.pk if shared else accounting_config.get("invoice_stock_master_id")
    no_gst = accounting_config.get("invoice_tax_mode") == "NO_GST_TEST" and no_gst_invoice_test_allowed(connection)
    configs = TallyStockMasterConfiguration.objects.filter(connection=connection, is_active=True)
    for item in invoice.item_snapshot or []:
        order_item = (
            OrderItem.objects.select_related("item", "variant")
            .filter(pk=item.get("order_item_id"), order=invoice.dispatch_order)
            .first()
        )
        config = None
        issue = None
        stock_item = order_item.item if order_item else None
        if stock_item and (not require_explicit or (
            stock_item.brand_id == connection.company_id and not stock_item.is_deleted
            and (not order_item.variant_id or order_item.variant.item_id == stock_item.pk)
        )):
            candidates = configs.filter(item=stock_item)
            if not candidates.exists() and (stock_item.size_chart_key or not require_explicit):
                candidates = configs.filter(item__isnull=True, category=stock_item.size_chart_key)
            if require_explicit:
                if shared_id:
                    candidates = candidates.filter(verified_stock_master_id=shared_id)
                matches = list(candidates.select_related("verified_stock_master")[:2])
                if not matches and shared_id:
                    matches = list(configs.filter(
                        item__isnull=True, category="", verified_stock_master_id=shared_id,
                    ).select_related("verified_stock_master")[:2])
                if len(matches) == 1:
                    config = matches[0]
                elif matches:
                    issue = "stock_mapping_ambiguous"
            else:
                config = candidates.first() or configs.filter(item__isnull=True, category="").first()
        elif require_explicit:
            issue = "stockflow_item_ineligible"
        master = config.verified_stock_master if config and config.verified_stock_master_id else None
        use_setup_item = require_explicit and no_gst and shared is not None and config is None and not issue
        if use_setup_item:
            master = shared
        if master and master.connection_id != connection.pk:
            master = None
        verified = bool(
            config
            and config.mapping_status == "VERIFIED"
            and master
            and master.hsn
            and master.unit
        )
        frozen = dict(item)
        gst_result = _resolved_gst_rate_for_invoice_item(invoice, connection, master, config, invoice_date=invoice_date)
        if require_explicit:
            if use_setup_item:
                issue = stock_master_identity_issue(master)
                if not issue and not valid_hsn(master.hsn):
                    issue = "stock_master_hsn_invalid"
                if not issue and not piece_unit(master.unit):
                    issue = "stock_master_unit_incompatible"
            else:
                issue = issue or explicit_mapping_issue(connection, config, master)
            if not issue and gst_result.get("rate_conflicts"):
                issue = "stock_master_gst_ambiguous"
            if not issue and config and config.gst_rate is not None and gst_result.get("total_gst_rate") is not None:
                if config.gst_rate != Decimal(gst_result["total_gst_rate"]):
                    issue = "stock_master_gst_conflict"
            verified = issue is None
            frozen.update(stock_mapping_issue=issue)
            if not verified:
                gst_result = {}
        frozen.update({
            "stock_mapping_status": (
                "VERIFIED" if verified else "MAPPING_REQUIRED"
            ),
            "stock_master_id": master.pk if verified else None,
            "stock_item_description": master.name if verified else "",
            "verified_tally_stock_identity": master.external_id if verified else "",
            "hsn": master.hsn if verified else "",
            "unit": master.unit if verified else "",
            "stock_master_configuration_id": config.id if config and (
                not require_explicit or config.company_id == connection.company_id
            ) else None,
            "gst_rate": gst_result.get("total_gst_rate"),
            "cgst_rate": gst_result.get("cgst_rate"),
            "sgst_rate": gst_result.get("sgst_rate"),
            "igst_rate": gst_result.get("igst_rate"),
            "cess_rate": str(config.cess_rate) if config and config.cess_rate is not None and (
                not require_explicit or verified
            ) else item.get("cess_rate"),
            "category": order_item.item.size_chart_key if order_item and order_item.item_id else item.get("category", ""),
        })
        if shared_id and not require_explicit:
            frozen.update({
                "stock_mapping_status": "VERIFIED" if shared and shared.hsn and shared.unit else "MAPPING_REQUIRED",
                "stock_item_description": shared.name if shared else "",
                "verified_tally_stock_identity": shared.external_id if shared else "",
                "tally_stock_item_name": shared.name if shared else "",
                "stock_master_id": shared.pk if shared and shared.hsn and shared.unit else None,
                "hsn": shared.hsn if shared else "", "unit": shared.unit if shared else "",
                "stock_master_configuration_id": None,
            })
        elif config or use_setup_item:
            frozen["tally_stock_item_name"] = master.name if verified else ""
        snapshot.append(frozen)
    return snapshot


def _invoice_requires_dispatch_evidence(invoice):
    from apps.orders.models import DispatchInvoiceAudit

    return DispatchInvoiceAudit.objects.filter(
        invoice=invoice, action="INVOICE_GENERATED", details__dispatch_evidence_required=True
    ).exists()


def _dispatch_evidence_rows(invoice):
    rows = invoice.item_snapshot or []
    if not rows or any(
        not isinstance(row, dict)
        or not isinstance(row.get("dispatch_evidence"), dict)
        or not isinstance(row["dispatch_evidence"].get("line"), dict)
        for row in rows
    ):
        if _invoice_requires_dispatch_evidence(invoice):
            raise ValidationError({"invoice": ["dispatch_evidence_missing"]})
        return None
    reference = rows[0]["dispatch_evidence"]
    if _invoice_requires_dispatch_evidence(invoice):
        required = ("connection_id", "company_id", "dataset_id", "workspace", "workspace_revision")
        if any(reference.get(key) is None for key in required):
            raise ValidationError({"invoice": ["dispatch_evidence_missing"]})
        for row in rows[1:]:
            evidence = row["dispatch_evidence"]
            if any(evidence.get(key) != reference.get(key) for key in required):
                raise ValidationError({"invoice": ["dispatch_evidence_scope_changed"]})
    return rows


def _dispatch_mapped_items(invoice, connection):
    rows = _dispatch_evidence_rows(invoice)
    if rows is None:
        return None
    evidence = rows[0]["dispatch_evidence"]
    if evidence.get("connection_id") != connection.pk or evidence.get("company_id") != connection.company_id:
        raise ValidationError({"invoice": ["dispatch_evidence_connection_changed"]})
    if evidence.get("dataset_id") != connection.dataset_id or evidence.get("workspace_revision") != operating_context(
        connection.company_id
    ).provenance:
        raise ValidationError({"invoice": ["dispatch_evidence_workspace_changed"]})
    policy_keys = {
        "invoice_approval_policy", "sync_intent", "optional_voucher_enabled",
        "optional_voucher_type_id", "optional_voucher_name",
    }
    if evidence.get("selected_sales_ledger"):
        policy_keys.update(("sales_ledger_id", "sales_ledger"))
    if evidence.get("selected_voucher_type"):
        policy_keys.update(("voucher_type_id", "voucher_type"))
    current = connection.accounting_config or {}
    if rule := evidence.get("sales_rule"):
        from .sales_rules import scoped_config

        current = scoped_config(connection, rule)
    current_config = {k: v for k, v in current.items() if k not in policy_keys}
    evidence_config = {k: v for k, v in (evidence.get("accounting_config") or {}).items() if k not in policy_keys}
    if json.dumps(current_config, sort_keys=True, default=str) != json.dumps(
        evidence_config, sort_keys=True, default=str
    ):
        raise ValidationError({"invoice": ["dispatch_evidence_config_changed"]})
    items = []
    for row in rows:
        line = row["dispatch_evidence"]["line"]
        if line.get("order_item_id") != row.get("order_item_id"):
            raise ValidationError({"invoice": ["dispatch_evidence_line_changed"]})
        master = None
        master_id = line.get("stock_master_id")
        if isinstance(master_id, int):
            master = TallyStockMaster.objects.filter(pk=master_id, connection=connection).first()
        if isinstance(master_id, int) and (master is None or master.company_id != connection.company_id):
            raise ValidationError({"invoice": ["dispatch_evidence_master_changed"]})
        if master is not None:
            identity = master_record_id(master.external_id, connection.dataset_observed_guid)
            if line.get("verified_tally_stock_identity") and (identity is None or identity != master_record_id(
                line["verified_tally_stock_identity"], connection.dataset_observed_guid,
            )):
                raise ValidationError({"invoice": ["dispatch_evidence_master_identity_changed"]})
            if line.get("hsn") and str(line["hsn"]).strip() != str(master.hsn or "").strip():
                raise ValidationError({"invoice": ["dispatch_evidence_hsn_changed"]})
            if line.get("unit") and str(line["unit"]).strip().casefold() != str(master.unit or "").strip().casefold():
                raise ValidationError({"invoice": ["dispatch_evidence_unit_changed"]})
            config_id = line.get("stock_master_configuration_id")
            config = TallyStockMasterConfiguration.objects.filter(
                pk=config_id, connection=connection, company=connection.company
            ).first() if isinstance(config_id, int) else None
            current_gst = _resolved_gst_rate_for_invoice_item(invoice, connection, master, config)
            expected_rate = current_gst.get("total_gst_rate")
            if line.get("gst_rate") is not None and expected_rate is not None:
                if Decimal(str(line["gst_rate"])) != Decimal(str(expected_rate)):
                    raise ValidationError({"invoice": ["dispatch_evidence_gst_changed"]})
        frozen = dict(row)
        frozen.update(line)
        items.append(frozen)
    return items


def freeze_invoice_stock_mappings(invoice, connection):
    items = _dispatch_mapped_items(invoice, connection)
    if items is None:
        items = resolve_invoice_stock_mappings(invoice, connection)
    invoice.item_snapshot = items
    invoice.save(update_fields=["item_snapshot"])
    return invoice.item_snapshot


def freeze_invoice_gst(invoice, connection, ledger, *, mapped_items=None):
    """Classify and freeze GST fields at approval; skip if already frozen."""
    if invoice.place_of_supply_code:
        return invoice
    snapshot = _outbound_invoice_snapshot(invoice, connection, ledger, mapped_items=mapped_items)
    classification, treatment, intra_state, _ = classify_invoice_gst(snapshot)
    invoice.place_of_supply = snapshot.get("place_of_supply") or ""
    invoice.place_of_supply_code = snapshot.get("place_of_supply_code") or ""
    invoice.supply_classification = classification
    invoice.gst_treatment = treatment
    invoice.gst_registration_type = invoice.customer.gst_registration_type
    invoice.intra_state = intra_state
    invoice.save(update_fields=[
        "place_of_supply", "place_of_supply_code", "supply_classification",
        "gst_treatment", "gst_registration_type", "intra_state",
    ])
    return invoice


LEDGER_TEXT_FIELDS = (
    "alias",
    "mailing_name",
    "address",
    "state",
    "country",
    "pincode",
    "phone",
    "mobile",
    "email",
    "pan",
    "gstin",
    "gst_registration_type",
    "bill_credit_period",
    "bank_name",
    "bank_branch",
    "bank_account_number",
    "ifsc_code",
    "swift_code",
    "bank_account_holder",
    "source_transport",
    "raw_xml",
)
LEDGER_DECIMAL_FIELDS = (
    "opening_balance",
    "closing_balance",
    "signed_closing_balance",
)


class SyncConflict(APIException):
    status_code = 409
    default_detail = "This sync conflicts with an existing sync."
    default_code = "sync_conflict"


def canonical_hash(value):
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _validate_company(connection, identifier):
    if not connection.is_enabled:
        raise ValidationError({"detail": "This Tally connection is disabled."})
    provided = (identifier or "").strip()
    expected_ext = (connection.external_id or "").strip()
    expected_name = (connection.name or "").strip()
    if provided == expected_ext or provided.lower() == expected_ext.lower() or provided == expected_name or provided.lower() == expected_name.lower():
        return
    raise ValidationError(
        {"tally_company_identifier": "Does not match this Tally company."}
    )


def start_sync(connection, agent, data):
    from apps.sync.events import defer_publication_changes

    with commercial_operation(connection.company_id, lane="accounting"), defer_publication_changes(connection.company_id):
        require_feature(connection.company_id, "tally")
        sweep_stale_runs(brand_id=connection.company_id)
        connection = TallyCompanyConnection.objects.select_for_update(no_key=True).get(
            pk=connection.pk
        )
        require_operational_connection(connection)
        # Store the connection status before this sync run starts,
        # so sweep_stale_runs can restore it later.
        run, created = _start_sync_inner(connection, agent, data)
        return run, created


def _start_sync_inner(connection, agent, data):
    from . import accounting_incremental
    from .financial_capture import FINANCIAL, capture_contract
    from .master_sync import MASTER, PARTIAL_ACTUAL, capture_contract as master_contract, legacy_start, validate_start

    _validate_company(connection, data["tally_company_identifier"])
    revision = operating_context(connection.company_id).provenance
    capture = capture_contract(connection, agent, data) if FINANCIAL in data else None
    master = master_contract(connection, agent, data) if MASTER in data else None

    sync_id = data.get("sync_id") or uuid.uuid4()
    existing = (
        TallySyncRun.objects.select_for_update()
        .filter(sync_id=sync_id)
        .first()
    )
    if existing is not None:
        if (existing.connection_id != connection.id or existing.company_id != connection.company_id
                or existing.workspace_revision != revision):
            raise SyncConflict("This sync ID is already in use.")
        same_request = (
            existing.source_snapshot_at == data["source_snapshot_at"]
            and existing.expected_batches == data["expected_batches"]
            and existing.total_ledger_count == data["total_ledger_count"]
            and existing.expected_voucher_batches
            == data.get("expected_voucher_batches", 0)
            and existing.total_voucher_count == data.get("total_voucher_count", 0)
            and (existing.snapshot.reconciliation.get(FINANCIAL) if hasattr(existing, "snapshot") else None) == capture
            and (existing.snapshot.reconciliation.get(MASTER) if hasattr(existing, "snapshot") else None) == master
            and (master is None or existing.agent_id == agent.pk)
        )
        if not same_request:
            raise SyncConflict("This sync ID was already used with different details.")
        return existing, False

    if not master and not capture:
        legacy_start(connection.pk, revision)

    published = TallyOutstandingSnapshot.objects.filter(connection=connection, status="COMPLETE")
    if capture:
        published = published.filter(sync_run__workspace_revision=revision,
            reconciliation__financial_capture__capture_type=capture["capture_type"])
        if capture.get("ledger_report"):
            published = published.filter(reconciliation__financial_capture__ledger_report=True)
        else:
            published = published.filter(reconciliation__financial_capture__ledger_report__isnull=True)
    else:
        published = published.filter(reconciliation__financial_capture__isnull=True, reconciliation__ledger_vouchers__isnull=True)
    latest = published.order_by("-snapshot_at").first()
    if latest and data["source_snapshot_at"] <= latest.snapshot_at:
        raise SyncConflict(
            "A newer Tally snapshot is already stored. Sync a newer Tally snapshot."
        )

    terminal_capture = capture is not None and capture["completeness"] != "COMPLETE"
    completed_at = timezone.now() if terminal_capture else None
    run = TallySyncRun.objects.create(
        workspace_revision=revision,
        sync_id=sync_id,
        company=connection.company,
        connection=connection,
        agent=agent,
        source_snapshot_at=data["source_snapshot_at"],
        expected_batches=data["expected_batches"],
        total_ledger_count=data["total_ledger_count"],
        expected_voucher_batches=data.get("expected_voucher_batches", 0),
        total_voucher_count=data.get("total_voucher_count", 0),
        status="FAILED" if terminal_capture else "RUNNING",
        completed_at=completed_at,
        errors=["The provider capture is terminal and cannot publish."] if terminal_capture else [],
    )
    # Store the connection status before this sync run modifies it
    run.previous_connection_status = connection.status
    run.save(update_fields=["previous_connection_status"])
    if master:
        validate_start(run, master)
    if capture and accounting_incremental.WINDOW in capture:
        accounting_incremental.validate_previous(run, capture[accounting_incremental.WINDOW])

    TallyOutstandingSnapshot.objects.create(
        company=connection.company,
        connection=connection,
        sync_run=run,
        snapshot_at=data["source_snapshot_at"],
        status="FAILED" if terminal_capture else "PENDING",
        completed_at=completed_at,
        reconciliation={FINANCIAL: capture} if capture else {MASTER: master} if master else {},
    )
    if capture:
        return run, True
    connection.last_sync_at = timezone.now()
    if master and master["source"]["version"] in PARTIAL_ACTUAL:
        connection.save(update_fields=["last_sync_at", "updated_at"])
    else:
        connection.status = "SYNCING"
        connection.last_error = ""
        connection.save(update_fields=["status", "last_sync_at", "last_error", "updated_at"])
    return run, True


def _group_index(groups):
    by_external = {}
    by_name = {}
    for group in groups:
        external_id = (group.external_id or "").strip()
        if external_id:
            by_external[external_id.casefold()] = group
        name = " ".join((group.name or "").casefold().split())
        if name:
            by_name.setdefault(name, group)
    return by_external, by_name


def _resolve_group_reference(index, reference):
    """Accept a group external id or name, ignoring case and extra whitespace."""
    value = str(reference or "").strip()
    if not value:
        return None
    by_external, by_name = index
    return by_external.get(value.casefold()) or by_name.get(
        " ".join(value.casefold().split())
    )


def group_party_types(company_id, connection_id):
    """Resolve ancestry only within one tenant and Tally company.

    Walk parent references with a visited set; never trust display paths,
    ledger names, GSTINs, or a connector-provided customer flag.
    """
    all_groups = list(TallyLedgerGroup.objects.filter(
        company_id=company_id, connection_id=connection_id
    ))
    index = _group_index(all_groups)
    by_pk = {group.pk: group for group in all_groups}
    groups = {group.external_id: group for group in all_groups}
    result = {}
    for external_id, first_group in groups.items():
        current = first_group
        visited = set()
        party_type = "OTHER"
        while current is not None and current.external_id not in visited:
            visited.add(current.external_id)
            name = " ".join(current.name.casefold().split())
            if name in ("sundry debtors", "sundry debtor"):
                party_type = "CUSTOMER"
                break
            if name in ("sundry creditors", "sundry creditor"):
                party_type = "SUPPLIER"
                break
            parent = by_pk.get(current.parent_id) if current.parent_id else None
            if parent is None:
                parent = _resolve_group_reference(index, current.parent_external_id)
            current = parent
        result[external_id] = party_type
    return result


def _stable_master_ids(rows, native_company=None):
    ids = {}
    for external_id in rows:
        identity = master_record_id(external_id, native_company)
        if identity:
            if identity in ids:
                raise ValidationError("Ambiguous stable master identity requires review.")
            ids[identity] = external_id
    return ids


@transaction.atomic
def upsert_groups(run, groups, *, native_company=None):
    now = timezone.now()
    connection = run.connection
    if run.workspace_revision is not None:
        ids = _stable_master_ids(TallyLedgerGroup.objects.filter(connection=connection).values_list("external_id", flat=True),
                                 native_company)
        groups = [dict(item) for item in groups]
        _stable_master_ids((item["external_id"] for item in groups), native_company)
        for item in groups:
            if key := master_record_id(item["external_id"], native_company):
                item["external_id"] = ids.setdefault(key, str(key))
        for item in groups:
            if key := master_record_id(item.get("parent_external_id"), native_company):
                item["parent_external_id"] = ids.get(key, str(key))
    seen = {}
    for item in groups:
        path = item.get("path") or item["name"]
        group, _ = TallyLedgerGroup.objects.update_or_create(
            connection=connection,
            external_id=item["external_id"],
            defaults={
                "company": run.company,
                "name": item["name"],
                "parent_external_id": item.get("parent_external_id") or "",
                "path": path,
                "depth": item.get("depth") or max(path.count("/"), 0),
                "last_seen_at": now,
            },
        )
        seen[group.external_id] = group

    all_groups = list(
        TallyLedgerGroup.objects.filter(connection=connection)
    )
    index = _group_index(all_groups)
    for item in groups:
        group = seen[item["external_id"]]
        parent = _resolve_group_reference(
            index, item.get("parent_external_id")
        )
        if group.parent_id != getattr(parent, "id", None):
            group.parent = parent
            group.save(update_fields=["parent", "updated_at"])
        TallyLedger.objects.filter(
            connection=connection, parent_group=group
        ).exclude(group_path=group.path).update(
            group_path=group.path, updated_at=now
        )
    # Group moves must also update already imported descendants. Do not touch
    # customer links or customer-agent assignments while changing classification.
    classifications = group_party_types(run.company_id, connection.id)
    for external_id, party_type in classifications.items():
        TallyLedger.objects.filter(
            company_id=run.company_id, connection=connection,
            parent_group__external_id=external_id,
        ).exclude(
            party_type=party_type, is_customer=party_type == "CUSTOMER",
        ).update(party_type=party_type, is_customer=party_type == "CUSTOMER")
    return len(seen)


def _non_empty_update_values(existing, incoming, fields):
    updates = {}
    for field in fields:
        if field not in incoming:
            continue
        value = incoming[field]
        if value is None:
            continue
        if isinstance(value, str):
            value = value.strip()
            if not value:
                continue
        if existing is not None and getattr(existing, field, None) == value:
            continue
        updates[field] = value
    return updates


@transaction.atomic
def upsert_stock_masters(run, stock_masters, *, staged_master=False):
    connection = run.connection
    if run.company.pk != connection.company_id:
        raise ValidationError("Sync tenant does not match the connection.")
    TallyCompanyConnection.objects.select_for_update(no_key=True).get(pk=connection.pk)
    now = timezone.now()
    received = 0
    if staged_master:
        existing = {row.external_id: row for row in TallyStockMaster.objects.filter(
            company_id=run.company_id, connection=connection,
            external_id__in=[item["external_id"] for item in stock_masters]).order_by()}
        created, rates = [], []
        changed = defaultdict(list)
    for item in stock_masters:
        external_id = str(item.get("external_id") or item.get("name") or "").strip()
        name = str(item.get("name") or "").strip()
        if not external_id or not name:
            continue
        obj = existing.get(external_id) if staged_master else TallyStockMaster.objects.filter(
            connection=connection, external_id=external_id
        ).first()
        updates = {
            "company": run.company,
            "name": name,
            "last_seen_at": now,
        }
        updates.update(_non_empty_update_values(obj, item, (
            "hsn", "hsn_source", "unit", "gst_classification", "parent_group", "guid", "alter_id",
            "opening_unit", "closing_unit", "opening_balance", "closing_balance", "raw_xml",
        )))
        if staged_master and "parent_group" in item:
            updates["parent_group"] = item["parent_group"]
        if not str(item.get("hsn") or "").strip() and obj:
            if obj.hsn or (
                obj.hsn_source not in ("", "UNKNOWN")
                and item.get("hsn_source") in (None, "", "UNKNOWN")
            ):
                updates.pop("hsn_source", None)
        if connection.dataset_id is not None:
            # A current-generation observation must not inherit withdrawn facts.
            for field in ("hsn", "unit", "gst_classification", "guid"):
                updates[field] = item.get(field) or ""
            updates["hsn_source"] = item.get("hsn_source") or "NONE"
        if obj is None:
            for field in ("hsn", "unit", "gst_classification", "parent_group", "guid",
                          "alter_id", "opening_unit", "closing_unit", "raw_xml"):
                updates.setdefault(field, "")
            updates.setdefault("hsn_source", item.get("hsn_source") or "NONE")
            for field in ("opening_balance", "closing_balance"):
                updates.setdefault(field, None)
            if staged_master:
                obj = TallyStockMaster(connection=connection, external_id=external_id, **updates)
                created.append(obj)
            else:
                obj = TallyStockMaster.objects.create(connection=connection, external_id=external_id, **updates)
        else:
            if staged_master:
                updates = {field: value for field, value in updates.items()
                           if field != "company" and getattr(obj, field) != value}
                changed[tuple(sorted(updates))].append(obj)
            for field, value in updates.items():
                setattr(obj, field, value)
            if not staged_master:
                obj.save(update_fields=list(updates.keys()))
        # Upsert structured GST rates from the parsed Tally XML.
        if "gst_rates" in item or connection.dataset_id is not None:
            from .serializers import TallyGstRateInputSerializer
            serializer = TallyGstRateInputSerializer(data=item.get("gst_rates", []), many=True)
            serializer.is_valid(raise_exception=True)
            if staged_master:
                rates.append((obj, serializer.validated_data))
                received += 1
                continue
            TallyGstRate.objects.filter(
                company=run.company, connection=connection, stock_master__external_id=external_id
            ).delete()
            for rate in serializer.validated_data:
                TallyGstRate.objects.create(
                    company=run.company,
                    connection=connection,
                    stock_master=obj,
                    last_seen_at=now,
                    **rate,
                )
        received += 1
    if staged_master:
        TallyStockMaster.objects.bulk_create(created, batch_size=300)
        for fields, rows in changed.items():
            if fields:
                TallyStockMaster.objects.bulk_update(rows, fields, batch_size=150)
        TallyGstRate.objects.filter(company=run.company, connection=connection,
                                   stock_master_id__in=[obj.pk for obj, _ in rates]).delete()
        TallyGstRate.objects.bulk_create([
            TallyGstRate(company=run.company, connection=connection, stock_master=obj, last_seen_at=now, **rate)
            for obj, observations in rates for rate in observations
        ], batch_size=300)
    return received


@transaction.atomic
def upsert_stock_groups(run, stock_groups, *, staged_master=False):
    connection = run.connection
    now = timezone.now()
    received = 0
    for item in stock_groups:
        external_id = str(item.get("external_id") or item.get("name") or "").strip()
        name = str(item.get("name") or "").strip()
        if not external_id or not name:
            continue
        obj = TallyStockGroup.objects.filter(
            connection=connection, external_id=external_id
        ).first()
        updates = {"company": run.company, "name": name, "last_seen_at": now}
        updates.update(_non_empty_update_values(obj, item, (
            "parent_external_id", "path", "depth", "guid", "hsn",
        )))
        if staged_master and "parent_external_id" in item:
            updates["parent_external_id"] = item["parent_external_id"]
        if "path" not in updates and obj is None:
            updates["path"] = name
        if "depth" not in updates and obj is None:
            updates["depth"] = 0
        if obj is None:
            TallyStockGroup.objects.create(
                connection=connection, external_id=external_id, **updates
            )
        else:
            for field, value in updates.items():
                setattr(obj, field, value)
            obj.save(update_fields=list(updates.keys()))
        received += 1
    return received


@transaction.atomic
def upsert_units(run, units):
    connection = run.connection
    now = timezone.now()
    received = 0
    for item in units:
        external_id = str(item.get("external_id") or item.get("name") or "").strip()
        name = str(item.get("name") or "").strip()
        if not external_id or not name:
            continue
        obj = TallyUnitOfMeasure.objects.filter(
            connection=connection, external_id=external_id
        ).first()
        updates = {"company": run.company, "name": name, "last_seen_at": now}
        updates.update(_non_empty_update_values(obj, item, (
            "formal_name", "decimal_places", "guid",
        )))
        if obj is None:
            for field in ("formal_name", "guid"):
                updates.setdefault(field, "")
            updates.setdefault("decimal_places", 0)
            TallyUnitOfMeasure.objects.create(
                connection=connection, external_id=external_id, **updates
            )
        else:
            for field, value in updates.items():
                setattr(obj, field, value)
            obj.save(update_fields=list(updates.keys()))
        received += 1
    return received


@transaction.atomic
def upsert_voucher_types(run, voucher_types):
    connection = run.connection
    now = timezone.now()
    received = 0
    for item in voucher_types:
        external_id = str(item.get("external_id") or item.get("name") or "").strip()
        name = str(item.get("name") or "").strip()
        if not external_id or not name:
            continue
        obj = TallyVoucherType.objects.filter(
            connection=connection, external_id=external_id
        ).first()
        updates = {"company": run.company, "name": name, "last_seen_at": now}
        updates.update(_non_empty_update_values(obj, item, (
            "numbering_method", "prefix", "suffix", "starting_number",
            "width_of_number", "prevent_duplicates", "is_inventory_voucher",
            "guid",
        )))
        if obj is None:
            for field in ("numbering_method", "prefix", "suffix", "guid"):
                updates.setdefault(field, "")
            for field in ("starting_number", "width_of_number"):
                updates.setdefault(field, 0)
            updates.setdefault("prevent_duplicates", False)
            updates.setdefault("is_inventory_voucher", None)
            TallyVoucherType.objects.create(
                connection=connection, external_id=external_id, **updates
            )
        else:
            for field, value in updates.items():
                setattr(obj, field, value)
            obj.save(update_fields=list(updates.keys()))
        received += 1
    return received


@transaction.atomic
@transaction.atomic
def upsert_gst_registrations(run, registrations):
    connection = run.connection
    now = timezone.now()
    received = 0
    for item in registrations:
        external_id = str(item.get("external_id") or "").strip()
        gstin = str(item.get("gstin") or "").strip().upper()
        if not external_id or not gstin:
            continue
        obj = TallyGstRegistration.objects.filter(
            connection=connection, external_id=external_id
        ).first()
        values = {
            "company": run.company,
            "name": str(item.get("name") or "").strip(),
            "gstin": gstin,
            "state": str(item.get("state") or "").strip(),
            "registration_type": str(item.get("registration_type") or "").strip(),
            "effective_from": item.get("effective_from"),
            "is_active": bool(item.get("is_active", True)),
            "gstr1_periodicity": str(item.get("gstr1_periodicity") or "").strip(),
            "last_seen_at": now,
            "verified_at": now,
        }
        if obj is None:
            TallyGstRegistration.objects.create(
                connection=connection, external_id=external_id, **values
            )
        else:
            for field, value in values.items():
                setattr(obj, field, value)
            obj.save(update_fields=list(values.keys()))
        received += 1
    return received


def _normalized_balance(balance, classification):
    """Interpret the synthetic sign contract after corroborating the reported classification."""
    if classification != ("DEBIT" if balance > 0 else "CREDIT" if balance < 0 else "ZERO"):
        raise ValidationError({"code": "sign_unverified", "detail": "Source sign and balance classification disagree."})
    if balance > 0:
        return balance, Decimal("0.00")
    if balance < 0:
        return Decimal("0.00"), -balance
    return Decimal("0.00"), Decimal("0.00")


GSTIN_PATTERN = re.compile(r"^[0-9]{2}[A-Z]{5}[0-9]{4}[A-Z][A-Z0-9]Z[A-Z0-9]$")


def normalize_gstin(value):
    return (value or "").strip().upper()


def is_valid_gstin(value):
    gstin = normalize_gstin(value)
    if not GSTIN_PATTERN.fullmatch(gstin):
        return False
    alphabet = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    total = 0
    for index, character in enumerate(gstin[:14]):
        factor = 1 if index % 2 == 0 else 2
        product = alphabet.index(character) * factor
        total += product // 36 + product % 36
    checksum = alphabet[(36 - total % 36) % 36]
    return checksum == gstin[14]


def auto_link_ledgers(company_id, connection=None):
    """Auto-link only unique, valid GSTIN pairs after a completed sync."""
    from apps.customers.models import Customer

    with transaction.atomic():
        connections = operational_connections(company_id)
        ledgers = TallyLedger.objects.select_for_update(of=("self",)).select_related("connection").filter(
            company_id=company_id, connection__in=connections,
            is_customer=True,
        )
        if connection is not None:
            ledgers = ledgers.filter(connection=connection)
        from .customer_workflow import company_customers
        context = operating_context(company_id)
        result = {"linked": 0, "unchanged": 0, "ambiguous": 0, "conflicts": 0, "skipped_invalid_or_missing": 0}
        if context.managed:
            # GSTIN is a candidate signal. Managed customers require verified identity evidence for linkage.
            return result
        customers = context.scope(company_customers(company_id)).filter(is_active=True, source="LEGACY").exclude(
            Q(import_status="REVIEW") | Q(tally_ledger_jobs__operation="CREATE"),
        )
        customer_by_gstin = {}
        for customer in customers:
            gstin = normalize_gstin(customer.gst)
            if is_valid_gstin(gstin):
                customer_by_gstin.setdefault((customer.dataset_id, gstin), []).append(customer)

        ledger_by_gstin = {}
        for ledger in ledgers:
            gstin = normalize_gstin(ledger.gstin)
            if is_valid_gstin(gstin):
                ledger_by_gstin.setdefault((ledger.connection.dataset_id, gstin), []).append(ledger)

        for (dataset_id, gstin), gst_ledgers in ledger_by_gstin.items():
            gst_customers = customer_by_gstin.get((dataset_id, gstin), [])
            if len(gst_ledgers) != 1 or len(gst_customers) != 1:
                status = "AMBIGUOUS"
                for ledger in gst_ledgers:
                    if ledger.customer_id:
                        continue
                    ledger.mapping_status = status
                    ledger.matched_gstin = gstin
                    ledger.save(update_fields=["mapping_status", "matched_gstin", "updated_at"])
                result["ambiguous"] += len(gst_ledgers)
                continue
            ledger = gst_ledgers[0]
            customer = gst_customers[0]
            if ledger.customer_id == customer.id:
                result["unchanged"] += 1
                continue
            if ledger.customer_id or TallyLedger.objects.filter(
                connection=ledger.connection, customer=customer
            ).exclude(pk=ledger.pk).exists():
                ledger.mapping_status = "CONFLICT"
                ledger.matched_gstin = gstin
                ledger.save(update_fields=["mapping_status", "matched_gstin", "updated_at"])
                result["conflicts"] += 1
                continue
            ledger.customer = customer
            ledger.link_source = "AUTO"
            ledger.mapping_method = "GSTIN_AUTO"
            ledger.mapping_status = "AUTO_LINKED"
            ledger.matched_gstin = gstin
            ledger.linked_by = None
            ledger.linked_at = timezone.now()
            ledger.save(update_fields=[
                "customer", "link_source", "mapping_method", "mapping_status",
                "matched_gstin", "linked_by", "linked_at", "updated_at",
            ])
            TallyManagementAudit.objects.create(
                company_id=company_id,
                connection=ledger.connection,
                action="LEDGER_LINKED",
                ledger=ledger,
                new_customer=customer,
                details={"method": "GSTIN_AUTO", "gstin": gstin},
            )
            result["linked"] += 1
        for ledger in ledgers:
            if not is_valid_gstin(ledger.gstin) and not ledger.customer_id:
                ledger.mapping_status = "UNMATCHED"
                ledger.matched_gstin = normalize_gstin(ledger.gstin)
                ledger.save(update_fields=["mapping_status", "matched_gstin", "updated_at"])
                result["skipped_invalid_or_missing"] += 1
        return result


def sync_customers_from_ledgers(company_id):
    # Assignment changes use only customer ancestry published by completed syncs.
    from apps.sync.events import record_change
    from .customer_workflow import refresh_assignments
    refresh_assignments(company_id)
    record_change(company_id, "financial", 0, "invalidated", dataset_id=operating_context(company_id).dataset_id)


def upload_ledgers(run, batch_index, ledgers, *, staged_master=False, prepared_agent=None):
    with commercial_operation(run.company_id, lane="accounting"):
        run = TallySyncRun.objects.select_for_update().get(pk=run.pk)
        if prepared_agent is None:
            require_operational_connection(run.connection)
        else:
            from .prepared_sync import require_prepared_agent

            if not staged_master:
                raise SyncConflict("Prepared ledger imports require complete verified master pages.")
            require_prepared_agent(run, prepared_agent)
        if run.workspace_revision != operating_context(run.company_id).provenance:
            raise SyncConflict("This sync run belongs to a previous workspace revision.")
        if run.status != "RUNNING":
            raise SyncConflict("This sync is not accepting uploads.")
        if batch_index >= run.expected_batches:
            raise ValidationError({"batch_index": "Batch index is outside the expected range."})

        snapshot = run.snapshot
        from .master_sync import ADMISSION, MASTER, admission
        if staged_master != (MASTER in snapshot.reconciliation):
            raise SyncConflict("The master capture requires operation-bound pages.")
        actual = staged_master and admission(snapshot.reconciliation[MASTER]) == ADMISSION
        native_company = run.connection.dataset_observed_guid if actual else None
        if not staged_master:
            payload_hash = canonical_hash(ledgers)
            existing_batch = TallySyncBatch.objects.filter(run=run, batch_index=batch_index).first()
            if existing_batch is not None:
                if existing_batch.payload_hash == payload_hash:
                    return {"duplicate": True, "batch_index": batch_index}
                raise SyncConflict("This batch index was already uploaded with different data.")

        now = timezone.now()
        if "financial_capture" in snapshot.reconciliation:
            raise SyncConflict("A financial capture requires operation-bound batches.")
        groups_qs = TallyLedgerGroup.objects.filter(company_id=run.company_id, connection=run.connection)
        classifications = group_party_types(run.company_id, run.connection_id)
        group_map_by_id = {group.external_id: group for group in groups_qs}
        managed = run.workspace_revision is not None or prepared_agent is not None
        group_ids = _stable_master_ids(group_map_by_id, native_company) if managed else {}
        if managed:
            _stable_master_ids((item["external_id"] for item in ledgers), native_company)
        ledger_ids = _stable_master_ids(TallyLedger.objects.filter(
            connection=run.connection,
        ).values_list("external_id", flat=True), native_company) if managed else {}
        if staged_master:
            touched = [ledger_ids.get(master_record_id(row["external_id"], native_company), row["external_id"])
                       for row in ledgers]
            existing = {row.external_id: row for row in TallyLedger.objects.filter(
                company_id=run.company_id, connection_id=run.connection_id, external_id__in=touched).order_by()}
            new_ledgers, updated_ledgers = [], defaultdict(list)
            material_fields = ("name", "parent_group_id", "group_path", "party_type", "is_customer", "raw_json",
                               *LEDGER_TEXT_FIELDS)
        restored = managed and TallyCompanyConnection.objects.filter(
            company_id=run.company_id, dataset_id=run.connection.dataset_id, retired_at__isnull=False,
        ).exists()
        group_map_by_name = {}
        group_map_by_path = {}
        for group in groups_qs:
            if group.name:
                group_map_by_name[group.name.strip().lower()] = group
            if group.path:
                group_map_by_path[group.path.strip().lower()] = group

        def _ensure_group(name):
            name_s = name.strip()
            if not name_s:
                return None
            key = name_s.lower()
            if key in group_map_by_name:
                return group_map_by_name[key]
            if name_s in group_map_by_id:
                return group_map_by_id[name_s]
            g, _ = TallyLedgerGroup.objects.get_or_create(
                connection=run.connection,
                external_id=name_s,
                defaults={
                    "company": run.company,
                    "name": name_s,
                    "parent_external_id": "",
                    "path": name_s,
                    "depth": 0,
                    "last_seen_at": now,
                },
            )
            group_map_by_id[g.external_id] = g
            group_map_by_name[g.name.strip().lower()] = g
            group_map_by_path[g.path.strip().lower()] = g
            return g

        for index, item in enumerate(ledgers):
            gid = item.get("group_external_id")
            group_key = master_record_id(gid, native_company) if managed else None
            if group_key:
                gid = group_ids.get(group_key, str(group_key))
                if gid not in group_map_by_id:
                    raise ValidationError({"ledgers": f"Ledger {index} references an unverified group identity."})
            group = None
            if gid:
                group = group_map_by_id.get(gid) or group_map_by_id.get(str(gid).strip())
            if group is None and gid:
                gkey = str(gid).strip().lower()
                group = group_map_by_name.get(gkey) or group_map_by_path.get(gkey)
            if group is None and gid:
                seg = str(gid).strip().split("/")[-1].strip()
                if seg:
                    group = _ensure_group(seg)
            if group is None and not (actual and gid == ""):
                raise ValidationError(
                    {
                        "ledgers": (
                            f"Ledger {index} references unregistered group "
                            f"{item.get('group_external_id')}."
                        )
                    }
                )

            external_id = item["external_id"]
            ledger_key = master_record_id(external_id, native_company) if managed else None
            if (restored and group and classifications.get(group.external_id) == "CUSTOMER"
                    and (not ledger_key or not group_key)):
                raise ValidationError({"ledgers": "Restored customer masters require stable ledger and group GUIDs."})
            if ledger_key:
                external_id = ledger_ids.setdefault(ledger_key, str(ledger_key))
            if staged_master:
                ledger = existing.get(external_id)
                created = ledger is None
                if created:
                    ledger = TallyLedger(connection_id=run.connection_id, external_id=external_id)
                else:
                    previous = {field: getattr(ledger, field) for field in material_fields}
            else:
                ledger, created = TallyLedger.objects.get_or_create(
                    connection=run.connection, external_id=external_id,
                    defaults={"company": run.company, "name": item["name"]},
                )
            ledger.company = run.company
            ledger.name = item["name"]
            ledger.parent_group = group
            ledger.group_path = group.path if group else ""
            if group and group.external_id not in classifications:
                classifications = group_party_types(run.company_id, run.connection_id)
            ledger.party_type = classifications.get(group.external_id, "OTHER") if group else "OTHER"
            ledger.is_customer = ledger.party_type == "CUSTOMER"
            ledger.last_seen_at = now
            for field in LEDGER_TEXT_FIELDS:
                value = item.get(field)
                if field in {"gstin", "address", "phone", "mobile", "email"} and field in item:
                    setattr(ledger, field, value or "")
                elif value not in (None, ""):
                    setattr(ledger, field, value)
                elif created:
                    setattr(ledger, field, value or "")
            # Never overwrite populated StockFlow fields with empty imported values.
            for field in ("state", "state_code", "country", "pincode", "pan",
                          "gst_registration_type"):
                if item.get(field) not in (None, ""):
                    setattr(ledger, field, item.get(field) or "")
            if item.get("raw_json") is not None:
                ledger.raw_json = item["raw_json"]
            if staged_master:
                ledger.updated_at = now
                if created:
                    new_ledgers.append(ledger)
                else:
                    fields = tuple(field for field in material_fields if getattr(ledger, field) != previous[field])
                    updated_ledgers[fields].append(ledger)
                continue
            ledger.save()
            TallyCustomerOutstanding.objects.update_or_create(
                snapshot=snapshot,
                ledger=ledger,
                defaults={
                    "company": run.company,
                    "signed_balance": item.get("signed_closing_balance"),
                    "currency": item.get("currency") or "",
                    "source_evidence": {"report_type": "UNVERIFIED_LEDGER_BALANCE", **{
                        field: str(item[field]) for field in (*LEDGER_DECIMAL_FIELDS, "source_transport",
                            "opening_balance_status", "closing_balance_status") if item.get(field) is not None
                    }},
                    "last_synced_at": now,
                },
            )

            for bill in item.get("bills") or []:
                TallyBillOutstanding.objects.update_or_create(
                    snapshot=snapshot,
                    source_identity=bill["source_identity"],
                    defaults={
                        "ledger": ledger,
                        "bill_reference": bill["bill_reference"],
                        "pending_amount": bill["pending_amount"],
                        "bill_date": bill.get("bill_date"),
                        "due_date": bill.get("due_date"),
                        "balance_type": bill["balance_type"],
                    },
                )

        if staged_master:
            TallyLedger.objects.bulk_create(new_ledgers, batch_size=300)
            for fields, rows in updated_ledgers.items():
                TallyLedger.objects.bulk_update(rows, (*fields, "last_seen_at", "updated_at"), batch_size=150)
            return {master_record_id(ledger.external_id, native_company): ledger.pk
                    for ledger in (*new_ledgers, *existing.values())}
        TallySyncBatch.objects.create(
            run=run,
            batch_index=batch_index,
            record_count=len(ledgers),
            payload_hash=payload_hash,
        )
        run.received_batches = TallySyncBatch.objects.filter(run=run).count()
        run.received_ledger_count = TallyCustomerOutstanding.objects.filter(
            snapshot=snapshot
        ).count()
        run.save(
            update_fields=["received_batches", "received_ledger_count", "updated_at"]
        )
        return {
            "duplicate": False,
            "batch_index": batch_index,
            "received_batches": run.received_batches,
            "received_ledger_count": run.received_ledger_count,
        }


def upload_vouchers(run, batch_index, vouchers):
    from .voucher_history import stage_generic_vouchers

    return stage_generic_vouchers(run, batch_index, vouchers)

def _lock_snapshot_for_run(run):
    """Lock the snapshot row for a sync run with a single-table statement.

    Joining the reverse OneToOne (``select_related("snapshot")``) inside a
    ``select_for_update()`` query puts the nullable side of a LEFT OUTER JOIN
    into the locking clause, which PostgreSQL rejects with ``NotSupportedError:
    FOR UPDATE cannot be applied to the nullable side of an outer join``.  The
    run row is always locked first and the snapshot row second, so concurrent
    finalize/fail requests serialize on the run row without deadlocking.
    """
    return (
        TallyOutstandingSnapshot.objects.select_for_update()
        .filter(sync_run=run)
        .first()
    )


def finalize_sync(run, *, actor=None):
    from apps.sync.events import defer_publication_changes

    from .financial_capture import FINANCIAL, finalize_financial_capture
    from .master_sync import MASTER, finalize_master
    from .voucher_history import publish_generic_vouchers

    with commercial_operation(run.company_id, lane="accounting"), defer_publication_changes(run.company_id):
        run = (
            TallySyncRun.objects.select_for_update(of=("self",))
            .select_related("connection", "company")
            .get(pk=run.pk)
        )
        require_operational_connection(run.connection)
        if run.workspace_revision != operating_context(run.company_id).provenance:
            raise SyncConflict("This sync run belongs to a previous workspace revision.")
        snapshot = _lock_snapshot_for_run(run)
        if snapshot is not None and FINANCIAL in snapshot.reconciliation:
            return finalize_financial_capture(run, snapshot, actor)
        if snapshot is not None and MASTER in snapshot.reconciliation:
            return finalize_master(run, snapshot, actor)

        # Idempotency: a repeated finalize (or one racing a newer snapshot)
        # must return the final state instead of erroring or re-finalizing.
        if run.status in ("COMPLETED", "SUPERSEDED"):
            return run

        if run.status != "RUNNING":
            raise SyncConflict("This sync cannot be finalized.")

        if snapshot is None:
            raise SyncConflict(
                "This sync has no outstanding snapshot record and cannot be finalized."
            )

        indexes = set(run.batches.values_list("batch_index", flat=True))
        expected_indexes = set(range(run.expected_batches))
        if indexes != expected_indexes:
            missing = sorted(expected_indexes - indexes)
            raise ValidationError(
                {"detail": f"Missing batches: {missing}.", "missing_batches": missing}
            )

        line_count = TallyCustomerOutstanding.objects.filter(snapshot=snapshot).count()
        if line_count != run.total_ledger_count:
            raise ValidationError(
                {
                    "detail": (
                        "Ledger count does not match the declared total "
                        f"({line_count} received, {run.total_ledger_count} expected)."
                    )
                }
            )

        newer = (
            TallyOutstandingSnapshot.objects.filter(
                connection=run.connection,
                status="COMPLETE",
                snapshot_at__gte=run.source_snapshot_at,
            )
            .exclude(pk=snapshot.pk)
            .filter(reconciliation__financial_capture__isnull=True, reconciliation__ledger_vouchers__isnull=True)
            .exists()
        )
        if newer:
            run.status = "SUPERSEDED"
            run.completed_at = timezone.now()
            snapshot.status = "SUPERSEDED"
            run.save(update_fields=["status", "completed_at", "updated_at"])
            snapshot.save(update_fields=["status"])
            run.connection.status = "CONNECTED"
            run.connection.save(update_fields=["status", "updated_at"])
            raise SyncConflict("A newer Tally snapshot is already stored.")

        if run.expected_voucher_batches > 0:
            publish_generic_vouchers(run)

        previous_ids = list(
            TallyOutstandingSnapshot.objects.filter(
                connection=run.connection, status="COMPLETE"
            ).filter(reconciliation__financial_capture__isnull=True, reconciliation__ledger_vouchers__isnull=True).values_list("id", flat=True)
        )
        if previous_ids:
            TallySyncRun.objects.filter(
                snapshot__id__in=previous_ids
            ).update(status="SUPERSEDED")
            TallyOutstandingSnapshot.objects.filter(pk__in=previous_ids).update(
                status="SUPERSEDED"
            )

        completed_at = timezone.now()

        snapshot.status = "COMPLETE"
        snapshot.completed_at = completed_at
        snapshot.reconciliation = {
            "verified": False,
            "ledger_count": line_count,
            "customer_ledger_count": TallyCustomerOutstanding.objects.filter(
                snapshot=snapshot, ledger__is_customer=True
            ).count(),
            "voucher_count": TallyVoucher.objects.filter(sync_run=run).count(),
        }
        snapshot.save(
            update_fields=[
                "status",
                "completed_at",
                "reconciliation",
            ]
        )

        run.status = "COMPLETED"
        run.completed_at = completed_at
        run.received_batches = run.batches.count()
        run.received_ledger_count = line_count
        run.received_voucher_batches = run.voucher_batches.count()
        run.received_voucher_count = TallyVoucher.objects.filter(sync_run=run).count()
        run.save(
            update_fields=[
                "status",
                "completed_at",
                "received_batches",
                "received_ledger_count",
                "received_voucher_batches",
                "received_voucher_count",
                "updated_at",
            ]
        )

        connection = run.connection
        connection.status = "CONNECTED"
        connection.last_successful_sync_at = completed_at
        connection.last_error = ""
        connection.save(
            update_fields=[
                "status",
                "last_successful_sync_at",
                "last_error",
                "updated_at",
            ]
        )
        auto_link_ledgers(run.company_id, connection=connection)
        existing_config = connection.accounting_config or {}
        if not (existing_config.get("voucher_type") and existing_config.get("sales_ledger")):
            auto_configure_accounting(connection)
        else:
            refresh_accounting_config_state(connection)
        from .customer_workflow import publish_customers
        from .incidents import enqueue_work

        publish_customers(run)
        enqueue_work(run.company_id, "sweep")
        return run


def fail_sync(run, errors, *, actor=None, mark_connection_failed=True):
    from .financial_capture import FINANCIAL, check_capture_scope

    with commercial_operation(run.company_id, lane="accounting"):
        # Single-table lock: select_for_update().select_related("snapshot")
        # would emit FOR UPDATE over a LEFT OUTER JOIN, which PostgreSQL
        # rejects (see _lock_snapshot_for_run).
        run = TallySyncRun.objects.select_for_update().get(pk=run.pk)
        require_operational_connection(run.connection)
        if run.workspace_revision != operating_context(run.company_id).provenance:
            raise SyncConflict("This sync run belongs to a previous workspace revision.")
        snapshot = _lock_snapshot_for_run(run)
        financial = snapshot is not None and FINANCIAL in snapshot.reconciliation
        if financial:
            check_capture_scope(run, snapshot, actor)
        # Only a running sync may fail. COMPLETED and SUPERSEDED runs are
        # final: a late failure report must never downgrade them or mark the
        # healthy connection as failed. Repeated failure reports are no-ops.
        if run.status != "RUNNING":
            return run
        run.status = "FAILED"
        run.completed_at = timezone.now()
        raw_errors = errors if isinstance(errors, list) else [errors]
        run.errors = [str(entry)[:1000] for entry in raw_errors[:20]]
        run.save(update_fields=["status", "completed_at", "errors", "updated_at"])
        if snapshot is not None and snapshot.status == "PENDING":
            snapshot.status = "FAILED"
            snapshot.save(update_fields=["status"])
        if financial or not mark_connection_failed:
            return run
        connection = run.connection
        connection.status = "FAILED"
        connection.last_error = "; ".join(run.errors)[:2000]
        connection.save(update_fields=["status", "last_error", "updated_at"])
        return run


def current_snapshots(company):
    from .financial_capture import financial_snapshots

    return financial_snapshots(company).filter(status="COMPLETE", sync_run__status="COMPLETED",
                                               reconciliation__verified=True)


def current_outstanding(company, connection=None):
    from .financial_capture import financial_lines

    qs = financial_lines(company, current_snapshots(company))
    if connection is not None:
        qs = qs.filter(snapshot__connection=connection)
    return qs


def agent_outstanding(agent, company):
    from .customer_workflow import authorized_customers

    return current_outstanding(company).filter(customer__in=authorized_customers(agent.user).filter(company=company))


def stale_after():
    hours = getattr(settings, "TALLY_STALE_AFTER_HOURS", 24)
    return timedelta(hours=hours)


def run_timeout():
    minutes = getattr(settings, "TALLY_RUN_TIMEOUT_MINUTES", 30)
    return timedelta(minutes=minutes)


def sweep_stale_runs(*, brand_id=None):
    """Mark RUNNING sync runs older than TALLY_RUN_TIMEOUT_MINUTES as FAILED.
    Updates run, snapshot, and connection status, restoring the connection
    to its status before the stale run started.
    """
    from django.db import transaction

    timeout = run_timeout()
    cutoff = timezone.now() - timeout

    stale_runs = TallySyncRun.objects.select_related("connection", "snapshot").filter(
        status="RUNNING", started_at__lt=cutoff
    )
    if brand_id is not None:
        stale_runs = stale_runs.filter(company_id=brand_id)
    if not stale_runs.exists():
        return 0

    count = 0
    for run in stale_runs:
        with commercial_operation(run.company_id):
            if not operational_connections(run.company_id).filter(pk=run.connection_id).exists():
                continue
            run = TallySyncRun.objects.select_for_update().get(pk=run.pk)
            if run.workspace_revision != operating_context(run.company_id).provenance or run.status != "RUNNING":
                continue
            run.status = "FAILED"
            run.completed_at = timezone.now()
            run.errors = ["Sync timed out (stale run sweep)"]
            run.save(update_fields=["status", "completed_at", "errors", "updated_at"])

            snapshot = _lock_snapshot_for_run(run)
            if snapshot is not None and snapshot.status == "PENDING":
                snapshot.status = "FAILED"
                snapshot.save(update_fields=["status"])
            if snapshot is not None and "financial_capture" in snapshot.reconciliation:
                count += 1
                continue

            connection = run.connection
            # Restore the connection to its status before this run started,
            # or fall back to CONNECTED if a COMPLETE snapshot exists.
            if run.previous_connection_status:
                connection.status = run.previous_connection_status
            elif (
                TallyOutstandingSnapshot.objects.filter(
                    connection=connection, status="COMPLETE"
                ).exists()
            ):
                connection.status = "CONNECTED"
            else:
                # Last resort: keep the connection as FAILED only if there's
                # no COMPLETE snapshot and no previous status recorded.
                # This preserves the existing behaviour for very old runs.
                connection.status = "FAILED"
            connection.last_error = "Sync timed out (stale run sweep)"
            connection.save(
                update_fields=["status", "last_error", "updated_at"]
            )
            count += 1
    return count


def resolve_mapping_rules(invoice, connection, line=None):
    """Deterministically resolve TallyMappingRule matches for an invoice.
    
    Args:
        invoice: DispatchInvoice instance with item_snapshot
        connection: TallyCompanyConnection to resolve rules for
        line: Optional line index for per-line rule resolution
        
    Returns:
        dict with keys:
        - snapshot: immutable dict of resolved rule matches
        - matched_rules: list of rule IDs that matched
        - diagnostics: list of diagnostic dicts for conflicts or issues
    """
    from .diagnostics import diagnostic
    from .models import TallyMappingRule
    
    if not settings.TALLY_RULE_ENGINE_ENABLED:
        return {
            "snapshot": {},
            "matched_rules": [],
            "diagnostics": [{
                "code": "rule_engine_disabled",
                "message": "Rule engine is disabled. Enable TALLY_RULE_ENGINE_ENABLED to use mapping rules.",
                "severity": "warning",
                "action": "Enable TALLY_RULE_ENGINE_ENABLED or configure rules.",
                "invoice_blocking": False,
            }]
        }

    if line is None and getattr(invoice, "item_snapshot", None):
        line_results = [
            resolve_mapping_rules(invoice, connection, index)
            for index in range(len(invoice.item_snapshot))
        ]
        return {
            "snapshot": {},
            "matched_rules": list(dict.fromkeys(
                rule_id for result in line_results for rule_id in result["matched_rules"]
            )),
            "diagnostics": [
                diagnostic for result in line_results for diagnostic in result["diagnostics"]
            ],
            "lines": line_results,
        }
    
    active_rules = TallyMappingRule.objects.filter(
        company=connection.company,
        connection=connection,
        is_active=True
    ).select_related("ledger", "inventory_group", "stock_master").order_by("-priority", "rule_name")
    
    if not active_rules.exists():
        return {
            "snapshot": {},
            "matched_rules": [],
            "diagnostics": [{
                "code": "mapping_rule_no_match",
                "message": "No active mapping rules configured for this connection.",
                "severity": "error",
                "action": "Create mapping rules in the connector admin UI.",
                "invoice_blocking": True,
            }]
        }
    
    snapshot = {
        "rules": [],
        "matched_rule_ids": [],
        "resolved_values": {},
        "source": "mapping_rules",
    }
    matched_rules = []
    diagnostics = []
    winners = {}
    
    for rule in active_rules:
        match_condition = rule.match_condition or {}
        matched = False
        if line is not None and line < len(invoice.item_snapshot or []):
            item = invoice.item_snapshot[line]
            category = str(item.get("category") or item.get("item_category") or "")
            if rule.category_filter and category != rule.category_filter:
                continue
            if _evaluate_match_condition(item, match_condition):
                matched = True
        elif _evaluate_match_condition(invoice, match_condition):
            matched = True
        
        if not matched:
            continue

        action = dict(rule.action or {})
        forbidden_action_keys = {
            "verified_tally_identity", "tally_stock_item_name", "stock_master_id",
            "ledger_id", "ledger_name", "sales_ledger", "inventory_group_id",
            "inventory_group_name", "stock_mapping_status", "hsn", "unit",
            "gst_rate", "cess_rate",
        }
        if forbidden_action_keys.intersection(action):
            diagnostics.append(diagnostic(
                "mapping_rule_incomplete",
                f"Rule '{rule.rule_name}' embeds a Tally master identity in action JSON.",
                "error",
                "Select an imported Tally master through the typed rule reference.",
                invoice_blocking=True,
            ))
            continue

        if rule.stock_master_id:
            master = rule.stock_master
            if master.connection_id != connection.pk or master.company_id != connection.company_id:
                diagnostics.append(diagnostic(
                    "mapping_rule_incomplete", "Rule stock master belongs to another connection.",
                    "error", "Select an imported stock master from this connection.", invoice_blocking=True,
                ))
                continue
            if not master.hsn or not master.unit:
                diagnostics.append(diagnostic(
                    "mapping_rule_incomplete", f"Stock master '{master.name}' has no imported HSN or unit.",
                    "error", "Import complete HSN and unit data before using this rule.", invoice_blocking=True,
                ))
                continue
            action.update({
                "stock_master_id": master.pk,
                "verified_tally_identity": master.external_id,
                "tally_stock_item_name": master.name,
                "hsn": master.hsn,
                "unit": master.unit,
                "stock_mapping_status": "VERIFIED",
            })
        if rule.ledger_id:
            ledger = rule.ledger
            if ledger.connection_id != connection.pk or ledger.company_id != connection.company_id:
                diagnostics.append(diagnostic(
                    "mapping_rule_incomplete", "Rule ledger belongs to another connection.",
                    "error", "Select an imported ledger from this connection.", invoice_blocking=True,
                ))
                continue
            if sales_ledger_classification(ledger) != "eligible":
                diagnostics.append(diagnostic(
                    "sales_ledger_classification_invalid",
                    f"Rule '{rule.rule_name}' references a ledger that is not eligible for sales postings.",
                    "error",
                    "Select an imported non-customer Sales/Income ledger.",
                    invoice_blocking=True,
                ))
                continue
            action.update({"ledger_id": ledger.pk, "sales_ledger": ledger.name})
        if rule.inventory_group_id:
            group = rule.inventory_group
            if group.connection_id != connection.pk or group.company_id != connection.company_id:
                diagnostics.append(diagnostic(
                    "mapping_rule_incomplete", "Rule inventory group belongs to another connection.",
                    "error", "Select an imported inventory group from this connection.", invoice_blocking=True,
                ))
                continue
            action.update({"inventory_group_id": group.pk, "inventory_group_name": group.name})
        if rule.mode == "REQUIRED" and not action:
            diagnostics.append(diagnostic(
                "mapping_rule_incomplete",
                f"Required rule '{rule.rule_name}' matched but has no typed mapping action.",
                "error",
                "Assign an imported Tally master to the rule.",
                invoice_blocking=True,
            ))
            continue
        
        snapshot["rules"].append({
            "id": rule.id,
            "rule_name": rule.rule_name,
            "priority": rule.priority,
            "mode": rule.mode,
            "action": action,
        })
        matched_rules.append(rule.id)
        snapshot["matched_rule_ids"].append(rule.id)

        if rule.mode == "PROHIBITED":
            diagnostics.append(diagnostic(
                "mapping_rule_prohibited",
                f"Prohibited mapping rule '{rule.rule_name}' matched this invoice line.",
                "error",
                "Remove the prohibited match or change the rule configuration.",
                invoice_blocking=True,
            ))
        
        for key, value in action.items():
            if key in winners:
                winning_rule, winning_value = winners[key]
                if rule.priority == winning_rule.priority and value != winning_value:
                    diagnostics.append(diagnostic(
                        "mapping_rule_ambiguous",
                        f"Rules '{winning_rule.rule_name}' and '{rule.rule_name}' define different values for '{key}' at equal priority.",
                        "error",
                        "Review rule priorities and specificity.",
                        invoice_blocking=True,
                    ))
                elif rule.priority > winning_rule.priority:
                    winners[key] = (rule, value)
                    snapshot["resolved_values"][key] = value
            else:
                snapshot["resolved_values"][key] = value
                winners[key] = (rule, value)
    
    if not matched_rules:
        diagnostics.append(diagnostic(
            "mapping_rule_no_match",
            "No active mapping rule matched this invoice.",
            "error",
            "Check match conditions or create an appropriate rule.",
            invoice_blocking=True,
        ))
    
    snapshot["snapshot_hash"] = _compute_snapshot_hash(snapshot["resolved_values"])
    
    return {
        "snapshot": snapshot,
        "matched_rules": matched_rules,
        "diagnostics": diagnostics,
    }


def _evaluate_match_condition(target, condition):
    """Evaluate a matching condition against target object or snapshot."""
    if not condition:
        return True
    
    if isinstance(target, dict):
        for key, expected_value in condition.items():
            actual_value = target.get(key)
            if actual_value is None:
                return False
            if callable(expected_value):
                if not expected_value(actual_value):
                    return False
            elif actual_value != expected_value:
                return False
        return True
    
    # Handle object target
    if hasattr(target, 'match_condition') and callable(getattr(target, 'match_condition')):
        return target.match_condition(condition)
    
    for key, expected_value in condition.items():
        if not hasattr(target, key):
            return False
        actual_value = getattr(target, key)
        if callable(expected_value):
            if not expected_value(actual_value):
                return False
        elif actual_value != expected_value:
            return False
    return True


def _compute_snapshot_hash(values):
    """Compute deterministic hash for resolved values."""
    if not values:
        return ""
    content = json.dumps(values, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    return hashlib.sha256(content).hexdigest()[:16]


def resolve_tax_ledger_rules(connection, tax_kind, tax_rate, place_of_supply_code=""):
    """Deterministically resolve TallyTaxLedgerRule for a given tax scenario.
    
    Args:
        connection: TallyCompanyConnection to resolve rules for
        tax_rate: Decimal tax rate applied
        place_of_supply_code: State code for supply location
        
    Returns:
        dict with keys:
        - snapshot: immutable dict of resolved tax ledger rule
        - matched_rule_id: ID of matched rule or None
        - resolved_ledger: resolved tax ledger name or None
        - diagnostics: list of diagnostic dicts
    """
    from .diagnostics import diagnostic
    from .models import TallyTaxLedgerRule, TallyLedger
    
    if not settings.TALLY_RULE_ENGINE_ENABLED:
        return {
            "snapshot": {},
            "matched_rule_id": None,
            "resolved_ledger": None,
            "diagnostics": [{
                "code": "rule_engine_disabled",
                "message": "Rule engine is disabled.",
                "severity": "warning",
                "action": "Enable TALLY_RULE_ENGINE_ENABLED.",
                "invoice_blocking": False,
            }]
        }
    
    tax_kind = {"UGST": "UTGST"}.get(str(tax_kind).upper(), str(tax_kind).upper())
    tax_kinds = [tax_kind, "UGST"] if tax_kind == "UTGST" else [tax_kind]
    active_rules = TallyTaxLedgerRule.objects.filter(
        company=connection.company,
        connection=connection,
        is_active=True,
        tax_kind__in=tax_kinds,
    ).order_by("tax_kind", "rule_name")
    
    if not active_rules.exists():
        return {
            "snapshot": {},
            "matched_rule_id": None,
            "resolved_ledger": None,
            "diagnostics": [{
                "code": "tax_ledger_rule_no_match",
                "message": "No active tax ledger rules configured for this connection.",
                "severity": "error",
                "action": "Create tax ledger rules in the connector admin UI.",
                "invoice_blocking": True,
            }]
        }
    
    snapshot = {
        "matched_rule_id": None,
        "resolved_ledger": None,
        "tax_kind": None,
        "rate": str(tax_rate),
        "place_of_supply_code": place_of_supply_code or "",
    }
    matched_rule_id = None
    resolved_ledger = None
    diagnostics = []
    
    matches = [rule for rule in active_rules if _evaluate_tax_rule(rule, tax_rate, place_of_supply_code)]
    if not matches:
        diagnostics.append(diagnostic(
            "tax_ledger_rule_no_match",
            f"No active {tax_kind} ledger rule matches rate {tax_rate}.",
            "error",
            "Add a rule for this tax kind and rate.",
            invoice_blocking=True,
        ))
        return {"snapshot": snapshot, "matched_rule_id": None, "resolved_ledger": None, "diagnostics": diagnostics}
    if len(matches) > 1:
        diagnostics.append(diagnostic(
            "tax_ledger_rule_ambiguous",
            f"Multiple active {tax_kind} ledger rules match rate {tax_rate}.",
            "error",
            "Adjust the rate ranges so exactly one rule matches.",
            invoice_blocking=True,
        ))
        return {"snapshot": snapshot, "matched_rule_id": None, "resolved_ledger": None, "diagnostics": diagnostics}

    for rule in matches:
        
        # R1.1: Must have explicit FK reference, no pattern matching
        if not rule.ledger_id:
            diagnostics.append(diagnostic(
                "tax_ledger_rule_incomplete",
                f"Rule '{rule.rule_name}' has no ledger assigned.",
                "error",
                "Assign an imported Tally ledger to this rule.",
                invoice_blocking=True,
            ))
            continue
        
        # Validate ledger ownership
        ledger = (TallyLedger.objects
                  .filter(id=rule.ledger_id, connection=connection, company=connection.company)
                  .first())
        if not ledger:
            diagnostics.append(diagnostic(
                "tax_ledger_ownership_mismatch",
                f"Rule '{rule.rule_name}' references ledger ID {rule.ledger_id} which does not belong to this connection.",
                "error",
                "Assign a ledger that belongs to this connection.",
                invoice_blocking=True,
            ))
            continue
        
        resolved_ledger = ledger.name
        matched_rule_id = rule.id
        snapshot["matched_rule_id"] = rule.id
        snapshot["tax_kind"] = rule.tax_kind
        snapshot["tax_ledger_name"] = ledger.name
        snapshot["tax_ledger_id"] = ledger.id
    
    return {
        "snapshot": snapshot,
        "matched_rule_id": matched_rule_id,
        "resolved_ledger": resolved_ledger,
        "diagnostics": diagnostics,
    }


def _evaluate_tax_rule(rule, tax_rate, place_of_supply_code):
    """Evaluate if a tax ledger rule matches the given tax scenario."""
    rate_thresholds = rule.rate_thresholds or []
    if not rate_thresholds:
        return False
    places = {str(code).strip().zfill(2) for code in (rule.place_of_supply_codes or [])}
    if places and str(place_of_supply_code or "").strip().zfill(2) not in places:
        return False
    try:
        rate_decimal = Decimal(str(tax_rate))
    except (InvalidOperation, ValueError, TypeError):
        return False
    for threshold in rate_thresholds:
        try:
            minimum = Decimal(str(threshold["min_rate"]))
            maximum = Decimal(str(threshold["max_rate"]))
            if minimum <= rate_decimal <= maximum:
                return True
        except (InvalidOperation, ValueError, TypeError, AttributeError, KeyError):
            continue
    return False


def resolve_voucher_type(connection, invoice=None):
    """Deterministically resolve voucher type based on explicit configuration.
    
    R1.1: No automatic guessing from document type or ledger names.
    R1.1: Requires explicit accounting_config.voucher_type setting.
    R1.1: Validates inventory capability before returning.
    
    Args:
        connection: TallyCompanyConnection
        invoice: Optional DispatchInvoice for context
        
    Returns:
        dict with resolved voucher type and diagnostics
    """
    from .diagnostics import diagnostic
    from .models import TallyVoucherType
    
    if not settings.TALLY_RULE_ENGINE_ENABLED:
        return {
            "voucher_type": None,
            "diagnostics": [{
                "code": "rule_engine_disabled",
                "message": "Rule engine is disabled.",
                "severity": "warning",
                "action": "Enable TALLY_RULE_ENGINE_ENABLED.",
                "invoice_blocking": False,
            }]
        }
    
    config = connection.accounting_config or {}
    voucher_type_name = str(config.get("voucher_type") or "").strip()
    voucher_type_id = config.get("voucher_type_id")
    diagnostics = []
    
    # R1.1: NO document type fallback - must be explicitly configured
    if not voucher_type_name and not voucher_type_id:
        diagnostics.append(diagnostic(
            "voucher_type_not_found",
            "Voucher type is not configured in accounting_config.",
            "error",
            "Configure voucher_type in connection accounting config.",
            invoice_blocking=True,
        ))
        return {
            "voucher_type": None,
            "voucher_type_id": None,
            "is_inventory_voucher": False,
            "numbering_method": None,
            "diagnostics": diagnostics,
        }
    
    matches = TallyVoucherType.objects.filter(
        company=connection.company, connection=connection
    )
    if voucher_type_id:
        matches = matches.filter(pk=voucher_type_id)
    else:
        matches = matches.filter(name=voucher_type_name)
    voucher_type = matches.first() if matches.count() == 1 else None
    
    if not voucher_type:
        diagnostics.append(diagnostic(
            "voucher_type_not_found",
            f"Voucher type '{voucher_type_name or voucher_type_id}' is not uniquely imported for this connection.",
            "error",
            "Import the voucher type or correct the name.",
            invoice_blocking=True,
        ))
        return {
            "voucher_type": None,
            "voucher_type_id": None,
            "is_inventory_voucher": False,
            "numbering_method": None,
            "diagnostics": diagnostics,
        }
    
    # R1.1: Validate inventory capability for invoices with stock lines
    representation = str(config.get("invoice_representation") or config.get("voucher_mode") or "").upper()
    if invoice and hasattr(invoice, "item_snapshot") and representation == "INVENTORY":
        if voucher_type.is_inventory_voucher is None:
            diagnostics.append(diagnostic(
                "voucher_inventory_capability_unverified",
                "Selected voucher type inventory capability has not been verified.",
                "error",
                "Refresh voucher-type metadata from Tally before invoice approval.",
                invoice_blocking=True,
            ))
            return {
                "voucher_type": None,
                "voucher_type_id": None,
                "is_inventory_voucher": None,
                "numbering_method": None,
                "diagnostics": diagnostics,
            }
        if not voucher_type.is_inventory_voucher:
            diagnostics.append(diagnostic(
                "voucher_type_not_inventory",
                "Selected voucher type is not an inventory voucher.",
                "error",
                "Select an inventory voucher type for invoices with stock lines.",
                invoice_blocking=True,
            ))
            return {
                "voucher_type": None,
                "voucher_type_id": None,
                "is_inventory_voucher": False,
                "numbering_method": None,
                "diagnostics": diagnostics,
            }
    
    return {
        "voucher_type": voucher_type.name,
        "voucher_type_id": voucher_type.id,
        "is_inventory_voucher": voucher_type.is_inventory_voucher,
        "numbering_method": voucher_type.numbering_method,
        "diagnostics": diagnostics,
    }
