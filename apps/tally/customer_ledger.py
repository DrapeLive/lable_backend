"""Customer statements from committed movement and balance evidence."""

from contextlib import contextmanager
from datetime import timedelta
from decimal import Decimal
from re import IGNORECASE, fullmatch, search

from django.contrib.auth import get_user_model
from django.core.cache import cache
from django.db.models import F, Q
from django.db.models.functions import Lower
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.agents.models import Agent
from apps.business.commercial_views import check_workspace
from apps.business.datasets import operating_context
from apps.customers.models import Customer

from .actual_financial import PROTOCOL, movement_without_details, voucher_detail_state
from .connection_lifecycle import master_record_id
from .customer_workflow import authorized_customers, imported_customer_agents
from .financial_capture import FINANCIAL, OUTSTANDING, financial_lines, financial_snapshots
from .financial_reporting import (
    BALANCE, FinancialPagination, FinancialReports, _movement_versions, _posted_snapshots,
    _posting_names, _report_member, _reporting_operation, _tally_sides, period_filter, provenance,
)
from .installed_regularization import VERIFIED as REGULARIZED
from .ledger_voucher_sync import PROFILE as LEDGER_VOUCHERS, browsing_history
from .models import TallyBillOutstanding, TallyInvoiceSyncAction, TallyLedger, TallyOutstandingSnapshot, TallySyncRun, TallyVoucherVersion
from .operating_scope import accounting
from .permissions import admin_company
from .services import SyncConflict, canonical_hash
from .voucher_classification import CATEGORIES, category as voucher_category, qualified_catalog
from .voucher_history import movement_evidence_for_report


PAYMENT_ACTIVITY = ("receipts", "payments")


def voucher_backfill_key(connection_id, workspace_revision):
    return f"tally-voucher-detail:{connection_id}:{workspace_revision}"


@contextmanager
def _ledger_scope(request, ledger_id):
    actor = request.user
    if actor.role == "ADMIN":
        company = admin_company(request)
    elif actor.role == "AGENT" and actor.brand_id and request.query_params.get("company") in (None, str(actor.brand_id)):
        company = actor.brand
    else:
        raise PermissionDenied()
    with _reporting_operation(company.pk, committed_snapshot=True) as (context, shared):
        actor = _report_member(get_user_model().objects.filter(pk=actor.pk, is_active=True, role=actor.role), shared)
        if actor is None or (actor.brand_id != company.pk and not (actor.role == "ADMIN" and actor.is_superuser)):
            raise PermissionDenied()
        check_workspace(request, context)
        ledger = get_object_or_404(
            accounting(TallyLedger.objects.all(), company).select_related("connection", "customer__agent__user"),
            pk=ledger_id, company=company, connection__company=company,
        )
        customer = ledger.customer
        expected = request.query_params.get("customer")
        if (expected is not None and expected != str(ledger.customer_id)
                or customer and (customer.tally_ledger_id != ledger.pk
                                 or not authorized_customers(actor, company_id=company.pk).filter(pk=customer.pk).exists())
                or actor.role == "AGENT" and (not customer or expected is None)):
            raise NotFound()
        yield company, actor, context, ledger


def _business(company):
    return {"name": company.name, "address": "\n".join(filter(None, (company.address_line1, company.address_line2))),
            "phone": company.phone, "email": company.email, "gstin": company.gst,
            "logo_path": company.logo.url if company.logo else None}


def _customer(company, context, ledger):
    customer = ledger.customer
    if customer is None:
        return {"name": ledger.name}
    agent = customer.agent if customer.source != "TALLY" else None
    if customer.source == "TALLY":
        owners = imported_customer_agents(Customer.objects.filter(pk=customer.pk), company.pk, context.dataset_id).get(customer.pk, set())
        if len(owners) == 1:
            agent = Agent.objects.select_related("user").filter(pk=next(iter(owners)), user__brand=company).first()
    return {"name": customer.name, "address": customer.address, "gstin": customer.gst,
            "agent": agent.user.get_full_name() or agent.user.username if agent and agent.is_active else None}


