"""Supplier statements built from independently sealed synthetic financial captures."""

from collections import defaultdict
from datetime import UTC, date
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db.models import F, Q
from django.shortcuts import get_object_or_404
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.business.commercial_views import check_workspace
from .financial_capture import FINANCIAL, OUTSTANDING, SUPPLIER_PAYABLES, financial_snapshots
from .financial_reporting import (FinancialPagination, FinancialReports, _report_member, _reporting_operation,
                                  aging_bucket, bill_settlements, provenance, scoped_settlement_observations, voucher_observation)
from .models import TallyBillOutstanding, TallyCustomerOutstanding, TallyLedger
from .operating_scope import operational_connections
from .permissions import IsTallyAdmin, admin_company


AMOUNTS = ("gross_payable", "gross_debit", "on_account_payable", "on_account_debit")
CATEGORIES = {"PURCHASE", "PAYMENT", "CREDIT_NOTE", "DEBIT_NOTE", "RECEIPT"}


def require_reference(connection, revision, capture, data):
    approved = getattr(settings, "TALLY_SYNTHETIC_SUPPLIER_REFERENCE", {})
    scope = {
        "brand": connection.company_id, "connection": connection.pk, "dataset": connection.dataset_id,
        "revision": revision, "company_guid": str(capture["company_guid"]),
        "source_snapshot_at": data["source_snapshot_at"].astimezone(UTC).isoformat(),
        "envelope_sha256": capture["envelope_sha256"],
        **{key: capture[key] for key in ("period_start", "period_end", "accounting_date", "bill_count", "voucher_categories")},
    }
    if (not isinstance(approved, dict) or approved.get("scope") != scope
            or set(capture["voucher_categories"]) != CATEGORIES
            or data["total_ledger_count"] > 100000
            or not isinstance(approved.get("ledger_pages"), list)
            or len(approved["ledger_pages"]) != data["expected_batches"]
            or not isinstance(approved.get("voucher_pages"), list)
            or len(approved["voucher_pages"]) != data["expected_voucher_batches"]):
        raise PermissionDenied("An independent reference for this complete synthetic supplier capture is required.")
    return approved


def require_supplier(ledger):
    if ledger.party_type != "SUPPLIER" or ledger.customer_id or ledger.is_customer:
        raise ValidationError("Evidence must use an unambiguous supplier ledger.")


def validate_balance(row):
    if (not set(AMOUNTS + ("opening_balance",)).issubset(row)
            or row["gross_debit"] - row["gross_payable"] != row["amount"]
            or row["on_account_payable"] > row["gross_payable"]
            or row["on_account_debit"] > row["gross_debit"]):
        raise ValidationError("The independently reported supplier totals do not reconcile to its signed closing balance.")


def _population(company_id, connection_id):
    return TallyLedger.objects.filter(company_id=company_id, connection_id=connection_id, party_type="SUPPLIER",
        is_customer=False, customer__isnull=True, parent_group__company_id=company_id, parent_group__connection_id=connection_id)


