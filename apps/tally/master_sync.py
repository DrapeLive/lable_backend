"""Verified master-only publication for isolated providers."""

import json
from collections import defaultdict
from re import fullmatch

from django.conf import settings
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.business.datasets import commercial_operation, operating_context
from apps.customers.models import Customer

from . import serializers
from .company_observations import credential_fingerprint
from .connection_lifecycle import guid, master_record_id, normalized_guid
from .models import (
    TallyAgent, TallyGstRegistration, TallyLedger, TallyLedgerGroup, TallyMasterCheckpoint,
    TallyStockGroup, TallyStockMaster, TallySyncBatch, TallySyncRun, TallyUnitOfMeasure, TallyVoucherType,
)
from .operating_scope import require_operational_connection

MASTER = "master_capture"
ACTUAL = "TALLY_XML_FULL_V1"
ACTUAL_CUSTOMERS = "TALLY_XML_CUSTOMERS_V1"
ACTUAL_CATALOG = "TALLY_XML_CUSTOMER_CATALOG_V1"
ACTUAL_SETUP = "TALLY_XML_INVOICE_SETUP_V1"
ACTUAL_LEDGER_ADDITIONS = "TALLY_XML_LEDGER_ADDITIONS_V1"
LEDGER_REFERENCE_CHANGED = "Existing Tally ledgers or groups changed. Refresh the verified master reference before publishing."
NAMED_LEDGER_FIELDS = {
    "name", "group_external_id", "mobile", "phone", "email", "address",
    "state", "gstin", "gst_registration_type", "bill_credit_period",
}
MAX_NAMED_LEDGER_READS = 20
CATALOG_PROFILES = (ACTUAL_CATALOG, ACTUAL_SETUP)
SEALED_PARTIAL_ACTUAL = (ACTUAL_CUSTOMERS, *CATALOG_PROFILES)
PARTIAL_ACTUAL = (*SEALED_PARTIAL_ACTUAL, ACTUAL_LEDGER_ADDITIONS)
ADMISSION = "actual_master"
SYNTHETIC_REFERENCE = "SYNTHETIC_MASTER_CENSUS_V1"
PROFILE = {
    "edition": "StockFlow isolated fixture", "version": "1", "transport": "synthetic",
    "normalization": 1, "verification": "SYNTHETIC", "identity": "GUID",
    "window": "frozen lower-exclusive upper-inclusive", "order": "marker+guid",
    "pagination": "contiguous manifest pages", "deletions": "explicit tombstones",
    "terminal": "manifest count and digest", "reset": "explicit source epoch",
}
COMPONENTS = {
    "ledger_groups": (serializers.TallyGroupInputSerializer, TallyLedgerGroup),
    "stock_groups": (serializers.TallyStockGroupInputSerializer, TallyStockGroup),
    "units": (serializers.TallyUnitInputSerializer, TallyUnitOfMeasure),
    "ledgers": (serializers.TallyLedgerInputSerializer, TallyLedger),
    "stock_masters": (serializers.TallyStockMasterInputSerializer, TallyStockMaster),
    "voucher_types": (serializers.TallyVoucherTypeInputSerializer, TallyVoucherType),
    "gst_registrations": (serializers.TallyGstRegistrationInputSerializer, TallyGstRegistration),
}
COMPONENT_BY_MODEL = {model: component for component, (_, model) in COMPONENTS.items()}
CATALOG_FIELDS = {
    "stock_groups": {"external_id", "guid", "name", "parent_external_id", "path", "depth"},
    "units": {"external_id", "guid", "name", "formal_name", "decimal_places"},
    "stock_masters": {"external_id", "guid", "name", "parent_group", "unit"},
}
ACTUAL_COMPONENTS = {ACTUAL: COMPONENTS.keys(), ACTUAL_CUSTOMERS: {"ledger_groups", "ledgers"},
                     ACTUAL_LEDGER_ADDITIONS: {"ledger_groups", "ledgers"},
                     ACTUAL_CATALOG: {"ledger_groups", "ledgers", *CATALOG_FIELDS},
                     ACTUAL_SETUP: {"ledger_groups", "ledgers", "voucher_types", *CATALOG_FIELDS}}
MAX_ROWS = 500
MAX_BYTES = 8 * 1024 * 1024


def complete_actual_components(profile, components):
    required = ACTUAL_COMPONENTS[profile]
    return components == required or (
        profile == ACTUAL_SETUP and components == required | {"gst_registrations"}
    )


def financial_year_baseline(brand_id, dataset_id, revision):
    """Find an explicit approval for this commercial revision in the isolated database."""
    from . import company_onboarding

    if company_onboarding.enabled():
        return company_onboarding.activation_scope(brand_id, dataset_id, revision)
    root = getattr(settings, "TALLY_ACTUAL_MASTER_BASELINE", None) or {}
    profiles = getattr(settings, "TALLY_FINANCIAL_YEAR_MASTER_BASELINES", ())
    if not root or root.get("commercial_testing_brand") != brand_id or not dataset_id or not revision:
        return None
    candidates = [profile for profile in profiles if isinstance(profile, dict)
                  and profile.get("commercial_testing_brand") == brand_id
                  and profile.get("workspace_revision") == revision]
    if root.get("workspace_revision") == revision:
        candidates.append(root)
    if len(candidates) != 1:
        return None
    approval = candidates[0]
    if (approval.get("dataset") != dataset_id or approval.get("database") != root.get("database")
            or approval.get("database_host") != root.get("database_host")
            or not guid(approval.get("epoch")) or not guid(approval.get("company_guid"))
            or not isinstance(approval.get("components"), dict)
            or approval.get("profile", ACTUAL) not in ACTUAL_COMPONENTS
            or not complete_actual_components(approval.get("profile", ACTUAL), approval["components"].keys())):
        return None
    if any(isinstance(other, dict) and other.get("epoch") == approval["epoch"]
           and other.get("company_guid") != approval["company_guid"] for other in (*profiles, root)):
        return None
    return approval


def financial_year_switch_configured(brand_id):
    from . import company_onboarding

    if company_onboarding.enabled():
        return type(brand_id) is int and brand_id > 0
    root = getattr(settings, "TALLY_ACTUAL_MASTER_BASELINE", None) or {}
    return (getattr(settings, "TALLY_FINANCIAL_YEAR_SWITCH_ENABLED", False)
            and type(brand_id) is int and root.get("commercial_testing_brand") == brand_id)


def active_actual_baseline():
    root = getattr(settings, "TALLY_ACTUAL_MASTER_BASELINE", None) or {}
    if not root or not financial_year_switch_configured(root.get("commercial_testing_brand")):
        return root
    context = operating_context(root.get("commercial_testing_brand"))
    if context.mode != "TALLY":
        return {}
    return financial_year_baseline(context.brand_id, context.dataset_id, context.provenance) or {}


def verified_masters_enabled(connection_id=None):
    from . import company_onboarding

    return (getattr(settings, "TALLY_SYNTHETIC_MASTER_ENABLED", False)
            or bool(getattr(settings, "TALLY_ACTUAL_MASTER_BASELINE", None))
            or bool(connection_id and company_onboarding.governed(connection_id)))