def _snapshots(request, company, ledger):
    snapshots = _posted_snapshots(company).filter(connection_id=ledger.connection_id)
    if getattr(request, "tally_recent_invoices_only", False):
        snapshots = snapshots.none()
    published = snapshots.filter(status="COMPLETE").select_related("sync_run").order_by("-snapshot_at", "-pk").first()
    if published is None:
        from .master_sync import active_actual_baseline

        baseline = active_actual_baseline()
        if baseline.get("restored_connector") is not True or baseline.get("connection") != ledger.connection_id:
            return snapshots.none(), None
        observed = TallyOutstandingSnapshot.objects.filter(company=company, connection_id=ledger.connection_id,
            sync_run__workspace_revision=operating_context(company.pk).provenance,
            sync_run__company=company, sync_run__connection_id=ledger.connection_id,
            sync_run__status__in=("COMPLETED", "SUPERSEDED"), status__in=("COMPLETE", "SUPERSEDED"),
            reconciliation__ledger_vouchers__dataset_id=ledger.connection.dataset_id,
            reconciliation__ledger_vouchers__epoch=baseline.get("epoch"),
            reconciliation__ledger_vouchers__company_guid=str(ledger.connection.dataset_observed_guid))
        latest = observed.filter(status="COMPLETE", sync_run__status="COMPLETED").select_related("sync_run").order_by("-snapshot_at", "-pk").first()
        return (browsing_history(observed), latest) if latest else (snapshots.none(), None)
    return snapshots.filter(
        reconciliation__financial_capture__source_epoch=published.reconciliation[FINANCIAL]["source_epoch"],
    ), published


def _ledger_versions(snapshots, ledger):
    key = master_record_id(ledger.external_id, str(ledger.connection.dataset_observed_guid))
    rows = _movement_versions(snapshots)
    if not key:
        return rows.none(), None
    return rows.filter(Q(evidence__postings__contains=[{"ledger_guid": key}]) | Q(evidence__party_ledger_guid=key)), key


def _installed_actions(ledger):
    if not ledger.customer_id:
        return TallyInvoiceSyncAction.objects.none()
    return TallyInvoiceSyncAction.objects.filter(
        Q(action=REGULARIZED, job__status="SYNCED", job__voucher_state="REGULAR_VERIFIED",
          details__voucher_id=F("job__reconciliation_details__voucher_id"))
        | Q(action="OPTIONAL_READBACK", job__status="OPTIONAL_PENDING", job__voucher_state="OPTIONAL_PENDING",
            details__report_sha256=F("job__reconciliation_details__report_sha256")),
        company_id=ledger.company_id, connection_id=ledger.connection_id, job__connection_id=ledger.connection_id,
        job__ledger=ledger, job__customer_id=ledger.customer_id, job__invoice__dataset_id=ledger.connection.dataset_id,
        job__reconciliation_details__verified=True,
    ).select_related("job", "job__invoice")


def _amount_text(value):
    return format(value, ".2f") if value is not None else None


def _balance_observations(request, company, ledger, capture, posted_currency, history):
    if BALANCE not in getattr(request, "tally_statement_components", {BALANCE}):
        return None, None
    balances = financial_snapshots(company, BALANCE).filter(
        connection_id=ledger.connection_id, reconciliation__verified=True, status="COMPLETE", sync_run__status="COMPLETED",
    )
    reconciled = _posted_snapshots(company).filter(connection_id=ledger.connection_id,
        reconciliation__reconciled_movement_ledgers__gt=0)
    observed = financial_lines(company, balances | reconciled).filter(ledger=ledger).select_related(
        "snapshot__sync_run").order_by("-snapshot__snapshot_at", "-pk").first()
    anchor = None
    if observed and capture:
        scope = observed.snapshot.reconciliation[FINANCIAL]
        as_of = scope.get("accounting_date")
        if (scope.get("source_epoch") == capture.get("source_epoch")
                and scope.get("period_start") == capture["period_start"]
                and observed.currency == posted_currency
                and observed.signed_balance is not None):
            report_end = capture["period_end"]
            carries_forward = False
            if as_of and as_of < report_end and (scope.get("movement_base") or scope.get("initial")
                                                 or scope["capture_type"] == BALANCE):
                # An independently reconciled full period ending on the witness date
                # can establish history. Later periods must extend it through reviewed deltas.
                carries_forward = not history.filter(snapshot_at__gt=observed.snapshot.snapshot_at).exclude(
                    reconciliation__financial_capture__period_end__lte=as_of,
                ).exclude(
                    reconciliation__financial_capture__has_key="movement_base", reconciliation__held_count=0,
                ).exists()
            if as_of == report_end or carries_forward:
                reported_opening = observed.source_evidence.get("opening_balance")
                if reported_opening is None:
                    latest_full = history.filter(snapshot_at__gt=observed.snapshot.snapshot_at).exclude(
                        reconciliation__financial_capture__has_key="movement_base",
                    ).order_by("-snapshot_at").values_list("snapshot_at", flat=True).first()
                    if latest_full and history.filter(snapshot_at__lt=latest_full).exists():
                        return observed, None
                anchor = (Decimal(reported_opening) if reported_opening is not None else None, observed.signed_balance, as_of)
    return observed, anchor