def reconcile_supplier_capture(run, snapshot, capture, rows):
    from .voucher_history import _allocations, _staged, _validate_allocations

    approved = require_reference(run.connection, run.workspace_revision, capture, {
        "source_snapshot_at": run.source_snapshot_at, "expected_batches": run.expected_batches,
        "total_ledger_count": run.total_ledger_count, "expected_voucher_batches": run.expected_voucher_batches,
    })
    for receipts, reference in ((run.batches, "ledger_pages"), (run.voucher_batches, "voucher_pages")):
        if list(receipts.order_by("batch_index").values_list("payload_hash", flat=True)) != approved[reference]:
            raise ValidationError("Staged supplier receipts differ from the independent reference.")
    owners = {row.ledger_id: row for row in rows}
    if owners.keys() != set(_population(run.company_id, run.connection_id).values_list("pk", flat=True)):
        raise ValidationError("Supplier evidence must cover the whole current supplier population.")

    versions = _staged(run, load_relations=False)
    bills = {bill.source_identity: bill for bill in snapshot.bills.all()}
    if len(bills) != capture["bill_count"]:
        raise ValidationError("The supplier bill census is incomplete.")
    activity = defaultdict(Decimal)
    allocated = defaultdict(Decimal)
    originated = set()
    for version in versions:
        data = version.evidence
        owner = owners.get(version.party_ledger_id)
        if not owner or version.customer_id or owner.currency != data["currency"] or version.disposition != "VERIFIED":
            raise ValidationError("Supplier movements must have verified detail and use the ledger reporting currency.")
        if data["state"] == "REGULAR":
            party = next(post for post in data["postings"] if post["ledger_guid"] == data["party_ledger_guid"])
            activity[version.party_ledger_id] += Decimal(party["amount"])
            for allocation in _allocations(data):
                if bill_guid := allocation.get("bill_guid"):
                    identity = f"{data['party_ledger_guid']}:{bill_guid}"
                    allocated[identity] += Decimal(allocation["amount"])
                    if allocation["classification"] == "NEW_BILL":
                        if identity in originated:
                            raise ValidationError("A supplier bill has more than one original allocation.")
                        originated.add(identity)
    _validate_allocations(versions, bills, {})

    pending = defaultdict(lambda: [Decimal(0), Decimal(0)])
    period_start = date.fromisoformat(capture["period_start"])
    for bill in bills.values():
        owner = owners.get(bill.ledger_id)
        if not owner or bill.customer_id or owner.currency != bill.source_evidence["currency"] or not bill.bill_date:
            raise ValidationError("Supplier bills require their original bill date, ledger and reporting currency.")
        if bill.bill_date >= period_start and (bill.source_identity not in originated
                                               or allocated[bill.source_identity] != bill.pending_amount):
            raise ValidationError("In-period supplier bills must reconcile to their original allocation and settlements.")
        debit, payable = pending[bill.ledger_id]
        pending[bill.ledger_id] = [debit + max(bill.pending_amount, 0), payable + max(-bill.pending_amount, 0)]
    for key, row in owners.items():
        evidence = row.source_evidence
        debit, payable = pending[key]
        if (row.customer_id or Decimal(evidence["opening_balance"]) + activity[key] != row.signed_balance
                or debit + Decimal(evidence["on_account_debit"]) != Decimal(evidence["gross_debit"])
                or payable + Decimal(evidence["on_account_payable"]) != Decimal(evidence["gross_payable"])):
            raise ValidationError("Supplier opening, movements, closing or independently observed pending totals disagree.")
    return {"voucher_count": len(versions), "bill_count": len(bills)}


def _ledger_row(row):
    return {"id": row.ledger_id, "name": row.ledger.name, "currency": row.currency,
            "opening": row.source_evidence["opening_balance"], "closing": str(row.signed_balance),
            **{key: row.source_evidence[key] for key in AMOUNTS}}


def _bill_row(row, as_of):
    payable = row.pending_amount < 0
    aging = aging_bucket({"as_of": as_of.isoformat(), "due_date": row.due_date.isoformat() if row.due_date else None,
                          "aging_status": "VERIFIED" if row.due_date else "UNVERIFIED"}) if payable else None
    return {**row.source_evidence, "pending_amount": str(row.pending_amount),
            "status": "PAYABLE" if payable else "DEBIT" if row.pending_amount else "SETTLED", "aging_bucket": aging}


