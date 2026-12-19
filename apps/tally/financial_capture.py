"""Synthetic financial evidence on the existing sync-run and snapshot transaction."""

from django.conf import settings
from django.db import connection as database
from django.db.models import BooleanField, CharField, Exists, F, Func, OuterRef, Q, Subquery, Sum, prefetch_related_objects
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.business.datasets import commercial_operation, operating_context
from apps.customers.models import Customer
from . import actual_financial
from .company_observations import credential_fingerprint
from .connection_lifecycle import guid, normalized_guid
from .models import (
    TallyAgent, TallyCustomerOutstanding, TallyLedger, TallyLedgerSyncJob, TallyManagementAudit,
    TallyMasterCheckpoint, TallyOutstandingSnapshot, TallySyncBatch, TallySyncRun, TallyVoucher,
)
from .operating_scope import operational_connections, require_operational_connection
from .stock_mapping import completed_master_runs


FINANCIAL = "financial_capture"
OUTSTANDING = "OUTSTANDING"
SUPPLIER_PAYABLES = "SUPPLIER_PAYABLES"
PROTOCOL = "SYNTHETIC_FINANCE_V1"


def _require_same_profile(connection_id, revision, capture):
    other = PROTOCOL if capture["protocol"] == actual_financial.PROTOCOL else actual_financial.PROTOCOL
    if TallyOutstandingSnapshot.objects.filter(connection_id=connection_id, sync_run__workspace_revision=revision,
        status__in=("COMPLETE", "SUPERSEDED"), reconciliation__financial_capture__capture_type=capture["capture_type"],
        reconciliation__financial_capture__protocol=other,
    ).exists():
        raise PermissionDenied("This component already has retained evidence under a different financial profile.")


def capture_contract(connection, agent, data):
    from .invoice_rehearsal import _require_disposable_database
    from .fleet import prevent_new
    from .voucher_history import HISTORY

    from . import accounting_incremental

    context = operating_context(connection.company_id)
    capture = data[FINANCIAL]
    actual = capture["protocol"] == actual_financial.PROTOCOL
    if not actual:
        if capture.keys() & {"voucher_scope", "base_currency", "movement_base", "movement_balances"}:
            raise ValidationError("Posted movements require an approved actual financial capture.")
        _require_disposable_database(financial=True)
    incremental = accounting_incremental.WINDOW in capture
    supplier = capture["capture_type"] == SUPPLIER_PAYABLES
    if not incremental:
        prevent_new(connection)
    current = _registered_connector(connection, agent)
    if (context.mode != "TALLY" or not context.managed or not capture["company_guid"].int
        or capture["company_guid"] != connection.dataset_observed_guid or context.dataset_id != connection.dataset_id):
        raise ValidationError({"code": "unverified_company", "detail": "The capture requires the current verified company GUID."})
    if data.get("sync_request_id") and not incremental:
        raise ValidationError("A financial capture carries its own scope.")
    _require_same_profile(connection.pk, context.provenance, capture)
    if supplier and (actual or incremental or capture["transport"] != "XML"):
        raise PermissionDenied("Supplier publication is available only through the isolated synthetic contract.")
    if actual:
        capture = actual_financial.start_contract(connection, current, data, capture)
        return {**capture, "amount_representation": "SIGNED_FIXED_POINT", "brand_id": connection.company_id,
                "dataset_id": context.dataset_id, "connection_id": connection.pk, "workspace_revision": context.provenance,
                "connector_id": current.pk, "credential_sha256": credential_fingerprint(current)}
    options = ("period_start", "period_end", "accounting_date", "voucher_categories", "bill_count")
    if capture["capture_type"] in (HISTORY, SUPPLIER_PAYABLES):
        if data.get("sync_id") is not None and not incremental:
            raise ValidationError("Start voucher history with a server-issued run identity.")
        if (any(key not in capture for key in options)
            or (not supplier and (data["expected_batches"] or data["total_ledger_count"]))
            or not data.get("expected_voucher_batches") or data.get("total_voucher_count", 0) > 100000):
            raise ValidationError("Voucher history requires a bounded period, categories and explicit bill and voucher counts.")
        if (not capture["period_start"] <= capture["period_end"] <= capture["accounting_date"] <= data["source_snapshot_at"].date()
            or len(capture["voucher_categories"]) != len(set(capture["voucher_categories"]))):
            raise ValidationError("The declared accounting period or category scope is invalid.")
        capture = {**capture, "period_start": capture["period_start"].isoformat(),
                   "period_end": capture["period_end"].isoformat(), "accounting_date": capture["accounting_date"].isoformat(),
                   "voucher_categories": sorted(capture["voucher_categories"])}
        if supplier:
            from .supplier_finance import require_reference

            require_reference(connection, context.provenance, capture, data)
        elif "PURCHASE" in capture["voucher_categories"]:
            raise ValidationError("Purchase evidence requires the supplier capture.")
        if incremental:
            capture[accounting_incremental.WINDOW] = accounting_incremental.contract(connection, agent, data, capture)
        elif (not supplier and getattr(settings, "TALLY_SYNTHETIC_ACCOUNTING_ENABLED", False)
              and accounting_incremental.checkpoint(connection.pk, context.provenance)):
            raise ValidationError("Period-only history cannot advance an existing company-wide voucher checkpoint.")
    elif incremental:
        raise ValidationError("Voucher checkpoints cannot authorize a balance capture.")
    elif any(key in capture for key in options) or data.get("expected_voucher_batches") or data.get("total_voucher_count"):
        raise ValidationError("This financial capture contains balance rows only.")
    if data["source_snapshot_at"] > timezone.now():
        raise ValidationError("The financial as-of time is in the future.")
    if capture["transport"] == "ODBC" and capture["completeness"] != "UNSUPPORTED":
        raise ValidationError({"code": "unsupported_transport", "detail": "Use the verified XML financial capture contract."})
    return {**capture, "amount_representation": "SIGNED_FIXED_POINT", "company_guid": str(capture["company_guid"]),
            "brand_id": connection.company_id,
            "dataset_id": context.dataset_id, "connection_id": connection.pk, "workspace_revision": context.provenance,
            "connector_id": current.pk, "credential_sha256": credential_fingerprint(current)}