def _official_outstanding(request, company, ledger, revision):
    if OUTSTANDING not in getattr(request, "tally_statement_components", {OUTSTANDING}):
        return None, None
    from .ledger_outstandings import verified_inactive

    verified, source = verified_inactive(company, ledger.connection_id, revision, [ledger.external_id])
    if verified:
        return [source["capture_id"], source["accounting_as_of"]], {
            "amount": "0.00", "credit": "0.00", "overdue": "0.00", "currency": source["currency"],
            "as_of": source["accounting_as_of"], "on_account_receivable": "0.00", "on_account_credit": "0.00",
        }
    snapshots = financial_snapshots(company, OUTSTANDING).filter(
        connection_id=ledger.connection_id, status="COMPLETE", sync_run__status="COMPLETED",
        reconciliation__verified=True, reconciliation__financial_capture__protocol=PROTOCOL,
    ).filter(reconciliation__financial_capture__ledger_report__isnull=True)
    row = financial_lines(company, snapshots).filter(ledger=ledger).select_related("snapshot").first()
    if not row:
        return None, None
    if row.receivable_amount == row.credit_amount == 0 and not all(
        row.source_evidence.get(side) == "0.00" for side in ("on_account_receivable", "on_account_credit")
    ):
        return None, None
    as_of = row.snapshot.reconciliation[FINANCIAL].get("accounting_date")
    bills = TallyBillOutstanding.objects.filter(snapshot=row.snapshot, ledger=ledger, balance_type="DEBIT")
    overdue = None
    if as_of and not bills.filter(due_date__isnull=True).exists():
        overdue = sum(bills.filter(due_date__lt=as_of).values_list("pending_amount", flat=True), Decimal(0))
    return row.pk, {"amount": _amount_text(row.receivable_amount), "credit": _amount_text(row.credit_amount),
                    "overdue": _amount_text(overdue),
                    "currency": row.currency, "as_of": as_of,
                    **{key: row.source_evidence[key] for key in ("on_account_receivable", "on_account_credit")
                       if key in row.source_evidence}}


