"""Switch the single active commercial workspace and its approved fleet."""

import json
from collections import Counter
from hashlib import sha256

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.cache import caches
from django.db import IntegrityError, connection
from django.db.models import F, Q
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, Throttled, ValidationError
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import check_admin_pin
from apps.business.commercial_views import check_workspace
from apps.business.datasets import COMMERCIAL_PROTOCOL, _load_operating_context, commercial_operation
from apps.business.historical_ownership import ORDER_SWITCH_REASONS
from apps.business.models import CommercialDataset
from apps.customers.models import Customer
from apps.orders.models import Order, OrderItem
from apps.sync.events import batch_customer_publication_changes, record_change

from . import fleet
from .customer_workflow import _publish_customers, company_customers
from .master_sync import MASTER, _hash, financial_year_baseline, financial_year_switch_configured, require_actual_database
from .models import (
    CompanyIdentityEvidence, TallyCompanyConnection, TallyFleetState, TallyLedger, TallyLedgerGroup,
    TallyFinancialCheckpoint, TallyManagementAudit, TallyStockMaster, TallyStockMasterConfiguration, TallySyncRequest, TallySyncRun,
    TallyUnitOfMeasure, TallyVoucherType,
)
from .operating_scope import operational_connections
from .permissions import IsTallyAdmin
from .prepared_sync import KIND, approved_baselines, active_test_scope
from .setup_pairing import YEAR_ENROLLED
from .scheduling import configured_intervals
from .switching_readiness import _readiness_in_snapshot


SALT = "stockflow.mobile-workspace-switch"
PIN_PREVIEW_AGE = 120
PIN_ATTEMPT_AGE = 300
PIN_ATTEMPT_LIMIT = 5
SWITCHED = "MOBILE_WORKSPACE_SWITCHED"
PRIVATE = {"Cache-Control": "private, no-store"}


def workspace_switch_enabled(brand_id):
    return connection.vendor == "postgresql" and (
        financial_year_switch_configured(brand_id) or
        (getattr(settings, "TALLY_READ_ONLY_WORKSPACE_SWITCH_ENABLED", False) and bool(approved_baselines(brand_id)))
    )


def _admin_brand(actor):
    if not actor.is_active or not actor.brand_id:
        raise PermissionDenied("An active workspace administrator is required.")
    return actor.brand_id


def _masters(destination, scope):
    if destination.pk != scope["dataset"]:
        return None
    technical = TallyCompanyConnection.objects.filter(
        pk=scope["connection"], company_id=scope["brand"], dataset=destination, is_enabled=True,
        retired_at__isnull=True, dataset_observed_guid=destination.verified_tally_company_guid,
        dataset_verified_at__isnull=False, dataset_verification_source="CONNECTOR_XML",
        agent__pk=scope["agent"], agent__is_active=True, agent__revoked_at__isnull=True,
    ).exclude(status="DISABLED").exclude(agent__token_hash="").first()
    if not technical or technical.dataset_verification_connector != technical.agent.identifier:
        return None
    if str(technical.dataset_observed_guid) != scope["company_guid"]:
        return None
    if CompanyIdentityEvidence.objects.filter(challenge__brand_id=scope["brand"], challenge__connection=technical,
            decision=CompanyIdentityEvidence.Decision.MISMATCH, observed_at__gte=technical.dataset_verified_at).exists():
        return None
    job = TallySyncRequest.objects.filter(company_id=scope["brand"], connection=technical, scheduling__kind=KIND
        ).select_related("sync_run__snapshot").order_by("-pk").first()
    if (not job or job.status != "COMPLETED" or not job.sync_run_id
            or (job.sync_run.company_id, job.sync_run.connection_id, job.sync_run.agent_id, job.sync_run.status)
            != (scope["brand"], technical.pk, scope["agent"], "COMPLETED")
            or not hasattr(job.sync_run, "snapshot")
            or job.sync_run.snapshot.reconciliation.get("preparation_only") is not True):
        return None
    if scope.get("preparation_decision") and job.sync_run.snapshot.reconciliation.get(MASTER, {}).get(
            "preparation_decision") != scope["preparation_decision"]:
        return None
    # Hash the same canonical record arrays without retaining the entire master catalog in memory.
    digests = {key: sha256(b"[") for key in scope["components"]}
    counts = Counter()
    identities = {key: set() for key in ("ledger_groups", "ledgers")}
    for page in job.sync_run.batches.order_by("batch_index").values_list("master_page", flat=True).iterator(chunk_size=8):
        if not isinstance(page, dict) or page.get("component") not in digests or not isinstance(page.get("records"), list):
            return None
        key = page["component"]
        records = page["records"]
        if records:
            if counts[key]:
                digests[key].update(b",")
            digests[key].update(json.dumps(records, sort_keys=True, separators=(",", ":"), default=str)[1:-1].encode())
            counts[key] += len(records)
        if key in identities:
            for record in records:
                identity = record.get("identity") if isinstance(record, dict) else None
                if not isinstance(identity, str) or identity in identities[key]:
                    return None
                identities[key].add(identity)
    for key, terminal in scope["components"].items():
        digests[key].update(b"]")
        if counts[key] != terminal["count"] or digests[key].hexdigest() != terminal["digest"]:
            return None
    groups = TallyLedgerGroup.objects.filter(connection=technical, company_id=scope["brand"])
    ledgers = TallyLedger.objects.filter(connection=technical, company_id=scope["brand"])
    for key, members in (("ledger_groups", groups), ("ledgers", ledgers)):
        if set(members.values_list("external_id", flat=True)) != identities[key]:
            return None
    return job.sync_run, ledgers