def retained_supplier_rows(company, context, connection_id, population, selected, tracking):
    """Read the same verified supplier evidence as the live report in a bounded cohort."""
    from .actual_financial import HISTORY, LEDGER_BALANCE
    from .ledger_outstandings import report_dependencies, scoped_report_date, verified_inactive

    if not selected:
        return []
    ids = [row.pk for row in selected]
    now = timezone.now()
    published = financial_snapshots(company, SUPPLIER_PAYABLES).filter(
        connection_id=connection_id, status="COMPLETE", sync_run__status="COMPLETED", reconciliation__verified=True,
    ).select_related("sync_run").order_by("-snapshot_at", "-pk").first()
    if published:
        full = published.customer_outstandings.filter(customer__isnull=True, company=company)
        if full.exclude(ledger__in=population).exists() or population.exclude(pk__in=full.values("ledger_id")).exists():
            published = None
    signed = TallyCustomerOutstanding.objects.filter(company=company, ledger_id__in=ids, customer__isnull=True,
        snapshot__connection_id=connection_id).select_related("ledger", "snapshot__sync_run")
    snapshots = financial_snapshots(company, None, include_movements=True).filter(
        connection_id=connection_id, status__in=("COMPLETE", "SUPERSEDED"),
        sync_run__status__in=("COMPLETED", "SUPERSEDED"), reconciliation__verified=True,
    )
    scoped = snapshots.filter(reconciliation__financial_capture__capture_type=OUTSTANDING,
                              reconciliation__financial_capture__ledger_report=True)
    balances = snapshots.filter(reconciliation__financial_capture__capture_type__in=(LEDGER_BALANCE, HISTORY))
    latest = lambda rows: rows.order_by("ledger_id", "-snapshot__snapshot_at", "-pk").distinct("ledger_id")
    reports = {row.ledger_id: row for row in latest(signed.filter(snapshot__in=scoped))}
    balances_by_ledger = {row.ledger_id: row for row in latest(signed.filter(snapshot__in=balances, signed_balance__isnull=False))}
    if published:
        reports.update({row.ledger_id: row for row in signed.filter(snapshot=published)})
    zeros, zero_source = verified_inactive(company, connection_id, context.provenance,
                                           [ledger.external_id.lower() for ledger in selected])
    report_ids = {(row.snapshot_id, ledger) for ledger, row in reports.items()}
    bills = TallyBillOutstanding.objects.filter(snapshot_id__in={pair[0] for pair in report_ids},
        ledger_id__in=ids, customer__isnull=True).order_by("due_date", "pk")
    bill_counts = defaultdict(int)
    bill_rows = defaultdict(list)
    for bill in bills.iterator(chunk_size=200):
        if (bill.snapshot_id, bill.ledger_id) not in report_ids:
            continue
        bill_counts[bill.ledger_id] += 1
        if len(bill_rows[bill.ledger_id]) < 200:
            bill_rows[bill.ledger_id].append(bill)

    dependencies = {}
    output = []
    for ledger in selected:
        native = ledger.external_id.lower()
        observation = tracking.get(native, {}).get("bill_wise")
        mode = "BILL_WISE" if observation is True else "NON_BILL_WISE" if observation is False else "UNKNOWN"
        overview = {"availability": "UNAVAILABLE", "coverage": "UNAVAILABLE", "bill_tracking": mode}
        current = reports.get(ledger.pk)
        balance = balances_by_ledger.get(ledger.pk)
        bills = []
        count = None
        if balance:
            overview["ledger_balance"] = SupplierPayablesView.balance_observation(balance)
        if native in zeros:
            overview.update(availability="VERIFIED", coverage="COMPLETE", bill_tracking="BILL_WISE",
                            verified_zero_bills=zero_source, source=zero_source,
                            ledger={"id": ledger.pk, "name": ledger.name, "currency": zero_source["currency"],
                                    **dict.fromkeys(AMOUNTS, "0.00")})
            if not balance:
                overview["ledger_balance"] = {"name": ledger.name, "currency": zero_source["currency"],
                    "opening": "0.00", "closing": "0.00", "closing_side": "ZERO", "source": zero_source}
            count = 0
        elif current:
            source = provenance(current.snapshot, now)
            full = current.snapshot_id == getattr(published, "pk", None)
            as_of = date.fromisoformat(source["accounting_as_of"])
            if not full:
                stamp = current.snapshot.snapshot_at
                if stamp not in dependencies:
                    dependencies[stamp] = report_dependencies(company.pk, connection_id, context.provenance, stamp)
                as_of, stale = scoped_report_date(current.snapshot, native, dependencies[stamp])
                source.update(aging_as_of=as_of.isoformat(), **({"freshness": "STALE"} if stale else {}))
            totals = _ledger_row(current) if full else SupplierPayablesView._ledger_report_row(current)
            overview.update(availability="VERIFIED" if full else "COVERED_SUBTOTAL",
                            coverage="COMPLETE" if full else "COVERED_SUBTOTAL", source=source, ledger=totals)
            count = bill_counts[ledger.pk]
            aging = defaultdict(Decimal)
            if count <= 200:
                bills = [_bill_row(row, as_of) for row in bill_rows[ledger.pk]]
                for bill in bills:
                    if bill["aging_bucket"]:
                        aging[bill["aging_bucket"]] -= Decimal(bill["pending_amount"])
            overview["aging"] = {key: str(value) for key, value in sorted(aging.items())}
        output.append({"id": ledger.pk, "name": ledger.name, "ledger_guid": native, "overview": overview,
            "bill_summary": {key: value for key, value in overview.items() if key not in {"ledger", "ledger_balance", "aging"}},
            "bill_count": count if count is not None and count <= 200 else None, "bills": bills})
    return output