def _statement(request, company, actor, context, ledger):
    query = request.query_params
    export = query.get("export") == "statement"
    mirror = query.get("mirror")
    if mirror not in (None, "index", "rows") or mirror and export:
        raise ValidationError("Choose a supported ledger response.")
    keys = set()
    if mirror == "rows":
        keys = set(query.getlist("key"))
        if (not query.get("version") or not 1 <= len(keys) <= 50
                or any(not fullmatch(r"(?:capture|installed):[0-9]{1,18}", key) for key in keys)):
            raise ValidationError("Choose up to 50 rows in the current ledger revision.")
    snapshots, published = _snapshots(request, company, ledger)
    observed = published.reconciliation.get(LEDGER_VOUCHERS) if published else None
    capture = published.reconciliation.get(FINANCIAL, observed) if published else None
    source = ({"capture_id": str(published.sync_run.sync_id), "published_at": published.completed_at,
               "provider_observation": True} if observed else provenance(published, timezone.now()) if published else None)
    dates = period_filter(query, ())
    end_default = timezone.localdate()
    start, end = dates or ((capture["period_start"], capture["period_end"]) if capture
                           else ((end_default - timedelta(days=29)).isoformat(), end_default.isoformat()))
    versions, native = _ledger_versions(snapshots, ledger)
    covered = bool(capture and native and capture["period_start"] <= start <= end <= capture["period_end"])
    held = published and TallyVoucherVersion.objects.filter(run_id=published.sync_run_id, disposition="HELD").exists()
    complete = covered and not observed and not held
    books = (observed or {}).get("books_opening") or {}
    books_opening = books.get("amounts", {}).get(native)
    currency = capture.get("base_currency") if capture else None
    versions = versions.filter(evidence__voucher_date__range=(capture["period_start"], capture["period_end"])) if capture else versions.none()
    targeted = observed and mirror == "rows"
    display_versions = versions.filter(voucher_id__in=[int(key.split(":")[1]) for key in keys
                                                       if key.startswith("capture:")]) if targeted else versions
    evidence_rows = list(display_versions.annotate(report_evidence=movement_evidence_for_report()
        ).order_by("evidence__voucher_date", "voucher_id").values_list(
        "voucher_id", "pk", "external_id", "report_evidence",
    ))
    if not currency:
        units = {p["currency"] for _, _, _, ev in evidence_rows if ev["accounting_effect"] == "POSTED"
                 for p in ev["postings"] if p["ledger_guid"] == native}
        currency = next(iter(units)) if len(units) == 1 else None
    latest, anchor = _balance_observations(request, company, ledger, None if observed else capture, currency, snapshots)
    voucher_types = qualified_catalog(ledger.connection)
    categories = voucher_types.get("categories", {})
    outstanding_id, outstanding = _official_outstanding(request, company, ledger, context.provenance)
    actions = list(_installed_actions(ledger).filter(job__tally_voucher_date__range=(start, end)))
    captured_states = {native_id: evidence["state"] for _, _, native_id, evidence in evidence_rows}
    if targeted and actions:
        action_ids = {action.job.tally_voucher_identifier for action in actions}
        captured_states.update(versions.filter(external_id__in=action_ids - captured_states.keys())
                               .values_list("external_id", "evidence__state"))
    actions = [a for a in actions if _supplements_capture(
        a, captured_states.get(a.job.tally_voucher_identifier), published,
    )]
    supplemented = any(a.action == REGULARIZED for a in actions)
    if supplemented:
        complete = False
    superseded = {a.job.tally_voucher_identifier for a in actions}
    version = canonical_hash([source and source["capture_id"], latest and latest.pk, outstanding_id, start, end, voucher_types.get("run"),
                              sorted(a.pk for a in actions)])
    if (query.get("version") is not None and query["version"] != version or export and not query.get("version")):
        raise SyncConflict("The ledger changed. Refresh it before sharing or loading more transactions.")
    if export and not complete:
        raise ValidationError("Choose dates fully covered by a verified voucher report before sharing the ledger.")

    synced_totals = bool(observed and covered and not held and not supplemented)
    totals = [Decimal(0), Decimal(0)]
    derived_opening = False
    if not anchor and complete and isinstance(outstanding_id, list) and end <= outstanding["as_of"]:
        anchor = (Decimal(0), Decimal(0), outstanding["as_of"])
    if anchor and complete and anchor[0] is None:
        reported_date = anchor[2]
        net = sum((Decimal(posting["amount"]) for _, _, _, evidence in evidence_rows
                   if evidence["accounting_effect"] == "POSTED" and evidence["voucher_date"] <= reported_date
                   for posting in evidence["postings"] if posting["ledger_guid"] == native), Decimal(0))
        anchor = (anchor[1] - net, anchor[1], reported_date)
        derived_opening = True
    opening = anchor[0] if anchor and complete else None
    closing = opening
    running = opening
    rows = []
    for pk, revision, native_id, evidence in evidence_rows:
        posted = evidence["accounting_effect"] == "POSTED"
        own = [p for p in evidence["postings"] if p["ledger_guid"] == native]
        unit = evidence.get("base_currency") or next((p["currency"] for p in own), None)
        sides = _tally_sides(own) if posted else {}
        d, c = (Decimal(sides["debit"]), Decimal(sides["credit"])) if posted else (Decimal(0), Decimal(0))
        day = evidence["voucher_date"]
        if running is not None:
            running += c - d
            if day < start:
                opening = running
            if day <= end:
                closing = running
        if start <= day <= end and native_id not in superseded:
            if evidence["accounting_effect"] == "UNKNOWN" or (posted and not own):
                synced_totals = False
            totals[0] += d
            totals[1] += c
            rows.append({"id": pk, "version": revision, "kind": "capture", "state": evidence["state"],
                         "accounting_effect": evidence["accounting_effect"],
                         "category": voucher_category(evidence["voucher_type"], categories), "currency": unit, **sides,
                         "balance": _amount_text(running) if posted else None,
                         **{key: evidence[key] for key in ("voucher_type", "voucher_date", "voucher_number")},
                         "reference_number": evidence["reference_number"] if actor.role == "ADMIN" else "",
                         "_ledgers": evidence if actor.role == "ADMIN" else None})
    if anchor is None or running != anchor[1]:
        opening = closing = None
        for row in rows:
            row["balance"] = None
    latest_scope = latest.snapshot.reconciliation[FINANCIAL] if latest else {}
    reported_closing = bool(anchor is None and complete and latest and currency == latest.currency
        and capture.get("source_epoch") and latest_scope.get("source_epoch") == capture["source_epoch"]
        and latest_scope.get("accounting_date") == end and latest.signed_balance is not None)
    if (reported_closing and published.snapshot_at > latest.snapshot.snapshot_at
            and snapshots.filter(snapshot_at__lt=published.snapshot_at).exists()):
        # A later movement publication needs a new reported closing or an opening that reconciles.
        reported_closing = False
    if reported_closing:
        closing = latest.signed_balance
    observed_opening = books_opening is not None and start == books["as_of"]
    if observed_opening:
        opening = Decimal(books_opening)
    for action in actions:
        job, regular = action.job, action.action == REGULARIZED
        readback = _readback(action)
        rows.append({"id": job.reconciliation_details["voucher_id"], "version": action.pk, "kind": "installed",
                     "category": "sales", "state": "REGULAR" if regular else "OPTIONAL", "currency": "INR",
                     "voucher_date": job.tally_voucher_date.isoformat(), "voucher_number": readback["voucher_number"],
                     "voucher_type": readback["accounting"]["voucher_type"], "reference_number": job.invoice_number,
                     "debit": readback["accounting"]["total"] if regular else None, "balance": None})
    rows.sort(key=lambda row: (row["voucher_date"], row["id"]), reverse=not export)
    category, search = query.get("category"), query.get("search", "").strip().casefold()
    if category not in (None, "all", "other", "payment_activity", *set(CATEGORIES.values())) or len(search) > 100:
        raise ValidationError("Choose a supported voucher type and a search of up to 100 characters.")
    if mirror == "rows":
        rows = [row for row in rows if _mirror_key(row) in keys]
    elif not export and not mirror:
        categories = PAYMENT_ACTIVITY if category == "payment_activity" else (category,)
        rows = [row for row in rows if (category in (None, "all") or row["category"] in categories)
                and any(search in row[k].casefold() for k in ("voucher_number", "voucher_type", "reference_number"))]
    paginator = FinancialPagination()
    page = rows if export or mirror else paginator.paginate_queryset(rows, request)
    names = _posting_names(company, ledger.connection_id, (row["_ledgers"] for row in page
                                                           if row.get("_ledgers"))) if actor.role == "ADMIN" else {}
    for row in page:
        ledger_evidence = row.pop("_ledgers", None)
        counterparties = {names[p["ledger_guid"]] for p in ledger_evidence["postings"]
                          if p["ledger_guid"] != native and p["ledger_guid"] in names} if ledger_evidence else set()
        row["particulars"] = ", ".join(sorted(counterparties)) or ledger.name
    syncing = TallySyncRun.objects.filter(company=company, connection_id=ledger.connection_id,
                                          workspace_revision=context.provenance, status="RUNNING").exists()
    body = {"version": version, "source": source, "period": {"from": start, "to": end}, "complete": complete,
            "sync_running": syncing,
            "business": _business(company), "customer": _customer(company, context, ledger), "ledger_name": ledger.name,
            "summary": {"currency": currency, "opening": _amount_text(opening), "closing": _amount_text(closing),
                        "closing_basis": ("TALLY_REPORTED" if reported_closing or
                                          (derived_opening and closing is not None and latest_scope.get("accounting_date") == end)
                                          else None),
                        "opening_basis": ("TALLY_BOOKS" if observed_opening else
                                          "RECONCILED_FROM_CLOSING" if derived_opening and opening is not None else None),
                        "books_opening": books_opening,
                        "books_opening_as_of": books.get("as_of") if books_opening is not None else None,
                        "debit": _amount_text(totals[0]) if (complete and currency) or synced_totals else None,
                        "credit": _amount_text(totals[1]) if (complete and currency) or synced_totals else None,
                        "totals_basis": "SYNCED_VOUCHERS" if synced_totals else None,
                        "latest_closing": _amount_text(latest.signed_balance) if latest else None,
                        "latest_currency": latest.currency if latest else None,
                        "latest_as_of": latest_scope.get("accounting_date"),
                        "latest_published_at": latest.snapshot.sync_run.completed_at if latest else None,
                        "outstanding": outstanding}}
    if mirror:
        manifest = [{"key": _mirror_key(row), "revision": canonical_hash(row)} for row in page]
        if mirror == "rows":
            return Response({"version": version, "rows": [{**item, "record": row} for item, row in zip(manifest, page)]})
        marker = canonical_hash(manifest)
        if marker == query.get("known"):
            return Response({**body, "marker": marker, "unchanged": True})
        return Response({**body, "marker": marker, "index": manifest})
    if export:
        return Response({**body, "results": page})
    result = paginator.get_paginated_response(page)
    result.data.update(body)
    return result