def _describe(dataset):
    from .source_reviews import qualified_successor, split_period

    description = {"id": dataset.pk, "name": dataset.name, "mode": dataset.mode, "status": dataset.status}
    if dataset.mode == CommercialDataset.Mode.TALLY:
        scope = qualified_successor(dataset.tally_successor_review) if dataset.tally_successor_review_id else None
        description.update(split_period(scope) if scope else {"source_kind": "COMPANY"})
    return description


def _financial_coverage(technical, *, approved=None):
    from .actual_financial import PROTOCOL
    from .company_onboarding import preparation

    approved = approved or preparation(technical)
    if not approved:
        return None
    row = TallyFinancialCheckpoint.objects.filter(
        connection=technical, source__company_guid=str(technical.dataset_observed_guid), source__version=PROTOCOL,
        source__epoch=approved.details["scope"]["epoch"],
        publication__company_id=technical.company_id, publication__connection=technical,
        publication__workspace_revision=F("workspace_revision"), publication__status="COMPLETED",
        publication__snapshot__status="COMPLETE", publication__snapshot__reconciliation__movements_verified=True,
    ).order_by("-workspace_revision").values_list("source", flat=True).first()
    return {"from": row["period_start"], "to": row["period_end"]} if row else None


def _legacy_archive_preview(brand_id, actor_id, destination):
    if not getattr(settings, "TALLY_RESTORED_LEGACY_ARCHIVE_ENABLED", False):
        return None
    with connection.cursor() as cursor:
        cursor.execute("SELECT to_regprocedure('stockflow_restore_archive.census(bigint,bigint,bigint)')")
        if cursor.fetchone()[0] is None:
            return None
        cursor.execute("SELECT stockflow_restore_archive.census(%s,%s,%s)::text",
                       [brand_id, actor_id, destination.pk])
        payload = cursor.fetchone()[0]
    return json.loads(payload) if payload else None