def require_synthetic(connection, actor):
    from .invoice_rehearsal import _require_disposable_database

    if not getattr(settings, "TALLY_SYNTHETIC_MASTER_ENABLED", False) or not isinstance(actor, TallyAgent):
        raise PermissionDenied("The installed provider has no verified incremental master profile.")
    _require_disposable_database(financial=True)
    _require_registered(connection, actor)


def _require_registered(connection, actor):
    if not isinstance(actor, TallyAgent):
        raise PermissionDenied("Verified company and registered connector required.")
    if (actor.connection_id != connection.pk or actor.registered_at is None or not actor.token_hash
            or actor.is_preparation_only or not connection.dataset_id or not connection.dataset_observed_guid):
        raise PermissionDenied("Verified company and registered connector required.")


def require_actual_database(*, database_anchor_only=False):
    from django.db import connection as database

    from .invoice_rehearsal import _require_disposable_database

    approved = getattr(settings, "TALLY_ACTUAL_MASTER_BASELINE", None)
    if not approved:
        raise PermissionDenied("Actual master synchronization requires a locally approved baseline.")
    if (database.settings_dict["NAME"] != approved["database"] or any(getattr(settings, flag, False) for flag in (
                "TALLY_OUTBOUND_WRITES_ENABLED", "TALLY_INVOICE_WRITES_ENABLED", "TALLY_LEDGER_WRITES_ENABLED",
                "TALLY_TEST_IMPORT_ENABLED", "TALLY_OPTIONAL_VOUCHER_ENABLED",
            ))):
        raise PermissionDenied("Actual master baseline is outside its approved local scope.")
    if getattr(settings, "TALLY_ACTUAL_DOCKER_QUALIFICATION", False):
        if (database.vendor != "postgresql"
                or database.settings_dict["HOST"] != approved["database_host"]):
            raise PermissionDenied("This is outside the approved isolated Docker database.")
        if approved.get("restored_connector") is True:
            from .prepared_sync import approved_baseline

            restored = approved_baseline(approved.get("commercial_testing_brand"))
            runtime = approved.get("manual_customer_refresh") or {}
            if (not restored or not getattr(settings, "TALLY_RESTORED_TEST_CONNECTOR_ENABLED", False)
                    or not approved["database"].startswith("stockflow_restored_test_")
                    or any(approved.get(key) != restored.get(key) for key in (
                        "database", "database_host", "connection", "dataset", "agent", "company_guid",
                        "endpoint", "epoch", "components", "profile",
                    )) or any(runtime.get(key) != restored.get(key) for key in ("data_directory", "provider_version"))):
                raise PermissionDenied("This is outside the approved restored test connector.")
            with database.cursor() as cursor:
                cursor.execute("SELECT datname, session_user, shobj_description(oid, 'pg_database') "
                               "FROM pg_database WHERE datname = current_database()")
                if cursor.fetchone() != (approved["database"], approved["database_role"],
                                         f"StockFlow restored connector {approved['epoch']}"):
                    raise PermissionDenied("The restored test connector database identity does not match.")
            if database_anchor_only:
                return approved
            active = active_actual_baseline()
            if not active:
                raise PermissionDenied("This financial year has no approved active source baseline.")
            return active
        if not approved["database"].startswith("stockflow_13b1_"):
            raise PermissionDenied("This is outside the approved isolated Docker database.")
        with database.cursor() as cursor:
            cursor.execute("""SELECT datname, current_setting('data_directory'), shobj_description(oid, 'pg_database')
                              FROM pg_database WHERE datname = current_database()""")
            if cursor.fetchone() != (approved["database"], approved["database_directory"],
                                     f"StockFlow Phase 13B.1 {approved['epoch']}"):
                raise PermissionDenied("The isolated Docker database identity does not match.")
    else:
        _require_disposable_database(financial=True)
    if database_anchor_only:
        return approved
    active = active_actual_baseline()
    if not active:
        raise PermissionDenied("This financial year has no approved active source baseline.")
    return active


def require_actual(connection, actor):
    from . import company_onboarding
    from .automatic_onboarding import INSTALLED

    approved = company_onboarding.active_scope(connection) if company_onboarding.enabled() else require_actual_database()
    _require_registered(connection, actor)
    if (not approved or connection.pk != approved["connection"] or connection.dataset_id != approved["dataset"]
            or actor.pk != approved["agent"] or str(connection.dataset_observed_guid) != approved["company_guid"]
            or operating_context(connection.company_id).provenance != approved["workspace_revision"]):
        raise PermissionDenied("Actual master baseline is outside its approved company and generation.")
    if approved.get("automatic_contract") == INSTALLED:
        return approved
    qualified = settings.TALLY_CUSTOMER_CENSUS_QUALIFICATIONS.get(approved.get("provider_version")) or {}
    if (isinstance(qualified, dict) and approved.get("onboarding_decision") and approved.get("profile") in SEALED_PARTIAL_ACTUAL
            and qualified.get("edition") == approved.get("provider_edition")
            and fullmatch(r"[0-9a-f]{64}", str(qualified.get("evidence_digest", "")))):
        checkpoints = _rows(connection.pk, approved["workspace_revision"]).filter(
            component__in=("ledger_groups", "ledgers"), recovery_reason="", source__epoch=approved["epoch"],
            source__company_guid=approved["company_guid"], source__version__in=PARTIAL_ACTUAL,
        )
        if checkpoints.count() == 2:
            fields = qualified.get("named_ledger_fields", [])
            if (not isinstance(fields, list) or any(not isinstance(field, str) or field not in NAMED_LEDGER_FIELDS
                                                    for field in fields)):
                fields = []
            return {**approved, "routine_ledger_additions": True, "customer_statistics": True,
                    "named_ledger_fields": sorted(set(fields))}
    return approved


def admission(contract):
    return ADMISSION if contract.get("source", {}).get("version") in ACTUAL_COMPONENTS else "synthetic_master"


def actual_scope(approved):
    from .automatic_onboarding import INSTALLED

    return {**{key: approved[key] for key in ("endpoint", "company", "company_guid", "epoch", "components")},
            "profile": approved.get("profile", ACTUAL),
            "routine_ledger_additions": actual_profile_allowed(approved, ACTUAL_LEDGER_ADDITIONS),
            "customer_statistics": approved.get("customer_statistics", False),
            "named_ledger_fields": approved.get("named_ledger_fields", []),
            "observe_voucher_classes": approved.get("profile") == ACTUAL_SETUP,
            "installed_initial": approved.get("automatic_contract") == INSTALLED,
            "refresh_invoice_catalog": approved.get("profile") == ACTUAL_SETUP,
            **({"provider_runtime": {key: approved[key] for key in ("data_directory", "provider_version")}}
               if approved.get("onboarding_decision") else {})}


def actual_profile_allowed(approved, profile):
    sealed = approved.get("profile", ACTUAL)
    if profile == ACTUAL_LEDGER_ADDITIONS:
        return (sealed in SEALED_PARTIAL_ACTUAL and approved.get("routine_ledger_additions") is True
                and {"ledger_groups", "ledgers"} <= approved["components"].keys())
    return profile == sealed