def _mirror_key(row):
    return f"{row['kind']}:{row['id']}"


def _readback(action):
    return (action.details["readback"] if action.action == REGULARIZED
            else action.job.reconciliation_details["creation_readback"])


def _supplements_capture(action, state, published):
    return state is None or (
        state == "OPTIONAL" and action.action == REGULARIZED and action.created_at > published.snapshot_at
    )


def _invoice_decimal(text):
    return Decimal(text) if fullmatch(r"[+-]?[0-9]{1,16}(?:\.[0-9]{1,2})?", text) else None


def _voucher_item_lines(evidence):
    rows = []
    for item in evidence.get("item_lines", []):
        quantity = item["billed_quantity"] or item["actual_quantity"]
        match = fullmatch(r"([+-]?[0-9]+(?:\.[0-9]+)?)\s+([^+\d=]+)", quantity)
        rows.append({**item,
                     "quantity_pieces": format(Decimal(match[1]).normalize(), "f") if match else quantity,
                     "unit": match[2].strip() if match else "",
                     "rate": _amount_text(_invoice_decimal(item["source_rate"].split("/", 1)[0].strip())),
                     "amount": _amount_text(_invoice_decimal(item["source_amount"]))})
    return rows


def _imported_invoice(source, company_name, ledger_name, *, category="sales", has_postings=True):
    items = _voucher_item_lines(source)
    party = [row for row in source["ledger_lines"] if row["is_party"]]
    if not party:
        party = [row for row in source["ledger_lines"] if row["ledger"] == ledger_name]
    party_amount = _invoice_decimal(party[0]["amount"]) if len(party) == 1 else None
    direction = -1 if party_amount is not None and party_amount > 0 else 1
    tax, rounding, particulars = [], [], []
    for row in source["ledger_lines"]:
        if row in party or (items and row.get("represented_by_items")):
            continue
        name = row["ledger"]
        amount = _invoice_decimal(row["amount"])
        label_rate = search(r"([0-9]+(?:\.[0-9]+)?)\s*%", name)
        native_rate = _invoice_decimal(row["tax_rate"])
        entry = {"ledger": name, "amount": _amount_text(direction * amount if amount is not None else None),
                 "source_amount": row["amount"]}
        if fullmatch(r"round(?:ing|[\s-]*off)(?:\s+.*)?", name, IGNORECASE):
            rounding.append(entry)
        elif native_rate or search(r"\b(?:[ics]gst|utgst|cess|vat)\b|^tax\b|^gst\s*@", name, IGNORECASE):
            tax.append({**entry, "rate": str(native_rate) if native_rate else label_rate[1] if label_rate else None})
        else:
            particulars.append(entry)
    mode = source["entry_mode"]
    invoice_type = category in {"sales", "purchases", "credit_notes", "debit_notes"}
    accounting_only = invoice_type and not items and "item invoice" not in mode.casefold()
    charges = particulars if items else []
    subtotal_lines = items or (particulars if accounting_only else [])
    totals = {}
    if party_amount is not None:
        totals["total"] = _amount_text(abs(party_amount))
    if subtotal_lines and all(line["amount"] is not None for line in subtotal_lines):
        subtotal = sum(Decimal(line["amount"]) for line in subtotal_lines) * (direction if items else 1)
        adjustments = tax + rounding + charges
        # Some exports also repeat the item sales ledger directly. Report an invoice subtotal
        # only when the displayed lines and adjustments agree with the original party total.
        if ("total" not in totals or all(line["amount"] is not None for line in adjustments)
                and subtotal + sum(Decimal(line["amount"]) for line in adjustments) == Decimal(totals["total"])):
            totals["subtotal"] = _amount_text(subtotal)
    units = {line["unit"] for line in items}
    total_quantity = None
    if len(units) == 1 and "" not in units:
        quantity = sum(Decimal(line["quantity_pieces"]) for line in items)
        total_quantity = f"{format(quantity.normalize(), 'f')} {next(iter(units))}"
    source_particulars = [{"ledger": row["ledger"], "source_amount": row["amount"]} for row in source["ledger_lines"]]
    return {
        "business": {"name": company_name},
        "customer": {"name": source["party_name"] or ledger_name, "address": source["party_address"], "gstin": source["party_gstin"]},
        "voucher_format": mode, "voucher_class": source["voucher_class"], "narration": source["narration"],
        "source_item_detail": True, "item_lines": items, "taxes": tax, "rounding": rounding, "charges": charges,
        "particulars": particulars if accounting_only else source_particulars if not items and not has_postings else [],
        "totals": totals, "total_quantity": total_quantity,
    }