def _year_destination(context, destination, prepared, blockers, *, pin_required=False):
    from .company_onboarding import enabled

    if not enabled():
        try:
            require_actual_database(database_anchor_only=True)
        except APIException:
            blockers["FINANCIAL_YEAR_APPROVAL_REQUIRED"] += 1
            return None, None, None
    approval = (prepared if pin_required else
                financial_year_baseline(context.brand_id, destination.pk, 1 if context.legacy else context.revision + 2))
    if not approval or destination.mode != CommercialDataset.Mode.TALLY:
        blockers["VERIFIED_LEDGER_SYNC_REQUIRED" if pin_required else "FINANCIAL_YEAR_APPROVAL_REQUIRED"] += 1
        return None, None, None
    states = list(TallyFleetState.objects.filter(connection_id=approval.get("connection"),
        connection__company_id=context.brand_id, connection__dataset=destination,
        connection__is_enabled=True, connection__retired_at__isnull=True,
        connection__dataset_observed_guid=destination.verified_tally_company_guid,
        connection__dataset_verified_at__isnull=False, connection__dataset_verification_source="CONNECTOR_XML",
        connection__agent__pk=approval.get("agent"), connection__agent__is_active=True,
        connection__agent__revoked_at__isnull=True, connection__agent__registered_at__isnull=False,
    ).exclude(connection__status="DISABLED").exclude(connection__agent__token_hash="")
        .select_related("connection__agent")[:2])
    if len(states) != 1:
        blockers["DESTINATION_FLEET_ENROLLMENT_REQUIRED"] += 1
        return None, None, None
    state = states[0]
    technical = state.connection
    agent = technical.agent
    if (str(technical.dataset_observed_guid) != approval.get("company_guid") or technical.name != approval.get("company")
            or technical.dataset_verification_connector != agent.identifier
            or state.scope != fleet.scope_for(technical, agent, revision=state.workspace_revision)
            or CompanyIdentityEvidence.objects.filter(challenge__connection=technical,
                decision=CompanyIdentityEvidence.Decision.MISMATCH, observed_at__gte=technical.dataset_verified_at).exists()):
        blockers["DESTINATION_COMPANY_IDENTITY_REQUIRED"] += 1
        return None, None, None
    runtime = approval.get("manual_customer_refresh") or {}
    key = runtime.get("installation")
    entry = state.installations.get(key, {}) if isinstance(key, str) else {}
    if (not entry.get("secret") or entry.get("revoked") or entry.get("protocol") != fleet.PROTOCOL
            or not runtime.get("data_directory") or not runtime.get("provider_version")):
        blockers["DESTINATION_FLEET_ENROLLMENT_REQUIRED"] += 1
        return None, None, None

    if destination.status == CommercialDataset.Status.PREPARING and agent.is_preparation_only:
        if (state.pause or len(state.installations) != 1 or entry.get("window") or entry.get("last_window")
                or not TallyManagementAudit.objects.filter(connection=technical, action=YEAR_ENROLLED,
                    details__fleet_id=state.pk, details__enrollment=key, details__credential=state.scope["credential"]).exists()):
            blockers["DESTINATION_FLEET_ENROLLMENT_REQUIRED"] += 1
            return None, None, None
        if (not prepared or any(approval.get(name) != prepared.get(name) for name in (
                "connection", "agent", "company_guid", "epoch", "endpoint", "components", "profile",
            )) or any(not runtime.get(name) or runtime[name] != prepared.get(name)
                      for name in ("data_directory", "provider_version"))):
            blockers["VERIFIED_LEDGER_SYNC_REQUIRED"] += 1
            return None, None, None
        masters = _masters(destination, prepared)
        evidence = _hash({"scope": state.scope, "installation": key})
    elif destination.status == CommercialDataset.Status.ARCHIVED and not agent.is_preparation_only:
        try:
            evidence = fleet.verified_drain(state, state.pause.get("id"), historical=True)
        except APIException:
            blockers["DESTINATION_FLEET_ENROLLMENT_REQUIRED"] += 1
            return None, None, None
        # Completed master captures are deliberately superseded as balance snapshots.
        run = (TallySyncRun.objects.filter(connection=technical, company_id=context.brand_id, agent=agent,
            workspace_revision=state.workspace_revision, status="COMPLETED",
            snapshot__status__in=("COMPLETE", "SUPERSEDED"), snapshot__reconciliation__has_key=MASTER,
        ).exclude(snapshot__reconciliation__contains={"preparation_only": True}).select_related("snapshot")
            .order_by("-completed_at", "-pk").first())
        contract = run.snapshot.reconciliation[MASTER] if run else {}
        source = contract.get("source", {})
        masters = None
        if run and (source.get("epoch"), source.get("company_guid"), contract.get("reference_digest")) == (
                approval["epoch"], approval["company_guid"], _hash(approval["components"])):
            masters = run, TallyLedger.objects.filter(connection=technical, company_id=context.brand_id)
        if run is None and prepared and all(approval.get(name) == prepared.get(name) for name in
                                             ("connection", "agent", "epoch", "components", "profile")):
            masters = _masters(destination, prepared)
    else:
        blockers["DESTINATION_NOT_READY"] += 1
        return None, None, None
    if not masters:
        blockers["VERIFIED_LEDGER_SYNC_REQUIRED"] += 1
        return None, None, None
    proof = _hash({"approval": approval, "enrollment": evidence})
    if pin_required:
        proof = {"digest": proof, "pin_preparation": prepared["preparation_decision"]}
    elif approval.get("onboarding_decision"):
        proof = {"digest": proof, "decision": approval["onboarding_decision"]}
    return masters, state, proof