def _registered_connector(connection, agent):
    current = TallyAgent.objects.select_for_update().filter(
        pk=getattr(agent, "pk", None), connection_id=connection.pk,
        is_active=True, is_preparation_only=False, revoked_at__isnull=True, registered_at__isnull=False,
    ).first()
    if (not current or not current.token_hash
        or credential_fingerprint(current) != credential_fingerprint(agent)):
        raise PermissionDenied("This capture requires the exact current connector registration.")
    return current


def check_capture_scope(run, snapshot, actor):
    from .invoice_rehearsal import _require_disposable_database

    capture = snapshot.reconciliation[FINANCIAL]
    actual = capture["protocol"] == actual_financial.PROTOCOL
    if not actual:
        _require_disposable_database(financial=True)
    require_operational_connection(run.connection)
    current = _registered_connector(run.connection, actor)
    context = operating_context(run.company_id)
    expected = (run.company_id, context.dataset_id, run.connection_id, context.provenance,
                str(run.connection.dataset_observed_guid), current.pk, credential_fingerprint(current))
    keys = ("brand_id", "dataset_id", "connection_id", "workspace_revision", "company_guid", "connector_id", "credential_sha256")
    if (run.agent_id != current.pk or run.workspace_revision != context.provenance
        or tuple(capture[key] for key in keys) != expected):
        raise PermissionDenied("The financial capture company, workspace or credential changed.")
    if actual:
        actual_financial.check_approval(run, current, capture)
    return capture


def record_financial_problem(run, actor, code):
    from .services import fail_sync

    with commercial_operation(run.company_id, lane="accounting"):
        run = TallySyncRun.objects.select_for_update().get(pk=run.pk)
        snapshot = TallyOutstandingSnapshot.objects.select_for_update().get(sync_run=run)
        check_capture_scope(run, snapshot, actor)
        if run.status == "RUNNING":
            snapshot.reconciliation = {**snapshot.reconciliation, "problem": code}
            snapshot.save(update_fields=["reconciliation"])
            fail_sync(run, ["Financial capture rejected."], actor=actor)


def _customers(run, ledger):
    return Customer.objects.filter(
        company_id=run.company_id, dataset_id=run.connection.dataset_id, tally_ledger=ledger,
        pk=ledger.customer_id, is_active=True, import_status="ACTIVE",
    )