def require_profile(connection, actor, profile):
    if profile == ADMISSION:
        return require_actual(connection, actor)
    return require_synthetic(connection, actor)


def _rows(connection_id, revision):
    return TallyMasterCheckpoint.objects.filter(connection_id=connection_id, workspace_revision=revision)


def read_checkpoints(connection, revision):
    rows = _rows(connection.pk, revision).values(
        "component", "publication__sync_id", "baseline__sync_id", "source", "cursor", "digest", "recovery_reason",
    )
    return {row["component"]: {
        "publication": str(row["publication__sync_id"]), "baseline": str(row["baseline__sync_id"]),
        **{key: row[key] for key in ("source", "cursor", "digest", "recovery_reason")},
    } for row in rows}


def fingerprint_page(connection, revision, data):
    from django.db import connection as database
    from .services import SyncConflict

    component = data.get("component")
    if not isinstance(component, str) or component not in COMPONENTS:
        raise ValidationError("Invalid fingerprint component.")
    after = _master_identity(data["after"], connection.dataset_observed_guid) if data.get("after") is not None else ""
    # Scope, pin and read the evidence in one statement. Only one bounded page crosses the DB connection.
    scoped = _rows(connection.pk, revision).filter(
        component=component, publication__sync_id=_identity(data.get("publication")),
        baseline__sync_id=_identity(data.get("baseline")), digest=_digest(data.get("digest")), recovery_reason="",
        connection__company_id=connection.company_id, connection__dataset_id=connection.dataset_id,
        source__company_guid=str(connection.dataset_observed_guid),
    ).order_by().values("evidence")
    sql, params = scoped.query.sql_with_params()
    with database.cursor() as cursor:
        cursor.execute(f"""
            SELECT page.key, page.hash, page.total FROM ({sql}) AS checkpoint
            CROSS JOIN LATERAL (
                WITH census AS MATERIALIZED (
                    SELECT key, value->>'transport' AS hash FROM jsonb_each(checkpoint.evidence->'records')
                ), slice AS (
                    SELECT key, hash FROM census WHERE key COLLATE "C" > %s ORDER BY key COLLATE "C" LIMIT %s
                )
                SELECT slice.key, slice.hash, size.total FROM (SELECT count(*) AS total FROM census) size
                LEFT JOIN slice ON TRUE
            ) AS page
            WHERE %s = '' OR (checkpoint.evidence->'records') ? %s ORDER BY page.key COLLATE "C"
        """, (*params, after, MAX_ROWS + 1, after, after))
        rows = cursor.fetchall()
    if not rows:
        raise SyncConflict("Master fingerprint publication changed. Read a fresh checkpoint.")
    page = [(key, value) for key, value, _ in rows[:MAX_ROWS] if key is not None]
    return {"component": component, "publication": data["publication"], "baseline": data["baseline"],
            "digest": data["digest"], "after": after or None, "fingerprints": dict(page), "count": rows[0][2] or 0,
            "next": page[-1][0] if len(rows) > MAX_ROWS else None}


def checkpoint_diagnostics(connection, revision):
    result = {}
    for row in _rows(connection.pk, revision).select_related("publication__snapshot", "baseline").defer("evidence"):
        reconciliation = row.publication.snapshot.reconciliation
        manifest = reconciliation.get(MASTER, {}).get("components", {}).get(row.component, {})
        profile = row.source.get("version")
        strategy = manifest.get("strategy")
        # Prepared invoice catalogs use a complete verified capture with count-only component manifests.
        if strategy is None and reconciliation.get("preparation_only") is True and profile == ACTUAL_SETUP:
            strategy = "FULL"
        result[row.component] = {
            "actual": profile in ACTUAL_COMPONENTS, "profile": profile, "strategy": strategy,
            "initial": strategy is not None and manifest.get("previous") is None,
            "cursor": row.cursor, "last_full": row.baseline.source_snapshot_at,
            "last_observed": row.publication.source_snapshot_at, "recovery_reason": row.recovery_reason or None,
        }
    return result


def _identity(value):
    key = guid(value)
    if not key:
        raise ValidationError("The source record or window lacks a stable GUID.")
    return str(key)


def _master_identity(value, company_guid):
    key = master_record_id(value, company_guid)
    if key is None:
        raise ValidationError("The source record lacks a stable master identity for this company.")
    return key


def _int(value, upper=(2**53 - 1)):
    if type(value) is not int or not 0 <= value <= upper:
        raise ValidationError("Invalid source boundary or manifest count.")
    return value


def _digest(value):
    if not isinstance(value, str) or len(value) != 64 or any(ch not in "0123456789abcdef" for ch in value):
        raise ValidationError("Expected a SHA-256 manifest digest.")
    return value


def _hash(value):
    from .services import canonical_hash

    return canonical_hash(value)