def _accounting_suggestions(context, source, destination):
    if source.accounting_config_state != "VERIFIED":
        return None
    config = source.accounting_config or {}
    suggestions = []

    def suggest(label, model, reference, **constraints):
        if not reference or type(reference) not in (int, str):
            return
        origin = model.objects.filter(company_id=context.brand_id, connection=source, **constraints)
        origin = origin.filter(pk=reference) if type(reference) is int else origin.filter(name__iexact=reference)
        names = list(origin.values_list("name", flat=True)[:2])
        if len(names) != 1:
            return
        candidates = list(model.objects.filter(company_id=context.brand_id, connection=destination,
            name__iexact=names[0], **constraints).order_by("pk").values("id", "name")[:2])
        status = "MATCH" if len(candidates) == 1 else "REVIEW" if candidates else "MISSING"
        suggestions.append({"field": label, "name": names[0], "status": status,
                            "candidate": candidates[0] if status == "MATCH" else None})

    suggest("Sales ledger", TallyLedger, config.get("sales_ledger_id") or config.get("sales_ledger"), is_customer=False)
    suggest("Sales voucher type", TallyVoucherType, config.get("voucher_type_id") or config.get("voucher_type"))
    suggest("Unit", TallyUnitOfMeasure, config.get("unit"))
    suggest("Customer parent group", TallyLedgerGroup, config.get("customer_parent_group"))
    taxes = config.get("tax_ledgers")
    for tax in taxes[:20] if isinstance(taxes, list) else []:
        if isinstance(tax, dict):
            suggest("GST ledger", TallyLedger, tax.get("ledger_id") or tax.get("ledger"), is_customer=False)
    mappings = TallyStockMasterConfiguration.objects.filter(company_id=context.brand_id, connection=source,
        mapping_status="VERIFIED", is_active=True, verified_stock_master__connection=source).order_by("pk")
    for master, unit in mappings.values_list("verified_stock_master_id", "unit").distinct()[:20]:
        suggest("Stock mapping", TallyStockMaster, master, unit=unit)
    return {"matches": suggestions, "sync_intervals": configured_intervals(context)}