def restored_financial_ledgers(context, *, agent_id=None):
    """Carry forward verified identity after fresh master evidence in the restored generation."""
    from .activation import ACTIVATED

    if database.vendor != "postgresql" or not context.managed or context.mode != "TALLY":
        return TallyLedger.objects.none()
    activation = TallyManagementAudit.objects.filter(
        company_id=context.brand_id, connection_id=OuterRef("connection_id"), action=ACTIVATED,
        details__purpose="RESTORE", details__dataset_id=context.dataset_id,
        details__workspace_revision__lte=context.provenance,
    ).order_by("-pk")
    permit = TallyManagementAudit.objects.filter(
        company_id=context.brand_id, connection_id=OuterRef("connection_id"), action="LIFECYCLE_CONTINUITY_AUTH",
        details__purpose="RESTORE", details__dataset_id=context.dataset_id,
        details__operation_id=OuterRef("restore_operation"), details__revision=OuterRef("restore_revision"),
    ).alias(
        permitted_customer=KeyTextTransform("customer_id", "details"),
        permitted_ledger=KeyTextTransform("operational_ledger_id", "details"),
    ).filter(
        permitted_customer=Cast(OuterRef("customer_id"), CharField()),
        permitted_ledger=Cast(OuterRef("pk"), CharField()),
    )
    original = TallyLedgerSyncJob.objects.filter(
        company_id=context.brand_id, customer_id=OuterRef("customer_id"), operation="CREATE", status="SYNCED_VERIFIED",
        verified_at__isnull=False, ledger__customer_id=OuterRef("customer_id"), ledger__is_customer=True,
        ledger__connection_id=F("connection_id"), ledger__parent_group__connection_id=F("connection_id"),
        tally_ledger_identifier=F("ledger__external_id"),
        connection__company_id=context.brand_id, connection__dataset_id=context.dataset_id,
        connection__dataset_observed_guid=OuterRef("connection__dataset_observed_guid"),
        connection__retired_at__isnull=False,
    ).alias(source_guid=normalized_guid("ledger__external_id")).filter(source_guid=OuterRef("native_guid"))
    masters = completed_master_runs(OuterRef("connection_id"), context.brand_id, context.provenance)
    legacy_master = Q(last_seen_at__range=(F("master_start"), F("master_end")),
                      parent_group__last_seen_at__range=(F("master_start"), F("master_end")))
    restored = TallyLedger.objects.filter(
        company_id=context.brand_id, connection__in=operational_connections(context.brand_id, context=context),
        is_customer=True, customer__tally_ledger_id=F("pk"), customer__import_status="ACTIVE",
        customer__company_id=context.brand_id, customer__dataset_id=context.dataset_id,
        customer__is_active=True, customer__tally_synced_at__isnull=False,
        parent_group__company_id=context.brand_id, parent_group__connection_id=F("connection_id"),
    ).alias(
        native_guid=normalized_guid("external_id"), group_guid=normalized_guid("parent_group__external_id"),
        restore_operation=Subquery(activation.values("details__operation_id")[:1]),
        restore_revision=Subquery(activation.values("details__revision")[:1]),
        master_start=Subquery(masters.values("started_at")[:1]),
        master_end=Subquery(masters.values("completed_at")[:1]),
    ).filter(
        Exists(permit), Exists(original), native_guid__regex=r"^[0-9a-f]{32}$", group_guid__regex=r"^[0-9a-f]{32}$",
    ).exclude(Q(native_guid="0" * 32) | Q(group_guid="0" * 32))
    from .master_sync import verified_masters_enabled

    if verified_masters_enabled():
        checkpoint = TallyMasterCheckpoint.objects.filter(
            connection_id=OuterRef("connection_id"), workspace_revision=context.provenance,
            baseline_id=OuterRef("master_pk"), recovery_reason="",
        )
        restored = restored.alias(master_pk=Subquery(masters.values("pk")[:1]),
            isolated_master=Subquery(masters.values("snapshot__reconciliation__master_baseline")[:1]))
        legacy_master &= Q(isolated_master__isnull=True)
        ledger_proof = checkpoint.filter(
            Func(KeyTransform("usable", "evidence"), OuterRef("native_guid"), function="jsonb_exists",
                 output_field=BooleanField()), component="ledgers", publication__completed_at__gte=OuterRef("last_seen_at"),
        )
        group_proof = checkpoint.filter(
            Func(KeyTransform("usable", "evidence"), OuterRef("group_guid"), function="jsonb_exists",
                 output_field=BooleanField()), component="ledger_groups",
            publication__completed_at__gte=OuterRef("parent_group__last_seen_at"),
        )
        legacy_master |= (Q(isolated_master=True, last_seen_at__gte=F("master_start"),
                             parent_group__last_seen_at__gte=F("master_start")) & Exists(ledger_proof) & Exists(group_proof))
    restored = restored.filter(legacy_master)
    if agent_id is not None:
        restored = restored.alias(master_agent=Subquery(masters.values("agent_id")[:1])).filter(master_agent=agent_id)
    return restored