def capture_contract(connection, actor, data):
    from .automatic_onboarding import INSTALLED, verified_catalog
    from .routine_financial import MAX_EVIDENCE_AGE

    raw = data[MASTER]
    requested = raw.get("profile")
    actual = isinstance(requested, str) and requested in ACTUAL_COMPONENTS
    routine = requested == ACTUAL_LEDGER_ADDITIONS
    approved = require_profile(connection, actor, ADMISSION if actual else "synthetic_master")
    installed = actual and approved.get("automatic_contract") == INSTALLED and requested == ACTUAL_SETUP
    catalog_proof = verified_catalog(raw.get("provider_census")) if installed else None
    statistics = routine and approved.get("customer_statistics") is True
    named_fields = approved.get("named_ledger_fields", []) if statistics else []
    if actual and not actual_profile_allowed(approved, requested):
        raise PermissionDenied("The requested XML publication profile was not approved.")
    profile = {"version": requested, "transport": "XML", "normalization": 1,
               "verification": "ADDITIVE_CENSUS" if routine else "INDEPENDENT_REFERENCE", "identity": "GUID"} if actual else PROFILE
    fields = {"company_guid", "profile", "epoch", "window", "components"} | ({"provider_census"} if installed else set())
    if (set(raw) != fields
            or raw["profile"] != profile["version"] or _identity(raw["company_guid"]) != str(connection.dataset_observed_guid)
            or "financial_capture" in data or data["total_ledger_count"] or data["expected_voucher_batches"]
            or data["total_voucher_count"] or not data.get("sync_id") or not data.get("sync_request_id")
            or data["source_snapshot_at"] > timezone.now()
            or (installed and timezone.now() - data["source_snapshot_at"] > MAX_EVIDENCE_AGE)):
        raise ValidationError("Invalid isolated master capture scope.")
    coverage = raw["components"]
    if not isinstance(coverage, dict) or not coverage or coverage.keys() - COMPONENTS.keys():
        raise ValidationError("Invalid master component manifest.")
    windows = {}
    for component, spec in coverage.items():
        if not isinstance(spec, dict):
            raise ValidationError("Invalid master component window.")
        strategy = spec.get("strategy")
        fingerprint_ledgers = bool(named_fields and component == "ledgers" and strategy == "FINGERPRINT")
        if strategy not in ("FULL", "NATIVE", "FINGERPRINT"):
            raise ValidationError("Unknown master synchronization strategy.")
        if actual and (strategy != "FULL" and not fingerprint_ledgers or spec.get("upper") != 0):
            raise ValidationError("The installed XML profile only accepts independently verified full extracts.")
        fields = {"strategy", "previous", "lower", "upper", "pages", "records", "digest"}
        if (routine and component == "ledgers") or (statistics and component == "ledger_groups"):
            fields.add("census_digest")
            _digest(spec.get("census_digest"))
        if statistics:
            fields.add("statistics_count")
            if _int(spec.get("statistics_count"), 500_000) != spec.get("coverage_count" if fingerprint_ledgers else "records"):
                raise ValidationError("Tally Statistics and master terminal coverage disagree.")
        if strategy == "FINGERPRINT":
            fields |= {"coverage_digest", "coverage_count"}
        if set(spec) != fields:
            raise ValidationError("Invalid master component window.")
        lower, upper = _int(spec["lower"]), _int(spec["upper"])
        pages, records = _int(spec["pages"], 1000), _int(spec["records"], 500_000)
        if lower > upper or not pages or records > pages * MAX_ROWS or strategy == "FULL" and lower != 0:
            raise ValidationError("Invalid master bounds or page counts.")
        windows[component] = {**spec, "previous": _identity(spec["previous"]) if spec["previous"] else None,
                              "digest": _digest(spec["digest"])}
        if strategy == "FINGERPRINT":
            _digest(spec["coverage_digest"])
            _int(spec["coverage_count"], 500_000)
    required = ACTUAL_COMPONENTS[requested] if actual else COMPONENTS.keys()
    complete = complete_actual_components(requested, windows.keys()) if actual else windows.keys() == required
    if routine and approved.get("profile") == ACTUAL_SETUP:
        complete = (complete or windows.keys() == (required | {"voucher_types"})
                    or windows.keys() == ACTUAL_COMPONENTS[ACTUAL_SETUP])
    selective_ledgers = bool(named_fields and windows.get("ledgers", {}).get("strategy") == "FINGERPRINT")
    if selective_ledgers and windows.keys() != ACTUAL_COMPONENTS[ACTUAL_LEDGER_ADDITIONS]:
        raise ValidationError("The verified ledger refresh requires its complete group dependency census.")
    if any(spec["strategy"] == "FULL" for spec in windows.values()) and not selective_ledgers and (
        not complete
        or any(spec["strategy"] != "FULL" for spec in windows.values())
    ):
        raise ValidationError("A full recovery must prove every component required by its profile.")
    if sum(spec["pages"] for spec in windows.values()) != data["expected_batches"]:
        raise ValidationError("Master page count differs from the run manifest.")
    if actual and (raw["epoch"] != approved["epoch"] or (not routine and windows.keys() != approved["components"].keys())
                   or any(spec["records"] != (catalog_proof or approved["components"])[key]["count"]
                          for key, spec in windows.items() if not (routine and key == "ledgers"))):
        raise ValidationError("Master capture does not match the independently approved scope and counts.")
    contract = {"window": _identity(raw["window"]), "source": {
        **profile, "company_guid": str(connection.dataset_observed_guid), "epoch": _identity(raw["epoch"]),
    }, "components": windows}
    if actual:
        contract["reference_digest"] = _hash(approved["components"])
        if catalog_proof:
            contract["provider_census"] = catalog_proof
        if selective_ledgers:
            contract["named_ledger_fields"] = named_fields
    elif (registry := getattr(settings, "TALLY_SYNTHETIC_MASTER_REFERENCE", {})):
        from .automatic_onboarding import signed_reference

        # The signed window name must be a canonical UUID, never a path supplied by the connector.
        window = guid(contract["window"])
        evidence = signed_reference(registry, f"{window}.signed", SYNTHETIC_REFERENCE) if isinstance(registry, dict) and window else None
        context = operating_context(connection.company_id)
        scope = {"brand": connection.company_id, "dataset": context.dataset_id, "connection": connection.pk,
                 "revision": context.provenance, "credential": credential_fingerprint(actor),
                 "manifest": _hash(contract)}
        census = evidence.get("census") if evidence else None
        if not evidence or evidence.get("scope") != scope or not isinstance(census, dict) or census.keys() != windows.keys():
            raise PermissionDenied("An independent master reference is required for this exact source window.")
        for proof in census.values():
            if not isinstance(proof, dict) or set(proof) != {"count", "digest"}:
                raise ValidationError("Invalid independent master census.")
            _int(proof["count"], 500_000)
            _digest(proof["digest"])
        contract.update(reference_digest=evidence["evidence_digest"], independent_census=census)
    return contract


def _scope(run, actor):
    from .operating_scope import operating_context

    connection = require_operational_connection(run.connection)
    contract = run.snapshot.reconciliation[MASTER]
    approved = require_profile(connection, actor, admission(contract))
    if approved and not actual_profile_allowed(approved, contract["source"]["version"]):
        raise PermissionDenied("The originally admitted XML publication profile changed.")
    if run.agent_id != actor.pk or run.workspace_revision != operating_context(run.company_id).provenance:
        raise PermissionDenied("Master evidence is outside the original connector scope.")


def _check_previous(run, contract, checkpoints):
    from .services import SyncConflict

    for component, spec in contract["components"].items():
        current = checkpoints.get(component)
        if spec["previous"] != (str(current.publication.sync_id) if current else None):
            raise SyncConflict("Master checkpoint changed; read the committed checkpoint again.")
        if current and run.source_snapshot_at <= current.publication.source_snapshot_at:
            raise SyncConflict("Master evidence is older than the committed observation.")
        if spec["strategy"] == "FULL":
            if current and current.source == contract["source"] and spec["upper"] < current.cursor:
                raise SyncConflict("A regressed source boundary requires verified reset evidence.")
            continue
        if (component == "ledgers" and contract.get("named_ledger_fields") and current
                and not current.recovery_reason and current.source.get("version") in PARTIAL_ACTUAL
                and all(current.source.get(key) == contract["source"].get(key)
                        for key in ("epoch", "company_guid", "normalization")) and current.cursor == spec["lower"] == 0):
            continue
        if (not current or current.recovery_reason or current.source != contract["source"]
                or current.cursor != spec["lower"]):
            raise SyncConflict("Master cursor or source epoch is incompatible; a verified full baseline is required.")


def validate_start(run, contract):
    from .financial_capture import FINANCIAL
    from .services import SyncConflict

    if TallySyncRun.objects.filter(connection_id=run.connection_id, workspace_revision=run.workspace_revision,
                                   status="RUNNING").exclude(pk=run.pk).exclude(
        snapshot__reconciliation__has_key=FINANCIAL,
    ).exclude(snapshot__reconciliation__has_key=MASTER).exists():
        raise SyncConflict("Finish the original legacy master refresh before starting a verified capture.")
    if contract["source"]["version"] in PARTIAL_ACTUAL and TallySyncRun.objects.filter(
        connection_id=run.connection_id, workspace_revision=run.workspace_revision, status="COMPLETED",
    ).exclude(snapshot__reconciliation__has_key=FINANCIAL).exclude(
        snapshot__reconciliation__master_capture__source__version__in=PARTIAL_ACTUAL,
    ).exists():
        raise SyncConflict("Partial XML publication requires a generation without a prior full import.")
    checkpoints = {row.component: row for row in _rows(run.connection_id, run.workspace_revision)
                   .select_related("publication").defer("evidence")}
    if contract["source"]["version"] == ACTUAL_CUSTOMERS and any(
        row.source.get("version") in CATALOG_PROFILES for row in checkpoints.values()
    ):
        raise SyncConflict("The admitted profile must also verify the existing stock catalog.")
    if contract["source"]["version"] == ACTUAL_CATALOG and any(
        row.source.get("version") == ACTUAL_SETUP for row in checkpoints.values()
    ):
        raise SyncConflict("The admitted profile must also verify the existing invoice setup masters.")
    _check_previous(run, contract, checkpoints)