def _preview(context, destination, scopes, actor_id):
    from .company_onboarding import active_scope, enabled, initial_sync_status

    brand_id = context.brand_id
    customers = context.scope(company_customers(brand_id))
    orders = context.scope(Order.objects.filter(customer__in=customers))
    source = {"id": None, "name": "Existing StockFlow data", "mode": context.mode, "status": "ACTIVE"}
    source_dataset = None
    if context.dataset_id:
        source_dataset = CommercialDataset.objects.select_related("tally_successor_review").get(
            pk=context.dataset_id, brand_id=brand_id)
        source = _describe(source_dataset)
    blockers = Counter()
    retained_count = 0
    source_fingerprint = None
    source_drain = None
    state = None
    fleet_status = None
    destination_state = None
    destination_proof = None
    year_switch = (context.managed and financial_year_switch_configured(brand_id)
                   and context.mode == destination.mode == CommercialDataset.Mode.TALLY)
    pin_required = bool(year_switch and enabled() and _routine_switch(source_dataset, destination))
    managed_destination = year_switch or (enabled() and destination.mode == CommercialDataset.Mode.TALLY
                                          and context.mode == CommercialDataset.Mode.STANDALONE)
    archive = {"customers": customers.count(), "orders": orders.count()}
    if context.legacy:
        retained_count = orders.filter(status__in=ORDER_SWITCH_REASONS).count()
        approval = _legacy_archive_preview(brand_id, actor_id, destination)
        if not approval or archive != {key: approval[key] for key in archive} or retained_count != approval["open_orders"]:
            blockers["LEGACY_ARCHIVE_REQUIRED"] += 1
        else:
            source_fingerprint = approval["fingerprint"]
    elif not context.available or destination.pk == context.dataset_id:
        blockers["SELECT_ANOTHER_WORKSPACE"] += 1
    else:
        readiness = _readiness_in_snapshot(brand_id, archive_open_orders=True)
        source_fingerprint = readiness["fingerprint"]
        retained_count = len(readiness["retained_open_order_ids"])
        blockers.update(row["code"] for key in ("operational", "identity", "historical") for row in readiness[key])
        if year_switch:
            active = operational_connections(brand_id, context=context).first()
            state = fleet.state_for(active) if active else None
            if not state:
                blockers["SOURCE_FLEET_ENROLLMENT_REQUIRED"] += 1
            else:
                fleet_status = readiness.get("fleet")
                approval = active_scope(active) if enabled() else None
                if approval and approval["onboarding_adopted"] and not TallySyncRun.objects.filter(
                        company_id=brand_id, connection=active, workspace_revision=context.provenance, status="COMPLETED",
                        snapshot__status__in=("COMPLETE", "SUPERSEDED"),
                        snapshot__reconciliation__master_capture__source__epoch=approval["epoch"],
                        snapshot__reconciliation__master_capture__source__company_guid=approval["company_guid"],
                        snapshot__reconciliation__master_capture__reference_digest=_hash(approval["components"])).exists():
                    blockers["SOURCE_VERIFIED_MASTER_REQUIRED"] += 1
                try:
                    source_drain = fleet.verified_drain(state, state.pause.get("id")) if state.pause.get("purpose") == "RETIREMENT" else None
                except APIException:
                    pass
                if source_drain is None:
                    blockers["FLEET_DRAIN_REQUIRED"] = 1
                archive.update(reserved_orders=OrderItem.objects.filter(order__in=orders, stock_reserved=True)
                               .order_by().values("order_id").distinct().count(),
                               pending_dispatches=orders.filter(status="PACKED").count(),
                               pending_invoices=blockers["UNRESOLVED_INVOICE_JOB"])
        elif not managed_destination and fleet.monitor_exists(brand_id):
            blockers["MANAGED_FLEET_LIFECYCLE_REQUIRED"] += 1
        if context.mode == CommercialDataset.Mode.TALLY and not year_switch and not active_test_scope(context):
            blockers["CURRENT_TALLY_LIFECYCLE_REQUIRED"] += 1
    if context.paused:
        blockers["COMMERCIAL_MAINTENANCE"] = 1
    pending_sync = TallySyncRequest.objects.filter(company_id=brand_id, status__in=("QUEUED", "CLAIMED"))
    if year_switch and state:
        # A revision change can invalidate any admitted preparation window.
        pending_sync = pending_sync.filter(Q(status="CLAIMED") |
                                           Q(connection__dataset_id__in=(context.dataset_id, destination.pk)))
    pending_sync_count = pending_sync.count()
    if pending_sync_count:
        blockers["SYNC_IN_PROGRESS"] = pending_sync_count
    if (destination.status == CommercialDataset.Status.PREPARING and destination.mode != CommercialDataset.Mode.TALLY
            or destination.status == CommercialDataset.Status.ACTIVE):
        blockers["DESTINATION_NOT_READY"] += 1

    scope = next((row for row in scopes if row["dataset"] == destination.pk), None)
    if managed_destination:
        masters, destination_state, destination_proof = _year_destination(
            context, destination, scope, blockers, pin_required=pin_required)
    else:
        masters = _masters(destination, scope) if scope and destination.mode == CommercialDataset.Mode.TALLY else None
    if not managed_destination and destination.mode == CommercialDataset.Mode.TALLY and masters is None:
        blockers["VERIFIED_LEDGER_SYNC_REQUIRED"] += 1
    destination_customers = Customer.objects.filter(company_id=brand_id, dataset=destination)
    if destination_customers.filter(import_status="REVIEW").exists():
        blockers["DESTINATION_CUSTOMER_REVIEW_REQUIRED"] += 1
    if masters:
        _, ledgers = masters
        preparing = destination.status == CommercialDataset.Status.PREPARING
        if (preparing and (destination_customers.exists() or ledgers.filter(customer__isnull=False).exists())) or (
            not preparing and (
                ledgers.filter(is_customer=True).exclude(
                    customer__company_id=brand_id, customer__dataset=destination, customer__tally_ledger_id=F("pk"),
                ).exists() or destination_customers.filter(source="TALLY").exclude(tally_ledger__in=ledgers).exists()
            )
        ):
            blockers["DESTINATION_CUSTOMER_REVIEW_REQUIRED"] += 1
    preview = {
        "current": source, "destination": _describe(destination), "workspace": context.metadata(),
        "archive": {**archive, "open_orders": retained_count},
        "initial_migration": context.legacy,
        "destination_customers": masters[1].filter(is_customer=True).count() if masters else destination_customers.count(),
        "destination_suppliers": masters[1].filter(party_type="SUPPLIER").count() if masters else None,
        "pending_sync": pending_sync_count,
        "blockers": [{"code": code, "count": count} for code, count in sorted(blockers.items())],
    }
    if pin_required:
        preview["pin_required"] = True
    proof = {"source": source_fingerprint, "run": masters[0].pk if masters else None}
    if scope and scope.get("preparation_decision") and destination.status == CommercialDataset.Status.PREPARING:
        preview["initial_sync"] = initial_sync_status(brand_id, scope["connection"], scope["preparation_decision"])
    if managed_destination:
        proof.update(source_drain=source_drain, destination_enrollment=destination_proof)
        preview["fleet"] = ({key: fleet_status[key] for key in ("state", "purpose", "guidance")}
                            if fleet_status else None)
        if state:
            source["financial_coverage"] = _financial_coverage(state.connection)
        if destination_state:
            technical = destination_state.connection
            preview["destination"]["financial_coverage"] = _financial_coverage(technical)
            preview["invoice_configuration"] = technical.accounting_config_state
        preview["can_pause_for_switch"] = bool(destination_state and not context.paused and state and not state.pause
                                               and not blockers["SOURCE_VERIFIED_MASTER_REQUIRED"])
        if state and destination_state and (suggestions := _accounting_suggestions(context, state.connection,
                                                                                  destination_state.connection)):
            preview["accounting_suggestions"] = suggestions
    return preview, proof, masters, destination_state


