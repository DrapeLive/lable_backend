"""Read retained records from an archived workspace or retired technical generation."""

from django.db.models import CharField, F, Q, Subquery, Value
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, Concat, Lower
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from apps.orders.models import DispatchInvoice, Order

from . import actual_financial
from .connection_lifecycle import normalized_guid
from .financial_capture import FINANCIAL, OUTSTANDING, PROTOCOL
from .financial_reporting import BALANCE, FinancialReports, _tally_sides, aging_bucket, financial_attempt, native_filter, period_filter, provenance, voucher_observation
from .models import (TallyBillOutstanding, TallyCompanyConnection, TallyCustomerOutstanding, TallyLedger,
                     TallyManagementAudit, TallyOutstandingSnapshot, TallyVoucherVersion)
from .voucher_history import HISTORY, bill_observation


def _number(query, field, *, required=False):
    value = query.get(field)
    if value is None and not required:
        return None
    if not value or not value.isascii() or not value.isdecimal() or len(value) > 18 or int(value) < 1:
        raise ValidationError({field: "Select an exact positive record identifier."})
    return int(value)


def _historical_generations(company):
    return TallyCompanyConnection.objects.filter(
        company=company, company__is_active=True, dataset__brand=company,
        dataset__status__in=("ACTIVE", "ARCHIVED"), dataset__mode="TALLY",
        dataset_observed_guid=F("dataset__verified_tally_company_guid"), dataset_verified_at__isnull=False,
        dataset_verification_source="CONNECTOR_XML",
    ).filter(Q(is_enabled=False, retired_at__isnull=False) |
             Q(dataset__status="ARCHIVED", dataset__archived_at__isnull=False)).select_related(
        "dataset__tally_successor_review").order_by("-pk")


def _cutoff(source):
    return source.retired_at or source.dataset.archived_at


def _generation(connection):
    from .workspace_switch import _describe

    return {"dataset_id": connection.dataset_id, "dataset_name": connection.dataset.name,
            "connection_id": connection.pk, "name": connection.name, "company_guid": str(connection.dataset_observed_guid),
            "retired_at": connection.retired_at, "archived_at": connection.dataset.archived_at,
            **{k: v for k, v in _describe(connection.dataset).items() if k in (
                "fiscal_year_start", "fiscal_year_end", "books_from", "source_kind")}}


def _capture_rows(source, component):
    profile = Q(reconciliation__financial_capture__capture_type=component) if component != BALANCE else (
        Q(reconciliation__financial_capture__capture_type=BALANCE) |
        Q(reconciliation__financial_capture__capture_type=HISTORY, reconciliation__movements_verified=True))
    return TallyOutstandingSnapshot.objects.filter(
        company_id=source.company_id, connection=source, sync_run__company_id=source.company_id,
        sync_run__connection=source, sync_run__started_at__lte=_cutoff(source),
        reconciliation__financial_capture__protocol__in=(PROTOCOL, actual_financial.PROTOCOL),
        reconciliation__financial_capture__brand_id=source.company_id,
        reconciliation__financial_capture__dataset_id=source.dataset_id,
        reconciliation__financial_capture__connection_id=source.pk,
        reconciliation__financial_capture__company_guid=str(source.dataset_observed_guid),
    ).filter(profile).alias(frozen_revision=KeyTextTransform("workspace_revision", KeyTextTransform(FINANCIAL, "reconciliation"))).filter(
        frozen_revision=Cast("sync_run__workspace_revision", CharField()),
    ).select_related("sync_run").order_by("-snapshot_at", "-pk")


def _owned_rows(rows, source, ledger_field, evidence_field, identity_field, query):
    rows = rows.filter(**{f"{ledger_field}__company_id": source.company_id, f"{ledger_field}__connection_id": source.pk}).filter(
        Q(customer__company_id=source.company_id, customer__dataset_id=source.dataset_id) |
        Q(customer__isnull=True, **{f"{ledger_field}__party_type": "SUPPLIER"}))
    observed = normalized_guid(Cast(KeyTextTransform(identity_field, evidence_field), CharField()))
    rows = rows.alias(retained_native=observed).filter(
        Q(retained_native__regex=r"^[0-9a-f]{32}$") |
        Q(retained_native__regex=rf"^{source.dataset_observed_guid.hex}[0-9a-f]{{8}}$"),
        retained_native=normalized_guid(f"{ledger_field}__external_id"),
    )
    customer = _number(query, "customer")
    return rows.filter(customer_id=customer) if customer else rows