def legacy_start(connection_id, revision):
    from .services import SyncConflict

    if TallySyncRun.objects.filter(connection_id=connection_id, workspace_revision=revision, status="RUNNING",
                                   snapshot__reconciliation__has_key=MASTER).exists():
        raise SyncConflict("A verified master capture is already staged.")
    _rows(connection_id, revision).filter(recovery_reason="").update(recovery_reason="legacy_refresh")


def validate_voucher_class_page(packet, *, allowed):
    if "voucher_classes" not in packet:
        return
    observed = packet["voucher_classes"]
    page_ids = {row["identity"] for row in packet["records"]
                if isinstance(row, dict) and isinstance(row.get("identity"), str)}
    if (not allowed or packet["component"] != "voucher_types"
            or not isinstance(observed, dict) or observed.keys() - page_ids):
        raise ValidationError("GST class observations must belong to voucher types in this invoice setup page.")
    for classes in observed.values():
        if not isinstance(classes, dict) or any(
            not isinstance(name, str) or not name or name.strip() != name or len(name) > 100 for name in classes
        ):
            raise ValidationError("Invalid observed GST class names.")
        for allocation in classes.values():
            if allocation is None:
                continue
            if (not isinstance(allocation, dict) or allocation.keys() != {"sales_ledger", "tax_ledgers"}
                    or not isinstance(allocation["tax_ledgers"], list) or not allocation["tax_ledgers"]):
                raise ValidationError("Invalid observed GST class allocations.")
            ledgers = [allocation["sales_ledger"], *allocation["tax_ledgers"]]
            if (any(not isinstance(name, str) or not name or name.strip() != name or len(name) > 255 for name in ledgers)
                    or len(set(ledgers)) != len(ledgers)):
                raise ValidationError("Invalid observed GST class ledgers.")


def voucher_class_evidence(packets):
    return {"voucher_classes": {key: value for packet in packets for key, value in packet.get("voucher_classes", {}).items()}}


def _page(run, packet):
    contract = run.snapshot.reconciliation[MASTER]
    if (not isinstance(packet, dict) or set(packet) - {"voucher_classes", "ledger_observations"} != {
        "window", "component", "page", "lower", "upper", "terminal", "records",
    } or packet["window"] != contract["window"] or not isinstance(packet["component"], str)):
        raise ValidationError("Master page does not match the frozen window.")
    component = packet["component"]
    spec = contract["components"].get(component)
    if not spec:
        raise ValidationError("Component is outside this capture.")
    page = _int(packet["page"], spec["pages"] - 1)
    if (_int(packet["lower"]) != spec["lower"] or _int(packet["upper"]) != spec["upper"]
            or packet["terminal"] is not (page == spec["pages"] - 1)):
        raise ValidationError("Master page boundaries or terminal proof differ from the manifest.")
    records = packet["records"]
    if (not isinstance(records, list) or len(records) > MAX_ROWS or (not records and not packet["terminal"])
            or len(json.dumps(packet, ensure_ascii=False).encode("utf-8")) > MAX_BYTES):
        raise ValidationError("Master page exceeds the bounded record or response contract.")
    validate_voucher_class_page(packet, allowed=contract["source"]["version"] in (ACTUAL_SETUP, ACTUAL_LEDGER_ADDITIONS))
    if "ledger_observations" in packet:
        observed = packet["ledger_observations"]
        identities = {entry.get("identity") for entry in records if isinstance(entry, dict)
                      and isinstance(entry.get("identity"), str)}
        if (component != "ledgers" or not contract.get("named_ledger_fields") or not isinstance(observed, dict)
                or len(observed) > MAX_NAMED_LEDGER_READS or observed.keys() - identities):
            raise ValidationError("Named ledger evidence must belong to this approved ledger page.")
    offset = sum(contract["components"][key]["pages"] for key in COMPONENTS
                 if key in contract["components"] and list(COMPONENTS).index(key) < list(COMPONENTS).index(component))
    return offset + page


def stage_page(run, actor, packet):
    from .services import SyncConflict

    with commercial_operation(run.company_id, lane="accounting"):
        run = TallySyncRun.objects.select_for_update().get(pk=run.pk)
        _scope(run, actor)
        index = _page(run, packet)
        digest = _hash(packet)
        receipt = run.batches.filter(batch_index=index).first()
        if receipt:
            if receipt.payload_hash != digest:
                raise SyncConflict("Conflicting master page replay.")
            return {"duplicate": True, "batch_index": index}
        if run.status != "RUNNING" or index != run.received_batches:
            raise SyncConflict("Unexpected master page; recover at the first unreceived page.")
        run.batches.create(batch_index=index, payload_hash=digest, record_count=len(packet["records"]), master_page=packet)
        run.received_batches += 1
        run.save(update_fields=["received_batches", "updated_at"])
        return {"duplicate": False, "batch_index": index}


def _record(component, entry, serializer, company_guid):
    if not isinstance(entry, dict) or set(entry) - {"identity", "marker", "operation", "data"}:
        raise ValidationError("Invalid master record evidence.")
    identity = _master_identity(entry.get("identity"), company_guid)
    marker = _int(entry.get("marker"))
    operation = entry.get("operation")
    if operation in ("DELETE", "CANCEL") and set(entry) == {"identity", "marker", "operation"}:
        return (marker, identity), operation, None, None
    if operation != "UPSERT" or set(entry) != {"identity", "marker", "operation", "data"}:
        raise ValidationError("Explicit change, retirement or unchanged proof is required.")
    raw = entry["data"]
    if not isinstance(raw, dict) or raw.keys() - serializer.fields.keys():
        raise ValidationError("Unknown material master fields.")
    if company_guid and component in {"ledgers", "stock_masters"} and raw.keys() & {
        "signed_closing_balance", "opening_balance", "closing_balance", "opening_balance_status",
        "closing_balance_status", "currency", "opening_unit", "closing_unit",
    }:
        raise ValidationError("Opening and closing observations require separate qualification.")
    data = dict(serializer.run_validation(raw))
    if _master_identity(data["external_id"], company_guid) != identity:
        raise ValidationError("Master metadata/detail identity mismatch.")
    data["external_id"] = identity
    if "guid" in serializer.fields:
        if _master_identity(data.get("guid"), company_guid) != identity:
            raise ValidationError("Master GUID differs from the record identity.")
        data["guid"] = identity
    if component == "gst_registrations" and not data.get("gstin"):
        raise ValidationError("GST registration identity lacks tax evidence.")
    if component == "ledgers" and data["bills"]:
        raise ValidationError("Bill allocation changes require a separate financial capture.")
    if component == "stock_masters" and "gst_rates" in data:
        data["gst_rates"] = sorted((dict(item) for item in data["gst_rates"]), key=_hash)
    for field in ("group_external_id", "parent_external_id"):
        if data.get(field):
            data[field] = _master_identity(data[field], company_guid)
    return (marker, identity), operation, data, _hash(raw)