def _routine_switch(source, destination):
    if (source is None or source.tally_successor_review_id or destination.tally_successor_review_id
            or not source.verified_tally_company_guid or not destination.verified_tally_company_guid
            or source.verified_tally_company_guid == destination.verified_tally_company_guid):
        return False
    return CommercialDataset.objects.filter(brand_id=source.brand_id, mode="TALLY",
        verified_tally_company_guid__in=(source.verified_tally_company_guid, destination.verified_tally_company_guid),
    ).count() == 2


def _approve_pin_switch(request, context, state, proof, confirmation):
    from .company_onboarding import ACTIVATE, REQUEST

    attempts = caches["realtime"]
    key = f"workspace-switch-pin:{context.brand_id}:{request.user.pk}"
    failures = attempts.get(key, 0)
    if failures >= PIN_ATTEMPT_LIMIT:
        raise Throttled(wait=PIN_ATTEMPT_AGE)
    error = check_admin_pin(request, required=True)
    if error is not None:
        attempts.set(key, failures + 1, timeout=PIN_ATTEMPT_AGE)
        error["Cache-Control"] = PRIVATE["Cache-Control"]
        return error

    audit = TallyManagementAudit.objects.filter(company_id=context.brand_id, connection=state.connection)
    request_row = audit.filter(action=REQUEST, details__source_revision=context.revision,
                               actor=request.user).order_by("-pk").first()
    if request_row is None:
        request_row = audit.create(company_id=context.brand_id, connection=state.connection, actor=request.user,
                                   action=REQUEST, details={"source_revision": context.revision})
    enrollment = proof["destination_enrollment"]
    decision = audit.create(company_id=context.brand_id, connection=state.connection, actor=request.user,
        action=ACTIVATE, details={"source_revision": context.revision, "target_revision": context.revision + 2,
            "source_dataset": context.dataset_id, "request": request_row.pk,
            "preparation": enrollment["pin_preparation"], "pin_preview_sha256": sha256(confirmation.encode()).hexdigest(),
            "adopt_active": False})
    enrollment["decision"] = decision.pk
    attempts.delete(key)
    return None