def financial_ledger_authority(company, ledger, technical, native_id):
    # A verified job grants membership to the exact pair. Multiple matching job
    # rows must not multiply the financial rows that use this authority.
    creation = TallyLedgerSyncJob.objects.filter(
        company=company, customer_id=OuterRef("customer_id"), connection_id=OuterRef(technical),
        status="SYNCED_VERIFIED", verified_at__isnull=False,
        tally_ledger_identifier=OuterRef(native_id), ledger_id=OuterRef(ledger),
    )
    restored = restored_financial_ledgers(operating_context(company.pk)).filter(pk=OuterRef(ledger))
    return Q(customer__source="TALLY") | Q(Exists(creation)) | Q(Exists(restored))


def _verified_customer(run, ledger):
    customer = _customers(run, ledger).first()
    if not ledger.is_customer or (ledger.parent_group_id and (ledger.parent_group.company_id != run.company_id
            or ledger.parent_group.connection_id != run.connection_id)):
        raise ValidationError({"code": "ledger_attribution_unverified", "detail": "The customer ledger group is outside this company."})
    if customer and customer.tally_synced_at:
        if customer.source == "TALLY" or TallyLedgerSyncJob.objects.filter(
            company_id=run.company_id, connection_id=run.connection_id, customer=customer, ledger=ledger,
            status="SYNCED_VERIFIED", verified_at__isnull=False, tally_ledger_identifier=ledger.external_id,
        ).exists():
            return customer
        if restored_financial_ledgers(operating_context(run.company_id), agent_id=run.agent_id).filter(
            pk=ledger.pk, customer=customer,
        ).exists():
            return customer
    raise ValidationError({"code": "ledger_attribution_unverified", "detail": "Verify both sides of the customer ledger association."})


def verified_capture_customers(run, ledgers):
    """Validate a complete set of party ledgers within this Brand transaction."""
    by_id = {ledger.pk: ledger for ledger in ledgers}
    if not by_id:
        return {}
    prefetch_related_objects(list(by_id.values()), "parent_group")
    for ledger in by_id.values():
        if not ledger.is_customer or (ledger.parent_group_id and (ledger.parent_group.company_id != run.company_id
                or ledger.parent_group.connection_id != run.connection_id)):
            raise ValidationError({"code": "ledger_attribution_unverified", "detail": "The customer ledger group is outside this company."})
    customers = {row.tally_ledger_id: row for row in Customer.objects.filter(
        company_id=run.company_id, dataset_id=run.connection.dataset_id, tally_ledger_id__in=by_id,
        is_active=True, import_status="ACTIVE", tally_synced_at__isnull=False,
    ) if by_id[row.tally_ledger_id].customer_id == row.pk}
    unresolved = {key for key, row in customers.items() if row.source != "TALLY"}
    if unresolved:
        for ledger_id, customer_id in TallyLedgerSyncJob.objects.filter(
            company_id=run.company_id, connection_id=run.connection_id, ledger_id__in=unresolved,
            status="SYNCED_VERIFIED", verified_at__isnull=False, tally_ledger_identifier=F("ledger__external_id"),
        ).values_list("ledger_id", "customer_id"):
            if customers[ledger_id].pk == customer_id:
                unresolved.discard(ledger_id)
    if unresolved:
        restored = restored_financial_ledgers(operating_context(run.company_id), agent_id=run.agent_id)
        unresolved.difference_update(restored.filter(pk__in=unresolved).values_list("pk", flat=True))
    if unresolved or customers.keys() != by_id.keys():
        raise ValidationError({"code": "ledger_attribution_unverified", "detail": "Verify both sides of the customer ledger association."})
    return customers


def _kind(run, snapshot, actor, *, complete=True):
    from .services import SyncConflict

    capture = check_capture_scope(run, snapshot, actor)
    if complete and capture["completeness"] != "COMPLETE":
        raise SyncConflict("The provider capture is incomplete, ambiguous, failed or unsupported.")
    return capture