def _component_result(component, spec, packets, old, company_guid, catalog_fields=None):
    staged = [entry for packet in packets for entry in packet["records"]]
    if len(packets) != spec["pages"] or _hash(packets) != spec["digest"] or len(staged) != spec["records"]:
        raise ValidationError("Missing pages or inconsistent terminal master digest/count.")
    strategy = spec["strategy"]
    records = {} if strategy == "FULL" else old.copy()
    previous = None
    seen, changed = set(), {}
    serializer = COMPONENTS[component][0]()
    if company_guid and component == "ledgers":
        serializer.fields["group_external_id"].allow_blank = True
    for raw in staged:
        position, operation, data, transport = _record(component, raw, serializer, company_guid)
        marker, identity = position
        if (identity in seen or (previous is not None and position <= previous)
                or (strategy == "NATIVE" and not spec["lower"] < marker <= spec["upper"])
                or (strategy != "NATIVE" and marker != 0)):
            raise ValidationError("Duplicate, unordered or out-of-bounds master identity.")
        previous = position
        seen.add(identity)
        if operation != "UPSERT":
            records.pop(identity, None)
        else:
            if catalog_fields and set(raw["data"]) != catalog_fields:
                raise ValidationError("Catalog evidence must contain only approved descriptive fields.")
            material = {key: value for key, value in data.items() if key not in {"alter_id", "raw_xml", "raw_json"}}
            fingerprint = _hash([PROFILE["normalization"], material])
            records[identity] = {"hash": fingerprint, "transport": transport, "name": data.get("name", ""),
                                 "parent": data.get("group_external_id") or data.get("parent_external_id") or data.get("parent_group"),
                                 "unit": data.get("unit"), "hsn": data.get("hsn"), "hsn_source": data.get("hsn_source"),
                                 "decimal_places": data.get("decimal_places", 0)}
            if catalog_fields and component == "units":
                records[identity]["formal_name"] = data["formal_name"]
            if component == "ledgers" and "bill_wise" in data:
                records[identity]["bill_wise"] = data["bill_wise"]
            if component == "ledgers" and marker:
                records[identity]["revision"] = marker
            if company_guid and component == "ledgers" and data["group_external_id"] == "":
                if data["is_customer"]:
                    raise ValidationError("An explicit root ledger cannot be classified as a party.")
                records[identity]["root"] = True
            if strategy == "FULL" or old.get(identity, {}).get("hash") != fingerprint:
                changed[identity] = data
    if strategy == "FULL" and old.keys() - seen:
        raise ValidationError("Ambiguous omission from complete master extraction; explicit retirement is required.")
    if strategy == "FINGERPRINT" and (len(records) != spec["coverage_count"] or
            _hash({identity: row["transport"] for identity, row in records.items()}) != spec["coverage_digest"]):
        raise ValidationError("Complete source fingerprints do not reconcile; omitted masters remain unclassified.")
    return records, changed


def _dependencies(records, company_guid, *, catalog=False):
    """Prove group ancestry and current unit/group references; keep broken dependants held."""
    usable = {component: set(items) for component, items in records.items()}
    for component in ("ledger_groups", "stock_groups"):
        groups = records[component]
        checked = {}
        for key in groups:
            trail, local = [], set()
            node = key
            while node and node in groups and node not in local and node not in checked:
                local.add(node)
                trail.append(node)
                node = groups[node]["parent"]
            valid = not node or checked.get(node, False)
            checked.update((identity, valid) for identity in trail)
        usable[component] = {key for key, valid in checked.items() if valid}
    usable["ledgers"] = {key for key, row in records["ledgers"].items()
                         if row.get("root") or row["parent"] in usable["ledger_groups"]}
    names = defaultdict(set)
    for component in ("stock_groups", "units"):
        for key, row in records[component].items():
            names[component, row["name"].casefold()].add(key)

    def resolve(component, value):
        if not value:
            return None
        key = master_record_id(value, company_guid)
        if key:
            return key if key in usable[component] else None
        choices = names[component, value.casefold()]
        return next(iter(choices)) if len(choices) == 1 and choices <= usable[component] else None

    usable["stock_masters"] = set()
    for key, row in records["stock_masters"].items():
        group = resolve("stock_groups", row["parent"])
        unit = resolve("units", row["unit"])
        if (row["parent"] and not group) or (row["unit"] and not unit):
            continue
        # Some Tally items have no base unit. Preserve that absence in the descriptive catalog.
        if not catalog and (not unit or records["units"][unit].get("decimal_places")):
            continue
        if row["hsn_source"] == "STOCK_GROUP" and (
            not group or not row["hsn"] or records["stock_groups"][group]["hsn"] != row["hsn"]
        ):
            continue
        usable["stock_masters"].add(key)
    return usable


def _projection_ids(run, component, identities, company_guid):
    if not identities:
        return {}
    model = COMPONENTS[component][1]
    rows = model.objects.filter(connection_id=run.connection_id, company_id=run.company_id).alias(
        identity=normalized_guid("external_id"),
    ).filter(identity__in=[key.replace("-", "") for key in identities])
    ids = {}
    for external, pk in rows.values_list("external_id", "pk"):
        key = _master_identity(external, company_guid)
        if key in ids:
            raise ValidationError("Ambiguous persisted master GUID.")
        ids[key] = (external, pk)
    return ids


def _verify_ledger_edits(run, contract, packets, previous, identities, groups, company_guid):
    allowed = set(contract.get("named_ledger_fields", ()))
    observations = {key: proof for packet in packets for key, proof in packet.get("ledger_observations", {}).items()}
    if not allowed or observations.keys() != identities:
        return None
    projection = _projection_ids(run, "ledgers", identities, company_guid)
    ledgers = TallyLedger.objects.filter(connection=run.connection, pk__in=[pk for _, pk in projection.values()]).in_bulk()
    contacts = {}
    for entry in (row for packet in packets for row in packet["records"] if row["identity"] in identities):
        identity, candidate = entry["identity"], entry["data"]
        proof = observations[identity]
        if not isinstance(proof, dict) or proof.keys() != {"master_id", "alter_id", "fields"}:
            return None
        master, marker, fields = proof["master_id"], proof["alter_id"], proof["fields"]
        if (type(master) is not int or not 0 < master <= 0xffffffff or f"{master:08x}" != identity[-8:]
                or type(marker) is not int or not previous[identity].get("named_revision", 0) < marker < 2**53
                or not isinstance(fields, dict) or not fields or fields.keys() - allowed
                or any(not isinstance(value, str) for value in fields.values()) or identity not in projection):
            return None
        ledger = ledgers.get(projection[identity][1])
        if ledger is None:
            return None
        original = candidate.copy()
        for field, value in fields.items():
            if field == "group_external_id":
                if groups.get(candidate.get(field), {}).get("name") != value:
                    return None
                original[field] = previous[identity]["parent"] or ""
                original["is_customer"] = ledger.is_customer
            else:
                if candidate.get(field) != value:
                    return None
                original[field] = getattr(ledger, field)
        if _hash(original) != previous[identity]["transport"]:
            return None
        prior = {"contact": (ledger.mobile or ledger.phone)[:20], "email": ledger.email}
        for field in ("state", "gst_registration_type"):
            if field in fields and original[field] != candidate[field]:
                prior[field] = original[field]
        contacts[identity] = (ledger.pk, prior, marker)
    return contacts if contacts.keys() == identities else None