def _apply_switch(context, destination, preview, proof, masters, destination_state, actor):
    from .automatic_onboarding import INSTALLED
    from .company_onboarding import preparation

    brand = context.brand_id
    datasets = CommercialDataset.objects.filter(brand_id=brand)
    now = timezone.now()
    if masters and destination.status == CommercialDataset.Status.PREPARING:
        run, ledgers = masters
        with batch_customer_publication_changes(brand, destination.pk):
            _publish_customers(run, ledger_ids=ledgers.filter(is_customer=True).values_list("pk", flat=True))
        if ledgers.filter(is_customer=True).exclude(
            customer__dataset=destination, customer__company_id=brand, customer__tally_ledger_id=F("pk"),
        ).exists():
            raise ValidationError("Customer publication did not match the verified ledger identities.")
    archive_id = context.dataset_id
    if context.legacy:
        try:
            with connection.cursor() as cursor:
                cursor.execute("SELECT stockflow_restore_archive.apply(%s,%s,%s,%s)",
                    [brand, actor.pk, destination.pk, proof["source"]])
                archive_id = cursor.fetchone()[0]
        except IntegrityError as exc:
            raise ValidationError("The archive preview changed. Review the migration again.") from exc
    else:
        datasets.filter(pk=archive_id).update(status="ARCHIVED", archived_at=now)
        datasets.filter(pk=destination.pk).update(status="ACTIVE", activated_at=now, archived_at=None)
    updated = _load_operating_context(brand)
    if destination_state:
        agent = destination_state.connection.agent
        fleet.audit(destination_state, "FINANCIAL_YEAR_FLEET_ACTIVATED", actor,
                    previous_pause=destination_state.pause, proof=proof, revision=updated.revision)
        if agent.is_preparation_only:
            agent.is_preparation_only = False
            agent.save(update_fields=["is_preparation_only"])
        destination_state.scope = fleet.scope_for(destination_state.connection, agent, revision=updated.revision)
        destination_state.workspace_revision = updated.revision
        destination_state.pause = {}
        destination_state.save(update_fields=["scope", "workspace_revision", "pause"])
    expected = [masters[0].connection_id] if masters else []
    expected_revision = 1 if context.legacy else context.revision + 2
    if (updated.dataset_id != destination.pk or updated.revision != expected_revision
            or list(operational_connections(brand, context=updated).values_list("pk", flat=True)) != expected):
        raise ValidationError("The workspace did not switch.")
    TallyManagementAudit.objects.create(company_id=brand, actor=actor,
        connection=masters[0].connection if masters else None, action=SWITCHED, details={
            "previous_dataset_id": archive_id, "dataset_id": destination.pk,
            "workspace_revision": updated.revision, "archive": preview["archive"], "proof": proof,
        })
    if destination_state and (approved := preparation(destination_state.connection)) and (
            approved.details["scope"].get("automatic_contract") == INSTALLED):
        from .routine_financial import _checkpoint

        scope = {**approved.details["scope"], "workspace_revision": updated.provenance}
        if not _checkpoint(destination_state.connection, scope):
            rows = TallySyncRequest.objects.filter(company_id=brand, connection=destination_state.connection,
                                                   workspace_revision=updated.provenance)
            if not rows.filter(status__in=("QUEUED", "CLAIMED")).exists():
                rows.create(company_id=brand, connection=destination_state.connection,
                            workspace_revision=updated.provenance, requested_by=actor, scheduling={"origin": "manual"})

    record_change(brand, "workspace", brand, "updated")
    return {"workspace": updated.metadata(), "active": {**_describe(destination), "status": "ACTIVE"}}

def activate_empty_initial(technical, actor_id, revision):
    from .scheduling import active_request_administrator

    with commercial_operation(technical.company_id) as context:
        if context.legacy or context.mode != CommercialDataset.Mode.STANDALONE or context.revision != revision:
            return
        if not active_request_administrator(actor_id, technical.company_id) or not workspace_switch_enabled(context.brand_id):
            return
        actor = get_user_model().objects.get(pk=actor_id)
        preview, proof, masters, state = _preview(context, technical.dataset, approved_baselines(context.brand_id), actor.pk)
        if preview["blockers"] or preview["archive"]["customers"] or preview["archive"]["orders"] or not masters or not state:
            return
        _apply_switch(context, technical.dataset, preview, proof, masters, state, actor)