def stage_financial_batch(run, actor, data):
    from .services import SyncConflict, _normalized_balance, canonical_hash
    from .voucher_history import HISTORY

    with commercial_operation(run.company_id, lane="accounting"):
        run = TallySyncRun.objects.select_for_update().get(pk=run.pk)
        snapshot = TallyOutstandingSnapshot.objects.select_for_update().get(sync_run=run)
        capture = _kind(run, snapshot, actor)
        if run.status != "RUNNING" or capture["capture_type"] == HISTORY:
            raise SyncConflict("This sync is not accepting uploads.")
        if (str(data["company_guid"]) != capture["company_guid"]
            or data["envelope_sha256"] != capture["envelope_sha256"]):
            raise ValidationError({"code": "unverified_company", "detail": "The batch does not belong to this financial response."})
        batch_index = data["batch_index"]
        rows = data["rows"]
        if batch_index >= run.expected_batches or len(rows) > run.total_ledger_count:
            raise ValidationError("The financial batch exceeds the declared scope.")
        digest = canonical_hash(data)
        existing = run.batches.filter(batch_index=batch_index).first()
        if existing:
            if existing.payload_hash != digest:
                raise SyncConflict("This batch index was already uploaded with different data.")
            return {"duplicate": True, "batch_index": batch_index}
        identities = [row["ledger_guid"] for row in rows]
        ledgers = {}
        for ledger in TallyLedger.objects.select_for_update().filter(
            company_id=run.company_id, connection_id=run.connection_id,
        ).alias(source_guid=normalized_guid("external_id")).filter(source_guid__in=[key.hex for key in identities]):
            key = guid(ledger.external_id)
            if key is None or key in ledgers:
                raise ValidationError({"code": "ledger_attribution_unverified", "detail": "The ledger GUID is ambiguous."})
            ledgers[key] = ledger
        if set(ledgers) != set(identities) or len(identities) != len(set(identities)):
            raise ValidationError({"code": "ledger_attribution_unverified", "detail": "Identify each current ledger by a unique GUID."})
        if snapshot.customer_outstandings.filter(ledger_id__in=[ledger.pk for ledger in ledgers.values()]).exists():
            raise SyncConflict("A financial ledger occurs in more than one batch.")
        now = timezone.now()
        staged = []
        supplier = capture["capture_type"] == SUPPLIER_PAYABLES
        if supplier:
            from .supplier_finance import require_supplier, validate_balance
        for row in rows:
            ledger = ledgers[row["ledger_guid"]]
            if supplier:
                require_supplier(ledger)
                validate_balance(row)
                customer = None
            else:
                customer = _verified_customer(run, ledger)
                if {"gross_payable", "gross_debit", "on_account_payable", "on_account_debit"} & row.keys():
                    raise ValidationError("Supplier amounts require the supplier contract.")
            amount, balance_type = row["amount"], row["balance_type"]
            receivable, credit = _normalized_balance(amount, balance_type)
            if capture["capture_type"] == OUTSTANDING and "opening_balance" in row:
                raise ValidationError("Opening balance belongs to the ledger balance report.")
            is_outstanding = capture["capture_type"] == OUTSTANDING
            staged.append(TallyCustomerOutstanding(
                company_id=run.company_id, snapshot=snapshot, ledger=ledger, customer=customer,
                signed_balance=amount, currency=row["currency"], last_synced_at=now,
                receivable_amount=receivable if is_outstanding else None,
                credit_amount=credit if is_outstanding else None,
                source_evidence={key: str(value) for key, value in row.items()},
            ))
        TallyCustomerOutstanding.objects.bulk_create(staged)
        TallySyncBatch.objects.create(run=run, batch_index=batch_index, record_count=len(rows), payload_hash=digest)
        run.received_batches = run.batches.count()
        run.received_ledger_count = snapshot.customer_outstandings.count()
        run.save(update_fields=["received_batches", "received_ledger_count", "updated_at"])
        return {"duplicate": False, "batch_index": batch_index, "received_batches": run.received_batches,
                "received_ledger_count": run.received_ledger_count}