class SupplierPayablesView(FinancialReports, APIView):
    permission_classes = [IsTallyAdmin]

    def get(self, request, ledger_id=None):
        company = admin_company(request)
        with _reporting_operation(company.pk, committed_snapshot=True) as (context, shared):
            member = _report_member(get_user_model().objects.filter(pk=request.user.pk, is_active=True, role="ADMIN"), shared)
            if not member or (member.brand_id != company.pk and not member.is_superuser):
                raise PermissionDenied()
            check_workspace(request, context)
            snapshot = financial_snapshots(company, SUPPLIER_PAYABLES).filter(
                status="COMPLETE", sync_run__status="COMPLETED", reconciliation__verified=True,
            ).select_related("sync_run").order_by("-snapshot_at", "-pk").first()
            if not snapshot:
                return self._ledger_reports(request, company, context, ledger_id)
            population = _population(company.pk, snapshot.connection_id)
            rows = snapshot.customer_outstandings.filter(customer__isnull=True, company=company).select_related("ledger")
            if (rows.exclude(ledger__in=population).exists() or population.exclude(pk__in=rows.values("ledger_id")).exists()):
                return Response({"availability": "UNAVAILABLE", "currencies": [], "workspace": context.metadata()})
            capture = snapshot.reconciliation[FINANCIAL]
            as_of = date.fromisoformat(capture["accounting_date"])
            metadata = {"availability": "VERIFIED" if rows.exists() else "VERIFIED_EMPTY", "workspace": context.metadata(),
                        "period": {"from": capture["period_start"], "to": capture["period_end"]},
                        "accounting_as_of": as_of.isoformat(), "source": provenance(snapshot, timezone.now())}
            bills = snapshot.bills.filter(ledger__in=population, customer__isnull=True)
            paginator = FinancialPagination()
            part = request.query_params.get("part", "overview")
            if ledger_id is not None:
                owner = get_object_or_404(rows, ledger_id=ledger_id)
                if part == "overview":
                    return Response({**metadata, "ledger": _ledger_row(owner)})
                if part == "bills":
                    page = paginator.paginate_queryset(bills.filter(ledger_id=ledger_id).order_by("due_date", "pk"), request)
                    results = [_bill_row(row, as_of) for row in page]
                elif part == "vouchers":
                    versions = snapshot.sync_run.voucher_versions.filter(party_ledger_id=ledger_id, disposition="VERIFIED",
                        customer__isnull=True).order_by("evidence__voucher_date", "pk")
                    page = paginator.paginate_queryset(versions, request)
                    results = []
                    for version in page:
                        row = voucher_observation(version)
                        row["supplier_posting_amount"] = row.pop("customer_posting_amount")
                        results.append(row)
                else:
                    raise NotFound()
                response = paginator.get_paginated_response(results)
                response.data.update(metadata)
                return response
            if part == "ledgers":
                page = paginator.paginate_queryset(rows.order_by("ledger__name", "pk"), request)
                response = paginator.get_paginated_response([_ledger_row(row) for row in page])
                response.data.update(metadata)
                return response
            if part != "overview":
                raise NotFound()
            totals = defaultdict(lambda: defaultdict(Decimal))
            for currency, evidence in rows.values_list("currency", "source_evidence").iterator(chunk_size=1000):
                for key in AMOUNTS:
                    totals[currency][key] += Decimal(evidence[key])
            for bill in bills.filter(pending_amount__lt=0).annotate(report_currency=F("source_evidence__currency")).iterator(chunk_size=1000):
                totals[bill.report_currency]["aging_" + _bill_row(bill, as_of)["aging_bucket"].lower()] -= bill.pending_amount
            return Response({**metadata, "currencies": [{"currency": currency, **{key: str(value) for key, value in values.items()}}
                for currency, values in sorted(totals.items())]})

    def _ledger_reports(self, request, company, context, ledger_id):
        from .actual_financial import HISTORY, LEDGER_BALANCE
        from .ledger_outstandings import bill_tracking_mode, report_dependencies, scoped_report_date, verified_inactive

        snapshots = financial_snapshots(company, OUTSTANDING).filter(
            status__in=("COMPLETE", "SUPERSEDED"), sync_run__status__in=("COMPLETED", "SUPERSEDED"),
            reconciliation__verified=True, reconciliation__financial_capture__ledger_report=True,
        )
        supplier_rows = TallyCustomerOutstanding.objects.filter(
            company=company, customer__isnull=True, ledger__company=company,
            ledger__connection_id=F("snapshot__connection_id"), ledger__party_type="SUPPLIER",
            ledger__customer__isnull=True, ledger__is_customer=False, ledger__parent_group__company=company,
            ledger__parent_group__connection_id=F("snapshot__connection_id"),
        ).select_related("ledger", "snapshot__sync_run")
        rows = supplier_rows.filter(snapshot__in=snapshots)
        balance_snapshots = financial_snapshots(company, None, include_movements=True).filter(
            status__in=("COMPLETE", "SUPERSEDED"), sync_run__status__in=("COMPLETED", "SUPERSEDED"),
            reconciliation__verified=True,
            reconciliation__financial_capture__capture_type__in=(LEDGER_BALANCE, HISTORY),
        )
        balances = supplier_rows.filter(snapshot__in=balance_snapshots, signed_balance__isnull=False)
        scope = {"availability": "COVERED_SUBTOTAL", "coverage": "COVERED_SUBTOTAL", "workspace": context.metadata()}
        part = request.query_params.get("part", "overview")
        if ledger_id is not None:
            owner = rows.filter(ledger_id=ledger_id).order_by("-snapshot__snapshot_at", "-pk").first()
            ledger = owner.ledger if owner else TallyLedger.objects.filter(pk=ledger_id, company=company, party_type="SUPPLIER",
                is_customer=False, customer__isnull=True, connection__in=operational_connections(company.pk),
                parent_group__company=company, parent_group__connection_id=F("connection_id")).first()
            if ledger:
                verified, source = verified_inactive(company, ledger.connection_id, context.provenance, [ledger.external_id])
                if verified:
                    scope = {**scope, "availability": "VERIFIED", "coverage": "COMPLETE", "bill_tracking": "BILL_WISE",
                             "source": source, "accounting_as_of": source["accounting_as_of"], "verified_zero_bills": source}
                    if part == "bills":
                        response = FinancialPagination()
                        response.paginate_queryset([], request)
                        page = response.get_paginated_response([])
                        page.data.update(scope)
                        return page
                    if part != "overview":
                        raise NotFound()
                    return Response({**scope, "ledger": {"id": ledger.pk, "name": ledger.name, "currency": source["currency"],
                        "gross_payable": "0.00", "gross_debit": "0.00", "on_account_payable": "0.00", "on_account_debit": "0.00"},
                        "ledger_balance": {"name": ledger.name, "currency": source["currency"], "opening": "0.00",
                                           "closing": "0.00", "closing_side": "ZERO", "source": source}})
            if not owner:
                return Response({**scope, "availability": "UNAVAILABLE", "coverage": "UNAVAILABLE",
                    **({"bill_tracking": bill_tracking_mode(ledger.connection_id, context.provenance, ledger.external_id),
                        "ledger_balance": self._verified_ledger_balance(balances, ledger.pk)}
                       if ledger else {})})
            source = provenance(owner.snapshot, timezone.now())
            dependencies = report_dependencies(company.pk, owner.ledger.connection_id, context.provenance,
                                               owner.snapshot.snapshot_at)
            age_date, stale = scoped_report_date(owner.snapshot, owner.ledger.external_id.lower(), dependencies)
            source = {**source, "aging_as_of": age_date.isoformat(), **({"freshness": "STALE"} if stale else {})}
            metadata = {**scope, "source": source, "accounting_as_of": source["accounting_as_of"],
                        "bill_tracking": bill_tracking_mode(owner.ledger.connection_id, context.provenance, owner.ledger.external_id)}
            if part == "overview":
                return Response({**metadata, "ledger": self._ledger_report_row(owner),
                                 "ledger_balance": self._verified_ledger_balance(balances, ledger_id)})
            if part == "bills":
                from .actual_financial import retained_financial_versions

                as_of = date.fromisoformat(metadata["accounting_as_of"])
                page = FinancialPagination()
                bills = owner.snapshot.bills.filter(ledger_id=ledger_id, customer__isnull=True).order_by("due_date", "pk")
                records = [_bill_row(row, age_date) for row in page.paginate_queryset(bills, request)]
                if source.get("source_epoch") and any(row.get("native_bill_id") for row in records):
                    ledger_guid = owner.ledger.external_id.lower()
                    versions = retained_financial_versions(owner.ledger.connection_id,
                        owner.snapshot.sync_run.workspace_revision, source["source_epoch"]).filter(run__company=company)
                    observations = (
                        voucher_observation(row, actual=True, posting_ledger=ledger_guid, trusted_allocations=True)
                        for row in versions.only("disposition", "evidence").iterator(chunk_size=200)
                        if row.disposition == "VERIFIED"
                    )
                    native_related = scoped_settlement_observations(row for row in observations if row)
                    for record in records:
                        record["settlement_observations"] = bill_settlements(
                            {**record, "as_of": as_of.isoformat()}, source["source_epoch"], native_related)
                response = page.get_paginated_response(records)
                response.data.update(metadata)
                return response
            raise NotFound()
        if part not in ("overview", "ledgers"):
            raise NotFound()
        latest = rows.order_by("ledger_id", "-snapshot__snapshot_at", "-pk").distinct("ledger_id")
        suppliers = TallyLedger.objects.filter(company=company, connection__in=operational_connections(company.pk),
            party_type="SUPPLIER", is_customer=False, customer__isnull=True, parent_group__company=company,
            parent_group__connection_id=F("connection_id"))
        if part == "overview":
            verified_ids = set(latest.values_list("ledger_id", flat=True))
            for connection_id in suppliers.order_by().values_list("connection_id", flat=True).distinct():
                identities = dict(suppliers.filter(connection_id=connection_id).values_list("external_id", "pk"))
                zeros, _ = verified_inactive(company, connection_id, context.provenance, identities)
                verified_ids.update(identities[key] for key in zeros)
            observed = len(verified_ids)
            return Response({**scope, **({"availability": "UNAVAILABLE", "coverage": "UNAVAILABLE"} if not observed else {}),
                             "observed_ledgers": observed, "currencies": []})
        page = FinancialPagination()
        selected = page.paginate_queryset(suppliers.order_by("name", "pk"), request)
        reports = {row.ledger_id: row for row in latest.filter(ledger_id__in=[ledger.pk for ledger in selected])}
        response = page.get_paginated_response([
            self._ledger_report_row(reports[ledger.pk]) if ledger.pk in reports else
            {"id": ledger.pk, "name": ledger.name} for ledger in selected
        ])
        response.data.update(scope)
        return response

    @staticmethod
    def _verified_ledger_balance(rows, ledger_id):
        row = rows.filter(ledger_id=ledger_id).order_by("-snapshot__snapshot_at", "-pk").first()
        if row is None:
            return None
        return SupplierPayablesView.balance_observation(row)

    @staticmethod
    def balance_observation(row):
        evidence = row.source_evidence
        closing = row.signed_balance
        return {"name": row.ledger.name, "currency": row.currency,
                "opening": evidence.get("opening_balance"), "closing": format(abs(closing), ".2f"),
                "closing_side": "DEBIT" if closing < 0 else "CREDIT" if closing > 0 else "ZERO",
                "source": provenance(row.snapshot, timezone.now())}

    @staticmethod
    def _ledger_report_row(row):
        return {"id": row.ledger_id, "name": row.ledger.name, "currency": row.currency,
                "gross_payable": format(row.credit_amount, ".2f"), "gross_debit": format(row.receivable_amount, ".2f"),
                **({"report_scope": row.source_evidence["report_scope"]} if "report_scope" in row.source_evidence else
                   {"on_account_payable": row.source_evidence["on_account_credit"],
                    "on_account_debit": row.source_evidence["on_account_receivable"]}),
                "source": provenance(row.snapshot, timezone.now())}