def _balance_results(snapshot, source, query, body):
    rows = _owned_rows(TallyCustomerOutstanding.objects.filter(snapshot=snapshot, company_id=source.company_id,
        signed_balance__isnull=False).alias(reported_currency=KeyTextTransform("currency", "source_evidence")).filter(
        currency=F("reported_currency"), currency__in=("INR", "USD")), source, "ledger", "source_evidence", "ledger_guid", query,
    ).select_related("customer", "ledger")
    if body["source"]["report"] == OUTSTANDING:
        rows = rows.filter(receivable_amount__isnull=False, credit_amount__isnull=False)
    search = query.get("search")
    if search:
        rows = rows.filter(ledger__name__icontains=search)
    return rows.order_by("pk"), lambda row: {
        "customer_id": row.customer_id, "ledger_id": row.ledger_id,
        "ledger_name": row.ledger.name, "party_type": row.ledger.party_type,
        "ledger_guid": row.source_evidence["ledger_guid"], "currency": row.currency,
        "signed_amount": format(row.signed_balance, ".2f"), "classification": row.source_evidence.get("balance_type"),
        "receivable": format(row.receivable_amount, ".2f") if row.receivable_amount is not None else None,
        "credit": format(row.credit_amount, ".2f") if row.credit_amount is not None else None,
        "opening_amount": row.source_evidence.get("opening_balance"),
        "on_account_receivable": row.source_evidence.get("on_account_receivable"),
        "on_account_credit": row.source_evidence.get("on_account_credit"),
        "report_scope": row.source_evidence.get("report_scope"),
    }


def _bill_results(snapshot, source, query):
    rows = TallyBillOutstanding.objects.filter(snapshot=snapshot)
    actual = snapshot.reconciliation[FINANCIAL]["protocol"] == actual_financial.PROTOCOL
    if actual:
        rows = rows.filter(source_identity=KeyTextTransform("snapshot_row_id", "source_evidence"))
    else:
        rows = rows.filter(source_evidence__company_guid=str(source.dataset_observed_guid)).alias(
            retained_bill=Concat(KeyTextTransform("ledger_guid", "source_evidence"), Value(":"),
                                 KeyTextTransform("bill_guid", "source_evidence"), output_field=CharField())).filter(
            source_identity=F("retained_bill"))
    rows = _owned_rows(rows, source, "ledger", "source_evidence", "ledger_guid", query).select_related("snapshot", "ledger")
    native = native_filter(query, "id")
    if native:
        _number(query, "customer", required=True)
        rows = rows.filter(source_evidence__bill_guid=native)
    search = query.get("search")
    if search:
        rows = rows.filter(bill_reference__icontains=search)

    def present(row):
        observed = bill_observation(row)
        return {**{key: observed.get(key) for key in ("ledger_guid", "bill_guid", "bill_reference", "bill_date", "due_date",
                  "due_date_status", "pending_amount", "currency", "status", "aging_status", "as_of", "native_bill_id",
                  "original_amount", "side")},
                "customer_id": row.customer_id, "ledger_id": row.ledger_id, "ledger_name": row.ledger.name,
                "aging_bucket": aging_bucket(observed) if observed["status"] == "PENDING" else None}

    return rows.order_by("pk"), present


def _voucher_results(snapshot, source, query):
    if snapshot.reconciliation[FINANCIAL]["protocol"] == actual_financial.PROTOCOL:
        return _actual_vouchers(snapshot, source, query)
    rows = _owned_rows(TallyVoucherVersion.objects.filter(run_id=snapshot.sync_run_id,
        voucher__company_id=source.company_id, voucher__connection=source, disposition="VERIFIED",
        evidence__company_guid=str(source.dataset_observed_guid),
    ).alias(frozen_voucher=KeyTextTransform("voucher_guid", "evidence")).filter(frozen_voucher=F("external_id")),
    source, "party_ledger", "evidence", "party_ledger_guid", query)
    native = native_filter(query, "id")
    version = _number(query, "version")
    if native:
        rows = rows.filter(external_id=native)
    if version:
        rows = rows.filter(pk=version)
    if period := period_filter(query, ()):
        rows = rows.alias(voucher_day=KeyTextTransform("voucher_date", "evidence")).filter(voucher_day__range=period)
    search = query.get("search")
    if search:
        rows = rows.filter(evidence__voucher_number__icontains=search)
    bill = native_filter(query, "bill")
    if bill:
        _number(query, "customer", required=True)
        # Only the bounded capture is inspected. Allocation identity and ownership were proved at publication.
        rows = [row for row in rows.order_by("pk") if any(a.get("bill_guid") == bill for a in voucher_observation(row)["allocations"])]
    else:
        rows = rows.order_by("pk")
    return rows, lambda row: {
        **voucher_observation(row), "customer_id": row.customer_id, "ledger_id": row.party_ledger_id,
        "voucher_id": row.voucher_id, "version_id": row.pk,
    }