def finalize_financial_capture(run, snapshot, actor):
    from .services import SyncConflict
    from .voucher_history import HISTORY, publish_financial_vouchers

    capture = _kind(run, snapshot, actor, complete=False)
    if run.status in ("COMPLETED", "SUPERSEDED"):
        return run
    if run.status != "RUNNING" or capture["completeness"] != "COMPLETE" or snapshot.reconciliation.get("problem"):
        raise SyncConflict("Only a complete verified financial capture can publish.")
    _require_same_profile(run.connection_id, run.workspace_revision, capture)
    actual = capture["protocol"] == actual_financial.PROTOCOL
    if actual:
        actual_financial.verify_receipts(run, capture)
    rows = list(snapshot.customer_outstandings.select_related("ledger"))
    totals = run.batches.aggregate(records=Sum("record_count"))
    if (set(run.batches.values_list("batch_index", flat=True)) != set(range(run.expected_batches))
        or len(rows) != run.total_ledger_count or (totals["records"] or 0) != len(rows)):
        raise SyncConflict("Financial transport batches or counts are incomplete.")
    scoped_customers = (verified_capture_customers(run, (row.ledger for row in rows if row.ledger.is_customer))
                        if capture.get("ledger_report") else None)
    for row in rows:
        if capture["capture_type"] == SUPPLIER_PAYABLES:
            continue
        if (actual and (capture["capture_type"] == actual_financial.LEDGER_BALANCE or capture.get("ledger_report")
                        or capture.get("initial_paged")) and not row.ledger.is_customer):
            if capture.get("ledger_report"):
                from .supplier_finance import require_supplier

                require_supplier(row.ledger)
            if row.customer_id is not None:
                raise SyncConflict("A non-customer ledger balance has customer attribution.")
            continue
        customer = scoped_customers[row.ledger_id] if scoped_customers is not None else _verified_customer(run, row.ledger)
        if customer.pk != row.customer_id:
            raise SyncConflict("Financial customer attribution changed during capture.")
    if actual and capture["capture_type"] == OUTSTANDING and not capture.get("ledger_report"):
        actual_financial.require_outstanding_coverage(run, rows)
    if actual and capture["capture_type"] == actual_financial.LEDGER_BALANCE:
        actual_financial.require_ledger_coverage(run, rows)
    scope = TallyOutstandingSnapshot.objects.filter(
        company_id=run.company_id, connection_id=run.connection_id, sync_run__workspace_revision=run.workspace_revision,
        status="COMPLETE", reconciliation__financial_capture__capture_type=capture["capture_type"],
        reconciliation__financial_capture__protocol=capture["protocol"],
    )
    if capture.get("ledger_report"):
        scope = scope.filter(reconciliation__financial_capture__ledger_report=True)
    else:
        scope = scope.filter(reconciliation__financial_capture__ledger_report__isnull=True)
    if scope.filter(snapshot_at__gte=run.source_snapshot_at).exists():
        raise SyncConflict("A newer financial capture is already published.")
    published = {}
    if capture["capture_type"] == HISTORY:
        if actual and capture.get("initial_paged"):
            published = actual_financial.publish_vouchers(run, capture, rows)
        elif actual:
            published = actual_financial.publish_vouchers(run, capture)
        else:
            published = publish_financial_vouchers(run, snapshot, capture)
    elif capture["capture_type"] == SUPPLIER_PAYABLES:
        from .supplier_finance import reconcile_supplier_capture

        published = reconcile_supplier_capture(run, snapshot, capture, rows)
    previous = list(scope.values_list("pk", "sync_run_id"))
    TallyOutstandingSnapshot.objects.filter(pk__in=[key for key, _ in previous]).update(status="SUPERSEDED")
    TallySyncRun.objects.filter(pk__in=[key for _, key in previous]).update(status="SUPERSEDED")
    now = timezone.now()
    snapshot.status = "COMPLETE"
    snapshot.completed_at = now
    retained = {key: snapshot.reconciliation[key] for key in ("fleet_owner", "provider_window")
                if actual and key in snapshot.reconciliation}
    snapshot.reconciliation = {**retained, FINANCIAL: capture, "verified": True, "record_count": len(rows), **published}
    snapshot.save(update_fields=["status", "completed_at", "reconciliation"])
    run.status = "COMPLETED"
    run.completed_at = now
    run.save(update_fields=["status", "completed_at", "updated_at"])
    from apps.sync.events import record_change
    from .incidents import enqueue_work

    if capture.get("ledger_report"):
        targets = {row.customer_id for row in rows if row.customer_id}
        for row in rows:
            if row.customer_id is None:
                record_change(run.company_id, "supplier", row.ledger_id, "invalidated",
                              scope="administrators", dataset_id=run.connection.dataset_id)
    elif actual and capture.get("movement_base") and published.get("movements_verified"):
        from django.db.models.functions import Lower

        native = set(published.get("outstanding_affected", ()))
        native.update(row["ledger_guid"] for row in capture.get("movement_balances", ()))
        affected = TallyLedger.objects.filter(company_id=run.company_id, connection_id=run.connection_id
            ).alias(native=Lower("external_id")).filter(native__in=native)
        targets = set(affected.exclude(customer_id=None).values_list("customer_id", flat=True))
        for supplier in affected.filter(party_type="SUPPLIER", is_customer=False, customer_id=None).order_by("pk").values_list("pk", flat=True):
            record_change(run.company_id, "supplier", supplier, "invalidated", "administrators", dataset_id=run.connection.dataset_id)
    else:
        targets = {0}
    for customer_id in sorted(targets):
        record_change(run.company_id, "financial", customer_id, "invalidated", dataset_id=run.connection.dataset_id)
    if actual and capture["capture_type"] == HISTORY and published.get("movements_verified"):
        # Resolve held rows against the retained identity too. Their current client summary must be withdrawn.
        changed = run.voucher_versions.filter(disposition__in=("VERIFIED", "HELD")).values("external_id")
        voucher_ids = list(TallyVoucher.objects.filter(company_id=run.company_id, connection_id=run.connection_id,
            external_id__in=changed).order_by("pk").values_list("pk", flat=True)[:201])
        for voucher_id in voucher_ids if len(voucher_ids) <= 200 else (0,):
            record_change(run.company_id, "voucher_summary", voucher_id, "invalidated", "administrators",
                          dataset_id=run.connection.dataset_id)
    if capture["capture_type"] == HISTORY and not actual:
        enqueue_work(run.company_id, "financial_period", f"{capture['period_start']}/{capture['period_end']}")
    return run