def _voucher_document(request, company, actor, context, ledger, voucher_id):
    query = request.query_params
    version = query.get("version", "")
    if not version.isascii() or not version.isdigit() or len(version) > 18 or query.get("kind") not in ("capture", "installed"):
        raise NotFound()
    document = {"business": {"name": ledger.connection.name}, "customer": _customer(company, context, ledger),
                "ledger_name": ledger.name, "item_lines": [], "postings": [], "allocations": []}
    snapshots, published = _snapshots(request, company, ledger)
    versions, native = _ledger_versions(snapshots, ledger)
    if query["kind"] == "installed":
        action = _installed_actions(ledger).filter(pk=version, job__reconciliation_details__voucher_id=voucher_id).first()
        captured = versions.filter(voucher_id=voucher_id).values_list("evidence__state", flat=True).first()
        if action is None or not _supplements_capture(action, captured, published):
            raise SyncConflict("This invoice version changed. Refresh the ledger to open the current voucher.")
        readback = _readback(action)
        facts = readback["accounting"]
        regular = action.action == REGULARIZED
        summary = {**document, "category": "sales", "state": "REGULAR" if regular else "OPTIONAL",
                "voucher_type": facts["voucher_type"], "voucher_number": readback["voucher_number"],
                "voucher_date": facts["invoice_date"], "observed_at": action.created_at,
                "invoice_reference": action.job.invoice_number, "currency": "INR"}
        if actor.role == "AGENT":
            return {**summary, "source_detail_state": "RESTRICTED",
                    "postings": [{"ledger_name": ledger.name, "debit": facts["total"]}] if regular else []}
        return {**summary, "source_detail_state": "AVAILABLE", "order_reference": str(action.job.order_id),
                "item_lines": facts["lines"] if facts["representation"] == "INVENTORY" else [],
                "particulars": ([{"ledger": facts["sales_ledger"], "amount": facts["subtotal"]}]
                                if facts["representation"] == "ACCOUNTING" else []),
                "postings": [{"ledger_name": facts["ledger_name"], "debit": facts["total"]},
                             {"ledger_name": facts["sales_ledger"], "credit": facts["subtotal"]},
                             *({"ledger_name": tax["ledger"], "credit": tax["amount"]} for tax in facts["tax_allocations"])],
                "totals": {key: facts[key] for key in ("subtotal", "discount", "total", "tax")},
                "taxes": facts["tax_allocations"]}
    voucher_versions = versions.select_related("run__snapshot").filter(voucher_id=voucher_id)
    row = voucher_versions.filter(pk=version).first()
    if row is None:
        row = voucher_versions.first()
        if row is None:
            raise NotFound()
        previous = TallyVoucherVersion.objects.filter(pk=version, voucher_id=voucher_id,
            run__snapshot__in=snapshots).values_list("evidence", flat=True).first()
        if (not previous or voucher_detail_state(previous) == "AVAILABLE" or "invoice" not in row.evidence
                or movement_without_details(previous) != movement_without_details(row.evidence)):
            raise SyncConflict("This voucher changed. Refresh the ledger to open the current version.")
    evidence = row.evidence
    if evidence["state"] == "OPTIONAL" and _installed_actions(ledger).filter(
        action=REGULARIZED, job__tally_voucher_identifier=row.external_id, created_at__gt=published.snapshot_at,
    ).exists():
        raise SyncConflict("This voucher was regularized. Refresh the ledger to open its current version.")
    postings = evidence["postings"]
    safe = actor.role == "ADMIN"
    names = _posting_names(company, ledger.connection_id, [evidence]) if safe else {native: ledger.name}
    if not safe:
        postings = [p for p in postings if p["ledger_guid"] == native]
    reconciliation = row.run.snapshot.reconciliation
    observed_allocations = reconciliation.get(FINANCIAL, {}).get("authorization") == "enrolled_company"
    eligible_allocations = evidence["accounting_effect"] == "POSTED" and (
        observed_allocations or reconciliation.get("allocation_evidence_held") is False
    )
    allocations = [a for post in postings for a in post["allocations"]
                   if eligible_allocations and (actor.role == "ADMIN" or post["ledger_guid"] == native)]
    category = voucher_category(evidence["voucher_type"], qualified_catalog(ledger.connection).get("categories", {}))
    detail_state = voucher_detail_state(evidence) if safe else "RESTRICTED"
    if detail_state == "PENDING":
        cache.set(voucher_backfill_key(ledger.connection_id, context.provenance), row.external_id, 3600)
    receipt = (_tally_sides(postings)["debit"] if category == "receipts"
               and evidence["accounting_effect"] == "POSTED" and postings == evidence["postings"] else None)
    bank_ledger = None
    if not safe and category == "receipts" and evidence["accounting_effect"] == "POSTED":
        receipt = _amount_text(abs(sum(Decimal(post["amount"]) for post in postings))) if postings else None
    if safe and receipt is not None:
        debit_keys = {post["ledger_guid"] for post in postings if Decimal(post["amount"]) < 0}
        bank_names = accounting(TallyLedger.objects.all(), company).alias(native=Lower("external_id")).filter(
            native__in=debit_keys, connection_id=ledger.connection_id,
            parent_group__connection_id=ledger.connection_id, parent_group__company=company,
            parent_group__name__in=("Bank Accounts", "Bank OD A/c", "Cash-in-Hand"),
        ).order_by("name").values_list("name", flat=True).distinct()
        bank_ledger = ", ".join(bank_names) or None
    party_name = names.get(evidence.get("party_ledger_guid"), ledger.name)
    invoice = (_imported_invoice(evidence["invoice"], ledger.connection.name, party_name,
                                category=category, has_postings=bool(postings)) if safe and "invoice" in evidence else {})
    if (invoice and bank_ledger and debit_keys == {evidence["party_ledger_guid"]}
            and {post["ledger_guid"] for post in postings if Decimal(post["amount"]) > 0} == {native}):
        # In receipt exports Tally may designate the receiving bank as its party.
        # A single credit to the opened ledger identifies the payer in this view.
        invoice["customer"] = {**document["customer"], "name": ledger.name}
    return {**document, **{key: evidence[key] for key in ("voucher_type", "voucher_number", "voucher_date", "state")},
            "accounting_effect": evidence["accounting_effect"],
            "category": category, "observed_at": row.run.source_snapshot_at,
            "receipt_amount": receipt, "bank_ledger": bank_ledger,
            "currency": evidence.get("base_currency") or (postings[0]["currency"] if postings else None),
            "reference": evidence["reference_number"] if safe else None,
            "item_lines": _voucher_item_lines(evidence) if safe else [],
            "voucher_format": evidence.get("entry_mode") or evidence.get("persisted_view") if safe else None,
            "source_item_detail": safe and "item_lines" in evidence,
            "source_detail_state": detail_state,
            "narration": evidence.get("narration") if safe else None,
            "postings": [{"ledger_name": names.get(post["ledger_guid"], "Ledger unavailable"),
                          "currency": post["currency"] or evidence.get("base_currency"),
                          **(_tally_sides([post]) if evidence["accounting_effect"] == "POSTED" else {})} for post in postings],
            "allocations": allocations,
            **({"allocation_coverage": "VOUCHER_OBSERVATIONS"} if observed_allocations and allocations else {}),
            **invoice}


class CustomerLedgerStatementView(FinancialReports, APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, ledger_id):
        with _ledger_scope(request, ledger_id) as (company, actor, context, ledger):
            return _statement(request, company, actor, context, ledger)


class CustomerVoucherDocumentView(FinancialReports, APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request, ledger_id, voucher_id):
        with _ledger_scope(request, ledger_id) as (company, actor, context, ledger):
            return Response(_voucher_document(request, company, actor, context, ledger, voucher_id))