def finalize_master(run, snapshot, actor):
    from apps.sync.events import record_change
    from .customer_workflow import publish_customers
    from .incidents import enqueue_work
    from .services import (
        SyncConflict, fail_sync, refresh_accounting_config_state, upload_ledgers, upsert_groups, upsert_gst_registrations,
        upsert_stock_groups, upsert_stock_masters, upsert_units, upsert_voucher_types,
    )

    _scope(run, actor)
    if run.status == "COMPLETED" or (run.status == "FAILED" and run.errors == [LEDGER_REFERENCE_CHANGED]):
        return run
    if run.status != "RUNNING":
        raise SyncConflict("This master run cannot publish.")
    contract = snapshot.reconciliation[MASTER]
    approved = require_actual(run.connection, actor) if admission(contract) == ADMISSION else None
    if approved and (contract["source"]["epoch"] != approved["epoch"]
                     or contract["reference_digest"] != _hash(approved["components"])
                     or (contract.get("named_ledger_fields") and contract["named_ledger_fields"] != approved.get("named_ledger_fields"))):
        raise ValidationError("The independent master reference changed after this run started.")
    checkpoints = {row.component: row for row in _rows(run.connection_id, run.workspace_revision).select_related(
        "baseline", "publication")}
    company_guid = contract["source"]["company_guid"] if approved else None
    _check_previous(run, contract, checkpoints)
    packets = defaultdict(list)
    for receipt in run.batches.all():
        if receipt.master_page is None or _hash(receipt.master_page) != receipt.payload_hash:
            raise ValidationError("Master page evidence is missing or inconsistent.")
        packets[receipt.master_page["component"]].append(receipt.master_page)
    records = {key: checkpoints[key].evidence["records"] if key in checkpoints else {} for key in COMPONENTS}
    profile = contract["source"]["version"]
    from .automatic_onboarding import INSTALLED, STATISTICS

    rich_catalog = approved and approved.get("automatic_contract") == INSTALLED
    catalog = profile in CATALOG_PROFILES
    partial = profile in PARTIAL_ACTUAL
    routine = profile == ACTUAL_LEDGER_ADDITIONS
    if routine and any(
        key not in checkpoints or checkpoints[key].recovery_reason
        or checkpoints[key].source.get("epoch") != contract["source"]["epoch"]
        or checkpoints[key].source.get("company_guid") != company_guid
        or checkpoints[key].source.get("version") not in PARTIAL_ACTUAL
        for key in contract["components"]
    ):
        raise ValidationError("Routine ledger import requires the existing verified company baseline.")
    changes = {}
    prior_fields = {}
    counts = {"records_added": 0, "records_updated": 0}
    for component, spec in contract["components"].items():
        old_records = records[component]
        if approved:
            verified = contract.get("provider_census")
            reference = (verified or approved["components"]).get(component, {})
            entries = [entry for packet in packets[component] for entry in packet["records"]]
            if any(not isinstance(entry, dict) or entry.get("operation") != "UPSERT" for entry in entries):
                raise ValidationError("Actual master publication accepts explicit upserts only.")
            if routine and spec["strategy"] == "FULL" and (component == "ledgers" or approved.get("customer_statistics") and component == "ledger_groups"):
                identities = sorted(_master_identity(entry.get("identity"), company_guid) for entry in entries)
                if _hash(identities) != spec["census_digest"]:
                    raise ValidationError("Master details do not match the separately observed identity census.")
            if (not routine or component != "ledgers") and (
                    len(entries) != reference.get("count") or _hash(entries) != reference.get("digest")):
                raise ValidationError("Master detail differs from the independently approved census.")
            if verified and component in STATISTICS and (
                    _hash([entry["identity"] for entry in entries]) != reference["census_sha256"]):
                raise ValidationError("Master identities differ from the observed provider census.")
        records[component], changes[component] = _component_result(
            component, spec, packets[component], old_records, company_guid,
            CATALOG_FIELDS.get(component) if (catalog or routine) and not rich_catalog else None)
        if contract.get("provider_census"):
            changes[component] = {key: row for key, row in changes[component].items()
                                  if old_records.get(key, {}).get("transport") != records[component][key]["transport"]}
        if (proof := contract.get("independent_census", {}).get(component)) is not None:
            fingerprints = {key: row["transport"] for key, row in records[component].items()}
            if proof != {"count": len(fingerprints), "digest": _hash(fingerprints)}:
                raise ValidationError("Published master census differs from the independent reference.")
        if routine:
            edits = {key for key, old in old_records.items() if old["transport"] != records[component].get(key, {}).get("transport")}
            if spec["strategy"] == "FINGERPRINT" and _hash(sorted(records[component])) != spec["census_digest"]:
                raise ValidationError("Master details do not match the separately observed identity census.")
            if edits:
                proofs = (_verify_ledger_edits(run, contract, packets[component], old_records, edits,
                                               records["ledger_groups"], company_guid) if component == "ledgers" else None)
                if proofs is None:
                    return fail_sync(run, [LEDGER_REFERENCE_CHANGED], actor=actor, mark_connection_failed=False)
                for key, (pk, original, marker) in proofs.items():
                    records[component][key]["named_revision"] = marker
                    prior_fields[pk] = original
            for key in (old_records.keys() & records[component].keys()) - edits:
                if "named_revision" in old_records[key]:
                    records[component][key]["named_revision"] = old_records[key]["named_revision"]
            changes[component] = {key: row for key, row in changes[component].items() if key not in old_records or key in edits}
        for identity in changes[component]:
            before = old_records.get(identity)
            if before is None:
                counts["records_added"] += 1
            elif before["hash"] != records[component][identity]["hash"]:
                counts["records_updated"] += 1
    usable = _dependencies(records, company_guid, catalog=catalog or routine)
    if approved and any(usable[key] != records[key].keys() for key in contract["components"]):
        raise ValidationError("The approved master detail contains an unresolved dependency.")
    full = all(spec["strategy"] == "FULL" for spec in contract["components"].values())
    publishers = {"units": upsert_units, "voucher_types": upsert_voucher_types,
                  "gst_registrations": upsert_gst_registrations}
    prior = {key: {value for value in row.evidence["records"] if value.replace("-", "") in row.evidence["usable"]}
             for key, row in checkpoints.items()}
    affected_ledgers = {}
    changed_groups = set(changes.get("ledger_groups", {})) | (prior.get("ledger_groups", set()) ^ usable["ledger_groups"])
    supplier_candidates = TallyLedger.objects.filter(
        company_id=run.company_id, connection_id=run.connection_id, party_type="SUPPLIER",
    )
    previous_suppliers = set(supplier_candidates.values_list("pk", flat=True)) if "ledgers" in contract["components"] or changed_groups else set()
    for component in COMPONENTS:
        if ((catalog or routine) and not rich_catalog
                and component in CATALOG_FIELDS and not (profile == ACTUAL_SETUP and component == "units")):
            continue  # Descriptive evidence stays outside the accounting and inventory master tables.
        changed = changes.get(component, {})
        if component == "ledgers":
            if changed.keys() - usable[component]:
                raise ValidationError("Changed ledger depends on an unverified group.")
            if changed:
                affected_ledgers.update(upload_ledgers(run, 0, changed.values(), staged_master=True))
        elif changed:
            resolved = _projection_ids(run, component, changed, company_guid)
            values = [dict(row, external_id=resolved.get(key, (key,))[0]) for key, row in changed.items()]
            if values:
                if component == "stock_masters":
                    upsert_stock_masters(run, values, staged_master=True)
                elif component == "ledger_groups":
                    upsert_groups(run, values, native_company=company_guid)
                elif component == "stock_groups":
                    upsert_stock_groups(run, values, staged_master=True)
                else:
                    publishers[component](run, values)
    if changed_groups:
        groups = records["ledger_groups"]
        children = defaultdict(list)
        for key, row in groups.items():
            children[row["parent"]].append(key)
        pending = list(changed_groups)
        while pending:
            for child in children[pending.pop()]:
                if child not in changed_groups:
                    changed_groups.add(child)
                    pending.append(child)
        dependent = {key for key in usable["ledgers"] if records["ledgers"][key]["parent"] in changed_groups}
        affected_ledgers.update({key: pk for key, (_, pk) in _projection_ids(run, "ledgers", dependent, company_guid).items()})
    missing = (prior.get("ledgers", set()) | set(records["ledgers"])) - usable["ledgers"]
    # Include pre-existing legacy associations at a full baseline, retaining every protected row.
    if full and not approved:
        eligible = list(_projection_ids(run, "ledgers", usable["ledgers"], company_guid).values())
        missing_qs = Customer.objects.filter(tally_ledger__connection=run.connection).exclude(
            tally_ledger_id__in=[pk for _, pk in eligible])
    else:
        missing_qs = Customer.objects.filter(tally_ledger_id__in=[
            pk for _, pk in _projection_ids(run, "ledgers", missing, company_guid).values()])
    missing_qs.filter(company_id=run.company_id, dataset_id=run.connection.dataset_id).exclude(
        import_status="MISSING").update(import_status="MISSING")

    run.status = "COMPLETED"
    run.completed_at = timezone.now()
    run.save(update_fields=["status", "completed_at", "updated_at"])
    # This is master evidence, never an independently verified balance snapshot.
    snapshot.status = "SUPERSEDED"
    snapshot.completed_at = run.completed_at
    snapshot.reconciliation = {**snapshot.reconciliation, "master_baseline": full and not partial,
                               "master_change_counts": counts}
    snapshot.save(update_fields=["status", "completed_at", "reconciliation"])
    for component, items in records.items():
        spec = contract["components"].get(component)
        if routine and not spec:
            continue
        old = checkpoints.get(component)
        if not spec and (not old or prior[component] == usable[component]):
            continue
        evidence = {"records": items, "usable": dict.fromkeys((key.replace("-", "") for key in usable[component]), True)}
        if component == "voucher_types":
            if any("voucher_classes" in packet for packet in packets[component]):
                evidence.update(voucher_class_evidence(packets[component]))
            elif old and "voucher_classes" in old.evidence:
                evidence["voucher_classes"] = {
                    identity: classes for identity, classes in old.evidence["voucher_classes"].items()
                    if identity in items and items[identity] == old.evidence["records"].get(identity)
                }
        if not spec:
            old.evidence = evidence
            old.digest = _hash(evidence)
            old.save(update_fields=["evidence", "digest"])
            continue
        # Routine catalog refresh re-observes the same independently verified records.
        source = old.source if routine and component in CATALOG_FIELDS else contract["source"]
        TallyMasterCheckpoint.objects.update_or_create(
            connection=run.connection, workspace_revision=run.workspace_revision, component=component,
            defaults={"baseline": run if full and not routine else old.baseline, "publication": run, "source": source,
                      "cursor": spec["upper"], "evidence": evidence, "digest": _hash(evidence), "recovery_reason": ""},
        )
    if affected_ledgers:
        publish_customers(run, ledger_ids=affected_ledgers.values(), prior_fields=prior_fields)
    changed_ledger_keys = set(changes.get("ledgers", {})) | missing
    previous_ledgers = checkpoints["ledgers"].evidence.get("records", {}) if "ledgers" in checkpoints else {}
    related_groups = {entry.get(key, {}).get("parent") for key in changed_ledger_keys
                      for entry in (previous_ledgers, records["ledgers"])}
    for component, topic, identities in (
        ("ledger_groups", "ledger_group", changed_groups | (related_groups - {None, ""})),
        ("ledgers", "ledger_master", changed_ledger_keys),
    ):
        ids = {pk for _, pk in _projection_ids(run, component, identities, company_guid).values()}
        if component == "ledgers":
            ids.update(affected_ledgers.values())
        if ids:
            # Large committed publications already require a fresh client snapshot.
            for pk in sorted(ids) if len(ids) <= 200 else (0,):
                record_change(run.company_id, topic, pk, "invalidated", "administrators", dataset_id=run.connection.dataset_id)
            record_change(run.company_id, topic, 0, "invalidated", dataset_id=run.connection.dataset_id)
    if "ledgers" in contract["components"] or changed_groups:
        changed_ids = set(affected_ledgers.values())
        if missing and previous_suppliers:
            changed_ids.update(pk for _, pk in _projection_ids(run, "ledgers", missing, company_guid).values())
        changed_suppliers = previous_suppliers & changed_ids
        changed_suppliers.update(supplier_candidates.filter(pk__in=changed_ids).values_list("pk", flat=True))
        for supplier_id in sorted(changed_suppliers):
            record_change(run.company_id, "supplier", supplier_id, "updated", "administrators",
                          dataset_id=run.connection.dataset_id)
    run.connection.status = "CONNECTED"
    if partial:
        run.connection.save(update_fields=["status", "updated_at"])
    else:
        run.connection.last_successful_sync_at = run.completed_at
        run.connection.last_error = ""
        run.connection.save(update_fields=["status", "last_successful_sync_at", "last_error", "updated_at"])
        refresh_accounting_config_state(run.connection)
    enqueue_work(run.company_id, "sweep")
    return run


def master_checkpoint(run, component):
    if not hasattr(run, "_master_checkpoints"):
        run._master_checkpoints = {row.component: row for row in _rows(run.connection_id, run.workspace_revision)
                                   .filter(baseline=run, recovery_reason="").select_related("publication")}
    return run._master_checkpoints.get(component)