def _actual_versions(snapshot, source, query):
    capture = snapshot.reconciliation[FINANCIAL]
    if query.get("bill"):
        raise ValidationError({"bill": "Use the source voucher allocations for this capture."})
    epoch = capture["source_epoch"]
    versions = actual_financial.retained_financial_versions(source.pk, snapshot.sync_run.workspace_revision, epoch).filter(
        run__company_id=source.company_id, run__source_snapshot_at__lte=snapshot.snapshot_at,
        run__snapshot__completed_at__lte=snapshot.completed_at, run__snapshot__reconciliation__verified=True,
        run__snapshot__reconciliation__financial_capture__dataset_id=source.dataset_id,
        evidence__company_guid=str(source.dataset_observed_guid), evidence__source_epoch=epoch,
    ).values("pk")
    rows = TallyVoucherVersion.objects.filter(pk__in=Subquery(versions), disposition="VERIFIED",
        voucher__company_id=source.company_id, voucher__connection=source)
    customer = _number(query, "customer")
    if customer:
        rows = _owned_rows(rows, source, "party_ledger", "evidence", "party_ledger_guid", query)
    if native := native_filter(query, "id", allow_compound=True):
        rows = rows.filter(external_id=native)
    if version := _number(query, "version"):
        rows = rows.filter(pk=version)
    if period := period_filter(query, ()):
        rows = rows.alias(voucher_day=KeyTextTransform("voucher_date", "evidence")).filter(voucher_day__range=period)
    if search := query.get("search"):
        rows = rows.filter(evidence__voucher_number__icontains=search)
    return rows.order_by("pk")


def _actual_vouchers(snapshot, source, query):
    return _actual_versions(snapshot, source, query), lambda row: {
        **{key: row.evidence.get(key) for key in ("voucher_guid", "voucher_number", "voucher_date", "voucher_type",
                                                "state", "accounting_effect", "postings", "invoice")},
        "version_id": row.pk, "customer_id": row.customer_id, "ledger_id": row.party_ledger_id,
    }


def _historical_document(snapshot, source, query):
    from .customer_ledger import _imported_invoice
    from .financial_baseline_review import ACTION
    from .voucher_classification import COMPONENT, category

    version = _number(query, "version", required=True)
    row = get_object_or_404(_actual_versions(snapshot, source, query).select_related("run__snapshot"), pk=version)
    evidence = row.evidence
    postings = evidence["postings"]
    party = evidence.get("party_ledger_guid")
    keys = {posting["ledger_guid"] for posting in postings} | {party}
    names = dict(TallyLedger.objects.filter(company_id=source.company_id, connection=source)
                 .annotate(native=Lower("external_id")).filter(native__in=keys).values_list("native", "name"))
    categories = TallyManagementAudit.objects.filter(company_id=source.company_id, connection=source, action=ACTION,
        details__component=COMPONENT, details__binding__epoch=evidence["source_epoch"],
        details__binding__workspace_revision=row.run.workspace_revision,
        created_at__lte=_cutoff(source),
    ).order_by("-pk").values_list("details__categories", flat=True).first() or {}
    kind = category(evidence["voucher_type"], categories)
    posted = evidence["accounting_effect"] == "POSTED"
    archived = row.run.snapshot.reconciliation
    observed = archived[FINANCIAL].get("authorization") == "enrolled_company"
    allocations = [allocation for posting in postings for allocation in posting["allocations"]
                   if posted and (observed or archived.get("allocation_evidence_held") is False)]
    ledger = names.get(party)
    currency = evidence.get("base_currency") or (postings[0]["currency"] if postings else None)
    document = {"business": {"name": source.name}, "customer": {"name": ledger}, "ledger_name": ledger,
        "category": kind, "currency": currency, "observed_at": row.run.source_snapshot_at,
        "source_detail_state": actual_financial.voucher_detail_state(evidence),
        **{key: evidence.get(key) for key in ("voucher_type", "voucher_number", "voucher_date", "state", "accounting_effect", "narration")},
        "reference": evidence.get("reference_number"), "item_lines": [], "allocations": allocations,
        "postings": [{"ledger_name": names.get(posting["ledger_guid"], "Ledger unavailable"),
                      "currency": posting["currency"] or currency, **(_tally_sides([posting]) if posted else {})}
                     for posting in postings],
        **({"allocation_coverage": "VOUCHER_OBSERVATIONS"} if observed and allocations else {}),
    }
    if "invoice" in evidence:
        document.update(_imported_invoice(evidence["invoice"], source.name, ledger, category=kind, has_postings=bool(postings)))
    return document