class WorkspaceSwitchView(APIView):
    permission_classes = [IsTallyAdmin]

    def get(self, request, dataset_id=None):
        from .company_onboarding import enabled as onboarding_enabled

        brand = _admin_brand(request.user)
        enabled = workspace_switch_enabled(brand)
        with commercial_operation(brand, lane="accounting", shared_lane=True, allow_paused=True) as context:
            datasets = CommercialDataset.objects.filter(brand_id=brand).select_related("tally_successor_review").order_by("name", "pk")
            if dataset_id is None:
                return Response({"workspace": context.metadata(), "datasets": [_describe(row) for row in datasets],
                                 "switch_enabled": enabled, "onboarding_enabled": onboarding_enabled()}, headers=PRIVATE)
            if not enabled:
                raise PermissionDenied("Workspace switching is unavailable on this backend.")
            destination = self.destination(datasets, dataset_id)
            preview, proof, _, _ = _preview(context, destination, approved_baselines(brand), request.user.pk)
            if not preview["blockers"]:
                preview["confirmation"] = signing.dumps(
                    {"actor": request.user.pk, "preview": preview, "proof": proof}, salt=SALT,
                )
            # This display count includes local customers retained in the
            # destination. The signed preview counts imported customer ledgers
            # for reconciliation before activation.
            if destination.status != CommercialDataset.Status.PREPARING:
                preview["destination_existing_customers"] = Customer.objects.filter(
                    company_id=brand, dataset=destination,
                ).count()
            return Response(preview, headers=PRIVATE)

    def post(self, request, dataset_id=None):
        brand = _admin_brand(request.user)
        if not workspace_switch_enabled(brand):
            raise PermissionDenied("Workspace switching is unavailable on this backend.")
        if (dataset_id is None or not isinstance(request.data, dict)
                or request.headers.get("X-StockFlow-Commercial-Protocol") != str(COMMERCIAL_PROTOCOL)):
            raise ValidationError("Confirm the archive preview using the current app.")
        if request.data.get("action") == "pause_for_switch":
            with commercial_operation(brand) as context:
                check_workspace(request, context)
                destination = self.destination(CommercialDataset.objects.filter(brand_id=brand), dataset_id)
                preview, _, _, _ = _preview(context, destination, approved_baselines(brand), request.user.pk)
                if not preview.get("can_pause_for_switch"):
                    raise ValidationError("Review the next company's switch readiness before pausing the fleet.")
                source = operational_connections(brand, context=context).get()
                return Response(fleet.open_pause(fleet.state_for(source), request.user, "RETIREMENT"), headers=PRIVATE)
        if request.data.get("archive_current") is not True:
            raise ValidationError("Confirm the archive preview using the current app.")
        try:
            confirmation = request.data.get("confirmation")
            approved = signing.loads(confirmation if isinstance(confirmation, str) else "", salt=SALT, max_age=300)
            if approved.get("preview", {}).get("pin_required"):
                signing.loads(confirmation, salt=SALT, max_age=PIN_PREVIEW_AGE)
        except signing.BadSignature as exc:
            raise ValidationError("The switch preview expired. Review it again.") from exc
        with commercial_operation(brand) as context:
            check_workspace(request, context)
            datasets = CommercialDataset.objects.filter(brand_id=brand).select_related("tally_successor_review")
            destination = self.destination(datasets, dataset_id)
            preview, proof, masters, destination_state = _preview(context, destination, approved_baselines(brand), request.user.pk)
            if preview["blockers"] or approved != {"actor": request.user.pk, "preview": preview, "proof": proof}:
                raise ValidationError("Workspace readiness changed. Review the archive preview again.")
            if preview.get("pin_required"):
                error = _approve_pin_switch(request, context, destination_state, proof, confirmation)
                if error is not None:
                    return error
            return Response(_apply_switch(context, destination, preview, proof, masters, destination_state, request.user),
                            headers=PRIVATE)

    @staticmethod
    def destination(datasets, dataset_id):
        dataset = datasets.filter(pk=dataset_id).first()
        if not dataset:
            raise NotFound("Workspace not found.")
        return dataset
