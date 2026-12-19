"""Evidence for category and item mappings in the operational Tally connection."""

from django.db.models import Q

from .company_onboarding import governed_connections
from .connection_lifecycle import master_record_id, normalized_guid
from .master_sync import PARTIAL_ACTUAL, verified_masters_enabled
from .models import TallyStockMaster, TallySyncRun


def exclude_financial_captures(runs):
    return runs.exclude(snapshot__reconciliation__has_any_keys=["financial_capture", "ledger_vouchers"])


def completed_master_runs(connection_id, company_id, workspace_revision):
    runs = exclude_financial_captures(TallySyncRun.objects.filter(
        company_id=company_id, connection_id=connection_id,
        workspace_revision=workspace_revision, status="COMPLETED",
        completed_at__isnull=False,
    )).exclude(
        snapshot__reconciliation__has_key="master_capture",
        snapshot__reconciliation__master_capture__source__version__in=PARTIAL_ACTUAL)
    verified_baseline = (~Q(snapshot__reconciliation__has_key="master_capture")
                         | Q(snapshot__reconciliation__master_baseline=True))
    if not verified_masters_enabled():
        verified_baseline |= ~Q(connection_id__in=governed_connections().values("pk"))
    runs = runs.filter(verified_baseline)
    return runs.order_by("-completed_at", "-pk")


def current_master_run(connection, context):
    runs = completed_master_runs(connection.pk, connection.company_id, context.provenance)
    if verified_masters_enabled(connection.pk):
        runs = runs.select_related("snapshot")
    return runs.first()


def seen_in_master_run(master, run):
    return master_observed_at(master, run) is not None


def verified_master_baseline(run):
    return bool(run and verified_masters_enabled(run.connection_id)
                and hasattr(run, "snapshot") and run.snapshot.reconciliation.get("master_baseline"))


def master_observed_at(master, run):
    from .master_sync import COMPONENT_BY_MODEL, master_checkpoint

    if not run or not master or not master.last_seen_at:
        return None
    if verified_master_baseline(run):
        component = COMPONENT_BY_MODEL.get(type(master))
        checkpoint = master_checkpoint(run, component)
        actual_company = (checkpoint.source["company_guid"] if checkpoint and
                          checkpoint.source.get("verification") == "INDEPENDENT_REFERENCE" else None)
        identity = master_record_id(master.external_id, actual_company)
        if (not checkpoint or not run.started_at <= master.last_seen_at <= checkpoint.publication.completed_at
                or not identity or identity.replace("-", "") not in checkpoint.evidence["usable"]):
            return None
        observations = [checkpoint.publication.source_snapshot_at]
        if component == "stock_masters":
            dependencies = ["units"]
            if checkpoint.evidence["records"][identity]["parent"]:
                dependencies.append("stock_groups")
            for dependency in dependencies:
                proof = master_checkpoint(run, dependency)
                if proof is None:
                    return None
                observations.append(proof.publication.source_snapshot_at)
        return min(observations)
    return run.completed_at if run.started_at <= master.last_seen_at <= run.completed_at else None


def master_sync_observed_at(run):
    if not verified_master_baseline(run):
        return run.completed_at if run else None
    from .master_sync import COMPONENTS, master_checkpoint

    observations = [proof.publication.source_snapshot_at for component in COMPONENTS
                    if (proof := master_checkpoint(run, component))]
    return max(observations, default=None)


def piece_unit(unit):
    return unit.strip().casefold() in {"pc", "pcs", "piece", "pieces", "no", "nos", "number", "numbers"}


def valid_hsn(hsn):
    return hsn.isascii() and hsn.isdigit() and len(hsn) in {4, 6, 8}


def invoice_setup_stock_master(connection):
    config = connection.accounting_config or {}
    masters = TallyStockMaster.objects.filter(company_id=connection.company_id, connection=connection)
    if master_id := config.get("invoice_stock_master_id"):
        return masters.filter(pk=master_id).first()
    identity = master_record_id(config.get("invoice_stock_catalog_id"), _native_company(connection))
    if identity:
        matches = list(masters.alias(identity=normalized_guid("external_id")).filter(identity=identity.replace("-", ""))[:2])
        if len(matches) == 1:
            return matches[0]
    return None


def _native_company(connection):
    from .master_sync import active_actual_baseline

    scope = active_actual_baseline()
    if (scope.get("connection") == connection.pk and scope.get("dataset") == connection.dataset_id
            and scope.get("company_guid") == str(connection.dataset_observed_guid)):
        return connection.dataset_observed_guid
    return None


def stock_master_identity_issue(master):
    scope = _native_company(master.connection)
    identity = master_record_id(master.external_id, scope)
    if not identity or master_record_id(master.guid, scope) != identity:
        return "stock_master_identity_unverified"

    peers = TallyStockMaster.objects.filter(
        connection_id=master.connection_id,
    ).exclude(pk=master.pk).alias(
        external_identity=normalized_guid("external_id"), observed_identity=normalized_guid("guid"),
    ).filter(Q(external_identity=identity.replace("-", "")) | Q(observed_identity=identity.replace("-", "")))
    if peers.exists():
        return "stock_master_identity_ambiguous"
    return None


def explicit_mapping_issue(connection, config, master, *, ambiguous=None):
    if config is None:
        return "category_mapping_missing"
    if config.company_id != connection.company_id:
        return "stock_mapping_scope_invalid"
    if (config.mapping_status != "VERIFIED" or not master or master.company_id != connection.company_id
            or master.connection_id != connection.pk):
        return "stock_mapping_unverified"
    scope = _native_company(connection)
    identity = master_record_id(master.external_id, scope)
    if not identity or master_record_id(config.verified_tally_identity, scope) != identity:
        return "stock_master_identity_changed"
    if ambiguous is None:
        issue = stock_master_identity_issue(master)
        if issue:
            return issue
    elif master_record_id(master.guid, scope) != identity:
        return "stock_master_identity_unverified"
    elif ambiguous:
        return "stock_master_identity_ambiguous"
    if master.hsn != config.hsn or not valid_hsn(master.hsn):
        return "stock_master_hsn_invalid"
    if master.unit.strip().casefold() != config.unit.strip().casefold() or not piece_unit(master.unit):
        return "stock_master_unit_incompatible"
    return None