def _orders(request, company, source, body):
    if source.dataset.status != "ARCHIVED":
        raise NotFound()
    rows = Order.objects.filter(dataset=source.dataset, customer__dataset=source.dataset, customer__company=company
                               ).select_related("customer").order_by("-created_at", "-pk")
    if search := request.query_params.get("search"):
        rows = rows.filter(customer__name__icontains=search)
    response = _archive_page(request, body, rows, lambda row: {
        "id": row.pk, "customer": row.customer.name, "status": row.status, "created_at": row.created_at,
        "dispatched_at": row.dispatched_at, "lr_number": row.lr_number, "invoices": [],
    })
    items = {row["id"]: row for row in response.data["results"]}
    invoices = DispatchInvoice.objects.filter(dataset=source.dataset, customer__dataset=source.dataset,
        customer__company=company, original_order_id__in=items, dispatch_order__dataset=source.dataset
    ).values("original_order_id", "invoice_number", "total", "review_status").order_by("original_order_id", "sequence")
    for invoice in invoices:
        reference = invoice.pop("original_order_id")
        invoice["total"] = str(invoice["total"])
        items[reference]["invoices"].append(invoice)
    return response


def archived_financial_report(request, company, context):
    query = request.query_params
    part = query.get("part", "generations")
    body = {"workspace": f"{company.pk}:{context.event_scope or 'closed'}", "historical": True, "read_only": True}
    generations = _historical_generations(company)
    if part == "generations":
        if dataset := _number(query, "dataset"):
            generations = generations.filter(dataset_id=dataset)
        return _archive_page(request, body, generations, _generation)

    source = get_object_or_404(generations, pk=_number(query, "connection", required=True),
                               dataset_id=_number(query, "dataset", required=True))
    body["generation"] = _generation(source)
    if part == "orders":
        return _orders(request, company, source, body)
    component = query.get("component")
    if component not in (OUTSTANDING, BALANCE, HISTORY):
        raise ValidationError({"component": "Select the original financial report type."})
    captures = _capture_rows(source, component)
    body.update(component=component,
                latest_attempt=financial_attempt(captures.order_by("-sync_run__started_at", "-pk").first()))
    published = captures.filter(status__in=("COMPLETE", "SUPERSEDED"), sync_run__status__in=("COMPLETED", "SUPERSEDED"),
                                completed_at__lte=_cutoff(source), reconciliation__verified=True)
    now = timezone.now()
    if part == "captures":
        return _archive_page(request, body, published, lambda snap: {
            **provenance(snap, now), "capture_state": snap.status,
            "held_count": snap.reconciliation.get("held_count", 0),
        })
    capture = native_filter(query, "capture")
    if capture is None:
        raise ValidationError({"capture": "Select an original published capture."})
    snapshot = get_object_or_404(published, sync_run__sync_id=capture)
    body.update(source=provenance(snapshot, now), held_count=snapshot.reconciliation.get("held_count", 0))
    if (part == "voucher_document" and component == HISTORY
            and snapshot.reconciliation[FINANCIAL]["protocol"] == actual_financial.PROTOCOL):
        return Response({**body, "document": _historical_document(snapshot, source, query)})
    if part == "balances" and component in (OUTSTANDING, BALANCE):
        rows, present = _balance_results(snapshot, source, query, body)
    elif part == "bills" and component in (HISTORY, OUTSTANDING):
        rows, present = _bill_results(snapshot, source, query)
    elif part == "vouchers" and component == HISTORY:
        rows, present = _voucher_results(snapshot, source, query)
    else:
        raise NotFound()
    response = _archive_page(request, body, rows, present)
    if not response.data["count"] and (query.get("id") or query.get("version")):
        raise NotFound()
    return response


def _archive_page(request, body, rows, present):
    response = FinancialReports._page(request, body, rows)
    response.data["results"] = [present(row) for row in response.data["results"]]
    response.data["availability"] = "VERIFIED" if response.data["count"] else "UNAVAILABLE"
    return response