def financial_snapshots(company, capture_type=OUTSTANDING, *, include_movements=False):
    context = operating_context(company.pk)
    profiles = Q(reconciliation__financial_capture__protocol=PROTOCOL) | Q(
        reconciliation__financial_capture__protocol=actual_financial.PROTOCOL,
        reconciliation__financial_capture__capture_type__in=(OUTSTANDING, actual_financial.LEDGER_BALANCE),
    )
    if include_movements:
        profiles |= Q(reconciliation__financial_capture__protocol=actual_financial.PROTOCOL,
                      reconciliation__financial_capture__capture_type=actual_financial.HISTORY,
                      reconciliation__movements_verified=True)
    snapshots = TallyOutstandingSnapshot.objects.filter(
        company=company, connection__in=operational_connections(company.pk, context=context),
        sync_run__company=company, sync_run__workspace_revision=context.provenance,
        sync_run__connection_id=F("connection_id"),
        reconciliation__financial_capture__dataset_id=context.dataset_id,
    ).filter(profiles)
    if capture_type is None:
        return snapshots.exclude(reconciliation__financial_capture__capture_type=SUPPLIER_PAYABLES)
    return snapshots.filter(reconciliation__financial_capture__capture_type=capture_type)


def financial_lines(company, snapshots, *, authorized_ledgers=None):
    return TallyCustomerOutstanding.objects.filter(
        company=company, snapshot__in=snapshots, ledger__company=company, ledger__is_customer=True,
        ledger__connection_id=F("snapshot__connection_id"), ledger__customer_id=F("customer_id"),
        customer__company=company, customer__dataset_id=F("snapshot__connection__dataset_id"),
        customer__tally_ledger_id=F("ledger_id"), customer__is_active=True, customer__import_status="ACTIVE",
        customer__tally_synced_at__isnull=False,
    ).filter(Q(ledger__parent_group__isnull=True) | Q(ledger__parent_group__company=company,
        ledger__parent_group__connection_id=F("snapshot__connection_id"),
    )).filter(Q(ledger_id__in=authorized_ledgers) if authorized_ledgers is not None else
             financial_ledger_authority(company, "ledger_id", "snapshot__connection_id", "ledger__external_id")).distinct().select_related("ledger", "customer", "snapshot", "snapshot__connection")


def financial_totals(lines):
    # Aggregate a unique row set before grouping to avoid double-counting joins.
    ids = lines.order_by().values("pk")
    return list(TallyCustomerOutstanding.objects.filter(pk__in=ids).order_by("currency").values("currency").annotate(
        receivable=Sum("receivable_amount"), credit=Sum("credit_amount"),
    ))
