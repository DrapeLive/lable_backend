"""Read-only accounting check for a caller-authorized commercial order."""

from copy import deepcopy
from datetime import date, timedelta
from decimal import Decimal
from re import fullmatch

from django.conf import settings
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import ValidationError

from apps.business.datasets import operating_context
from apps.customers.models import Customer
from apps.orders.models import DispatchInvoice, Order
from apps.orders.utils import line_piece_count

from .company_observations import credential_fingerprint
from .connection_lifecycle import guid, master_record_id, normalized_guid
from .customer_workflow import company_customers, has_verified_ledger_association, ledger_accounting_conflicts
from .diagnostics import diagnostic
from .gst import SUPPLY_DOMESTIC, TREATMENT_EXEMPT, TREATMENT_NIL, tally_gst_registration_type, validate_customer_gst
from .invoicing import applicable_tax_ledgers
from .master_sync import ADMISSION, PARTIAL_ACTUAL, _rows
from .models import (
    CompanyIdentityEvidence, TallyAgent, TallyCustomerSalesLedger, TallyLedger, TallyLedgerSyncJob, TallyManagementAudit,
    TallySyncRequest,
    TallyStockDeductionAuthorization, TallyStockMaster, TallyStockMasterConfiguration, TallySyncRun, TallyVoucherType,
)
from .operating_scope import operational_connections
from .scheduling import credential_scope
from .services import (
    customer_ledger_classification, dispatch_invoice_items, dispatch_voucher_config, installed_gst_item_pilot,
    installed_no_gst_accounting_evidence, installed_optional_profile, installed_optional_runtime,
    invoice_readiness, no_gst_invoice_test_allowed, resolve_invoice_stock_mappings, resolve_supplier_registration, sales_ledger_classification,
    tax_ledger_classification, verified_company_guid,
)
from .stock_mapping import (
    current_master_run, exclude_financial_captures, invoice_setup_stock_master, master_observed_at, master_sync_observed_at,
    piece_unit, seen_in_master_run, valid_hsn, verified_master_baseline,
)


_DISPATCH_EVIDENCE = {"company_identity", "master_sync", "customer_ledger", "stock_master", "accounting_config"}


def _qualification_dispatch_scope(context):
    from .master_sync import active_actual_baseline

    approved = active_actual_baseline()
    if (context is not None and context.mode == "TALLY" and context.available
            and getattr(settings, "TALLY_ACTUAL_DOCKER_QUALIFICATION", False)
            and (approved.get("commercial_testing_brand"), approved.get("dataset"), approved.get("workspace_revision"))
            == (context.brand_id, context.dataset_id, context.provenance)):
        return approved
    return {}


def dispatch_freshness_policy(context=None):
    policy = getattr(settings, "TALLY_DISPATCH_FRESHNESS_POLICY", None)
    if isinstance(policy, dict):
        return policy
    seconds = _qualification_dispatch_scope(context).get("dispatch_freshness_seconds")
    if (isinstance(seconds, dict) and seconds.keys() == _DISPATCH_EVIDENCE
            and all(type(value) is int and 0 < value <= 24 * 60 * 60 for value in seconds.values())):
        return {key: timedelta(seconds=value) for key, value in seconds.items()}
    return None


def master_publication_id(context):
    runs = TallySyncRun.objects.filter(
        company_id=context.brand_id, workspace_revision=context.provenance, status="COMPLETED",
        connection__in=operational_connections(context.brand_id, context=context),
    )
    return exclude_financial_captures(runs).order_by("-completed_at", "-pk").values_list("pk", flat=True).first()


def dispatch_evidence_status(observed_at, limit, now):
    if not observed_at or timezone.is_naive(observed_at):
        return "missing"
    if observed_at > now:
        return "contradictory"
    if not isinstance(limit, timedelta) or limit <= timedelta(0):
        return "policy_unavailable"
    return "stale" if now - observed_at > limit else "fresh"


CONNECTOR_EVIDENCE_MESSAGES = {
    "connector_authorization_revoked": "The operational connector credential was revoked or disabled.",
    "connector_enrollment_missing": "The operational connector has no current enrolled credential.",
    "company_identity_mismatch": "Current company identity evidence contradicts the operational enrollment.",
}


def dispatch_connector_evidence(context, connection):
    enrolled = TallyAgent.objects.filter(connection=connection).first()
    if enrolled and (enrolled.revoked_at or not enrolled.is_active):
        return "connector_authorization_revoked", enrolled, None
    if not enrolled or not enrolled.registered_at or not enrolled.token_hash:
        return "connector_enrollment_missing", enrolled, None
    if (verified_company_guid(connection) != str(connection.dataset.verified_tally_company_guid)
            or connection.dataset_verification_connector != enrolled.identifier):
        return "company_identity_mismatch", enrolled, None
    observation = CompanyIdentityEvidence.objects.filter(
        challenge__brand_id=context.brand_id, challenge__connection=connection,
        challenge__connector=enrolled, challenge__connector_identifier=enrolled.identifier,
        challenge__credential_fingerprint=credential_fingerprint(enrolled),
        challenge__workspace_revision=context.provenance, challenge__consumed_at__isnull=False,
        challenge__company_selector=connection.name.strip(), source="COMPANY_XML_EXPORT",
    ).order_by("-observed_at", "-pk").first()
    if observation and (observation.decision != CompanyIdentityEvidence.Decision.VERIFIED
                        or observation.observed_guid != connection.dataset.verified_tally_company_guid):
        return "company_identity_mismatch", enrolled, observation
    return None, enrolled, observation


def dispatch_company_observed_at(context, connection, enrolled, observation):
    observed = observation.observed_at if observation else connection.dataset_verified_at
    approved = _qualification_dispatch_scope(context)
    installation = (approved.get("manual_customer_refresh") or {}).get("installation")
    if (not enrolled or not installation or not approved.get("epoch") or approved.get("connection") != connection.pk
            or approved.get("agent") != enrolled.pk or enrolled.is_preparation_only
            or guid(connection.external_id) != connection.dataset_observed_guid
            or approved.get("company_guid") != str(connection.dataset_observed_guid)):
        return observed
    # These read-only XML runs check the exact company before and after extraction.
    # Reuse only a completed run from the current enrolled installation and credential.
    refreshed = TallySyncRequest.objects.filter(
        company_id=context.brand_id, connection=connection, workspace_revision=context.provenance, status="COMPLETED",
        scheduling__scope=credential_scope(connection, enrolled), scheduling__fleet_owner=installation,
        scheduling__origin="manual", scheduling__has_key="provider_started", **{f"scheduling__{ADMISSION}": True},
        sync_run__status="COMPLETED", sync_run__agent=enrolled, sync_run__connection=connection,
        sync_run__workspace_revision=context.provenance,
        sync_run__snapshot__reconciliation__master_capture__source__epoch=approved["epoch"],
        sync_run__snapshot__reconciliation__master_capture__source__company_guid=approved["company_guid"],
        sync_run__snapshot__reconciliation__master_capture__source__version__in=PARTIAL_ACTUAL,
    ).order_by("-sync_run__source_snapshot_at").values_list("sync_run__source_snapshot_at", flat=True).first()
    return max(observed, refreshed) if observed and refreshed else observed or refreshed


def dispatch_config_valid(config):
    return (
        isinstance(config, dict)
        and all(config.get(field) is None or type(config[field]) is int for field in (
            "sales_ledger_id", "voucher_type_id", "invoice_stock_master_id", "optional_voucher_type_id",
        ))
        and isinstance(config.get("tax_ledgers", []), list)
        and all(isinstance(tax, dict) and type(tax.get("ledger_id")) is int
                and isinstance(tax.get("rate"), (int, float, str)) for tax in config.get("tax_ledgers", []))
    )


def customer_association_ready(customer, connection):
    ledger = customer.tally_ledger
    return bool(customer.is_active and ledger and ledger.company_id == connection.company_id
                and ledger.connection_id == connection.pk and has_verified_ledger_association(customer, ledger, connection)
                and customer_ledger_classification(ledger) == "eligible")


def remembered_dispatch_masters(customer_id):
    return TallyCustomerSalesLedger.objects.filter(customer_id=customer_id).values_list("ledger_id", "voucher_type_id").first() or (None, None)


def _dispatch_sales_ledgers(connection):
    return TallyLedger.objects.filter(company_id=connection.company_id, connection=connection,
                                      is_customer=False, customer_id__isnull=True).select_related("parent_group")


def _catalog_invoice_hold(connection, run, stock_proof=None):
    config = connection.accounting_config or {}
    if not run and config.get("invoice_stock_catalog_id"):
        if stock_proof:
            if installed_gst_item_pilot(connection, config):
                return None
            if not config.get("accounting_voucher_verified") and not installed_no_gst_accounting_evidence(connection, config):
                return "The saved stock item is verified for no-GST testing. The Accounting Invoice format still needs verification."
            return None
        if config.get("invoice_tax_mode") == "NO_GST_TEST" and no_gst_invoice_test_allowed(connection):
            return "No-GST testing is enabled. The saved stock item and Sales voucher setup still need invoice verification."
        return "Tally invoice preparation is on hold until the saved catalog item's accounting details and GST are verified."
    return None


def _catalog_no_gst_stock_proof(context, connection, checkpoints):
    config = connection.accounting_config or {}
    if (config.get("invoice_tax_mode") != "NO_GST_TEST" or config.get("invoice_representation") != "ACCOUNTING"
            or config.get("sync_intent") != "OPTIONAL" or config.get("optional_voucher_enabled") is not True
            or connection.auto_invoice_sync_enabled or config.get("invoice_stock_master_id")
            or not no_gst_invoice_test_allowed(connection)):
        return None
    return _catalog_stock_proof(context, connection, checkpoints)


def _catalog_stock_proof(context, connection, checkpoints, *, config=None):
    if config is None:
        config = connection.accounting_config or {}
    scope = _qualification_dispatch_scope(context)
    proof = (scope.get("optional_sales") or {}).get("no_gst_stock_item")
    checkpoint = checkpoints.get("stock_masters")
    if not isinstance(proof, dict) or not checkpoint or proof.get("catalog_digest") != checkpoint.digest:
        return None
    identity = config.get("invoice_stock_catalog_id")
    if (not identity or proof.get("identity") != identity or not master_record_id(identity, connection.dataset_observed_guid)
            or identity.replace("-", "") not in checkpoint.evidence["usable"]):
        return None
    record = checkpoint.evidence["records"][identity]
    if (record.get("name") != proof.get("name") or record.get("unit") != proof.get("unit")
            or not piece_unit(proof.get("unit") or "") or not valid_hsn(proof.get("hsn") or "")
            or not all(fullmatch(r"[a-f0-9]{64}", str(proof.get(key, ""))) for key in ("provider_sha256", "reference_sha256"))):
        return None
    try:
        observed_at = parse_datetime(str(proof.get("observed_at") or ""))
    except ValueError:
        return None
    if not observed_at or timezone.is_naive(observed_at) or observed_at > timezone.now():
        return None
    if installed_gst_item_pilot(connection, config):
        # The current identical catalog provides a fresh observation of this item's identity and unit.
        observed_at = max(observed_at, checkpoint.publication.source_snapshot_at)
    return {**proof, "observed_at": observed_at}


def dispatch_sales_ledger_options(context, customer_id):
    from .invoice_class_qualification import dispatch_choices
    from .sales_rules import resolve as resolve_sales_rule, scoped_config

    required = context.mode == "TALLY" and not context.legacy
    result = {"required": required, "saved_ledger": None, "default_ledger_id": None, "ledgers": [],
              "saved_voucher_type": None, "default_voucher_type_id": None, "voucher_types": [],
              "stock_item": None, "party_ledger": None}
    if not required or not context.available or context.paused:
        return result
    connection = operational_connections(context.brand_id, context=context).first()
    if connection is None:
        return result
    run = current_master_run(connection, context)
    checkpoints = _partial_dispatch_checkpoints(connection, context) if run is None else {}
    config = connection.accounting_config or {}
    stock_proof = (_catalog_stock_proof(context, connection, checkpoints)
                   if installed_gst_item_pilot(connection, config) else
                   _catalog_no_gst_stock_proof(context, connection, checkpoints))
    if hold := _catalog_invoice_hold(connection, run, stock_proof):
        result["invoice_hold_reason"] = hold
    party = context.scope(Customer.objects.filter(pk=customer_id)).select_related("tally_ledger__parent_group").first()
    if party and customer_association_ready(party, connection):
        result["party_ledger"] = party.tally_ledger.name
    result["voucher_classes_ready"] = (config.get("invoice_representation"), config.get("invoice_tax_mode")) == (
        "INVENTORY", "NORMAL_GST",
    )
    saved_ledger_id, saved_voucher_id = remembered_dispatch_masters(customer_id)
    ledgers = _dispatch_sales_ledgers(connection)
    candidates = ledgers.filter(Q(group_path__icontains="sales") | Q(group_path__icontains="income")
        | Q(parent_group__name__icontains="sales") | Q(parent_group__name__icontains="income")).order_by("name", "pk")
    result["ledgers"] = [{"id": row.pk, "name": row.name} for row in candidates
                         if _eligible_dispatch_sales_ledger(row, run, connection, checkpoints)]
    result["saved_ledger"] = next((row for row in result["ledgers"] if row["id"] == saved_ledger_id), None)
    if any(row["id"] == config.get("sales_ledger_id") for row in result["ledgers"]):
        result["default_ledger_id"] = config["sales_ledger_id"]
    catalog = _observed_dispatch_vouchers(connection, context, checkpoints=checkpoints)
    eligible = set(_dispatch_voucher_types(connection, context, catalog=catalog).values_list("pk", flat=True))
    candidates = _dispatch_voucher_rows(connection).filter(Q(pk__in=eligible) | _catalog_voucher_filter(catalog))
    for voucher in candidates:
        if not _voucher_observed_at(voucher, connection, run, checkpoints):
            continue
        choice = {"id": voucher.pk, "name": voucher.name}
        if voucher.pk not in eligible:
            choice["selectable"] = False
        approved_classes = {entry["name"]: entry
                            for entry in _approved_voucher_classes(context, voucher, catalog=catalog)}
        approved_classes.update(dispatch_choices(connection, context, voucher))
        observed = catalog.get(voucher.external_id, {})
        observed_classes = observed["classes"] if observed.get("name") == voucher.name else []
        if class_names := dict.fromkeys([*observed_classes, *approved_classes]):
            choice["classes"] = [
                {key: approved_classes[name][key] for key in ("name", "sales_ledger", "tax_ledgers")}
                if name in approved_classes else {
                    "name": name, "selectable": False, **((observed or {}).get("allocations", {}).get(name) or {}),
                }
                for name in class_names
            ]
        result["voucher_types"].append(choice)
    result["saved_voucher_type"] = next((row for row in result["voucher_types"]
                                        if row["id"] == saved_voucher_id and row.get("selectable", True)), None)
    if any(row["id"] == config.get("voucher_type_id") and row.get("selectable", True) for row in result["voucher_types"]):
        result["default_voucher_type_id"] = config["voucher_type_id"]
    if party and result["party_ledger"] and result["voucher_classes_ready"]:
        ledger_ids = {row["id"] for row in result["ledgers"]}
        voucher_classes = {(row["id"], entry["name"]) for row in result["voucher_types"] if row.get("selectable", True)
                           for entry in row.get("classes", []) if entry.get("selectable", True)}
        presets = [row for row in verified_item_invoice_setups(context, connection)
                   if row["invoice_stock_catalog_id"] == config.get("invoice_stock_catalog_id")
                   and row["sales_ledger_id"] in ledger_ids and (row["voucher_type_id"], row["voucher_class"]) in voucher_classes]
        if presets:
            _, place_code, supply, treatment, errors = validate_customer_gst(party)
            if errors or not party.gst or supply != SUPPLY_DOMESTIC or treatment != "TAXABLE":
                result["invoice_hold_reason"] = _gst_customer_hold(party, errors)
            else:
                supplier_code = resolve_supplier_registration(connection, config)["state_code"]
                matches = [row for row in presets if place_code and supplier_code
                           and row["intra_state"] == (place_code == supplier_code)]
                saved = [row for row in matches if (row["sales_ledger_id"], row["voucher_type_id"])
                         == (saved_ledger_id, saved_voucher_id)]
                selection = saved[0] if len(saved) == 1 else (matches[0] if len(matches) == 1 else None)
                if selection:
                    result.update(default_ledger_id=selection["sales_ledger_id"],
                                  default_voucher_type_id=selection["voucher_type_id"],
                                  default_voucher_class=selection["voucher_class"])
    if master := invoice_setup_stock_master(connection):
        result["stock_item"] = {"name": master.name, "catalog_draft": False}
    elif stock_proof:
        result["stock_item"] = {"name": stock_proof["name"], "catalog_draft": False}
    elif (catalog_id := config.get("invoice_stock_catalog_id")) and (checkpoint := checkpoints.get("stock_masters")):
        record = checkpoint.evidence["records"].get(catalog_id)
        if record and catalog_id.replace("-", "") in checkpoint.evidence["usable"]:
            result["stock_item"] = {"name": record["name"], "catalog_draft": True}
    if party and connection.sales_rules is not None:
        result["company_sales_rules"] = True
        try:
            rule = resolve_sales_rule(connection, party, timezone.localdate(), context=context)
            selected = scoped_config(connection, rule)
        except ValidationError as error:
            result.update(invoice_hold_reason=str(error.detail[0]), saved_ledger=None, saved_voucher_type=None,
                          default_ledger_id=None, default_voucher_type_id=None, default_voucher_class=None,
                          ledgers=[], voucher_types=[])
        else:
            result.update(sales_rule={"id": rule["id"], "name": rule["name"], "supply": rule["supply"], "rate": rule["rate"]},
                          saved_ledger=None, saved_voucher_type=None, default_ledger_id=rule["sales_ledger_id"],
                          default_voucher_type_id=rule["voucher_type_id"], default_voucher_class=rule["voucher_class"] or None)
            result["ledgers"] = [{"id": rule["sales_ledger_id"], "name": selected["sales_ledger"]}]
            cls = [{"name": rule["voucher_class"], "sales_ledger": selected["sales_ledger"],
                    "tax_ledgers": [row["ledger"] for row in selected["tax_ledgers"]]}] if rule["voucher_class"] else []
            result["voucher_types"] = [{"id": rule["voucher_type_id"], "name": selected["voucher_type"], "classes": cls}]
    return result


def stockflow_only_dispatch_available(context):
    from .company_onboarding import active_scope, enabled
    from .prepared_sync import active_test_scope
    from .operating_scope import operational_connections

    from apps.business.subscriptions import feature_enabled

    if context.paused:
        return False
    if context.mode == "TALLY" and not feature_enabled(context.brand_id, "tally"):
        return True
    if context.legacy:
        return False
    if _qualification_dispatch_scope(context) or active_test_scope(context):
        return True
    if enabled() and context.mode == "TALLY":
        technical = operational_connections(context.brand_id, context=context).first()
        return bool(technical and active_scope(technical))
    return False


def _observed_dispatch_vouchers(connection, context, *, checkpoints=None):
    from . import company_onboarding
    from .prepared_sync import active_test_scope

    scope = _qualification_dispatch_scope(context)
    if not scope and company_onboarding.enabled():
        scope = company_onboarding.active_scope(connection) or {}
    prepared = active_test_scope(context) if not scope else None
    if prepared:
        scope = {**prepared, "workspace_revision": context.provenance}
    catalog = scope.get("dispatch_sales_voucher_catalog") or {}
    if (scope.get("connection") != connection.pk or scope.get("company_guid") != str(connection.dataset_observed_guid)):
        return {}
    previous = {}
    if (catalog.get("epoch") == scope.get("epoch")
            and all(fullmatch(r"[a-f0-9]{64}", str(catalog.get(key, ""))) for key in ("provider_sha256", "reference_sha256"))):
        previous = catalog.get("types") or {}
    if not checkpoints or "voucher_types" not in checkpoints:
        checkpoints = _partial_dispatch_checkpoints(connection, context, components=("voucher_types",), scope=scope)
    checkpoint = checkpoints.get("voucher_types")
    if not checkpoint:
        return previous
    evidence = checkpoint.evidence
    current = {
        identity: {"name": evidence["records"][identity]["name"], "classes": sorted(classes), "allocations": classes}
        for identity, classes in evidence.get("voucher_classes", {}).items()
        if identity in evidence["records"] and identity.replace("-", "") in evidence["usable"]
    }
    return {**previous, **current}


def _dispatch_voucher_rows(connection):
    return TallyVoucherType.objects.filter(company_id=connection.company_id, connection=connection).order_by("name", "pk")


def _catalog_voucher_filter(catalog):
    observed = Q(pk__in=[])
    for identity, row in catalog.items():
        observed |= Q(external_id=identity, name=row["name"])
    return observed


def _dispatch_voucher_types(connection, context, *, catalog=None):
    config = connection.accounting_config or {}
    vouchers = _dispatch_voucher_rows(connection)
    if installed_no_gst_accounting_evidence(connection, config):
        return vouchers.filter(pk=config["voucher_type_id"])
    if catalog is None:
        catalog = _observed_dispatch_vouchers(connection, context)
    approved_types = _qualification_dispatch_scope(context).get("dispatch_sales_voucher_types") or []
    return vouchers.filter(Q(pk=config.get("voucher_type_id")) | Q(name__iexact="Sales")
                           | Q(external_id__in=approved_types) | _catalog_voucher_filter(catalog))


def _approved_voucher_classes(context, voucher, *, catalog=None):
    scope = _qualification_dispatch_scope(context)
    if scope.get("connection") != voucher.connection_id:
        return []
    proof = (scope.get("dispatch_sales_voucher_classes") or {}).get(voucher.external_id)
    if (not isinstance(proof, dict) or proof.get("epoch") != scope.get("epoch")
            or proof.get("voucher_type") != voucher.name or voucher.numbering_method.casefold() != "automatic"
            or not all(fullmatch(r"[a-f0-9]{64}", str(proof.get(key, ""))) for key in ("provider_sha256", "reference_sha256"))):
        return []
    if catalog is None:
        catalog = _observed_dispatch_vouchers(voucher.connection, context)
    observed = catalog.get(voucher.external_id, {}).get("allocations")
    classes = []
    for entry in proof.get("classes", []):
        allocation = {"sales_ledger": entry["sales_ledger"], "tax_ledgers": sorted(entry["tax_ledgers"])}
        if observed is not None and observed.get(entry["name"]) != allocation:
            continue
        classes.append({"name": entry["name"], **allocation, "provider_sha256": proof["provider_sha256"],
                        "reference_sha256": proof["reference_sha256"]})
    return classes


def _gst_customer_hold(customer, errors):
    if "regular_customer_requires_gstin" in errors:
        place = customer.place_of_supply or customer.state
        detail = f" The recorded place of supply is {place}." if place else ""
        return ("This customer is marked Regular in Tally and has no GSTIN."
                f"{detail} Verify the customer’s GST details in Tally before preparing the invoice.")
    return "Verify this customer’s GST registration and place of supply in Tally before preparing the invoice."


def _verified_class_tax_ledgers(ledgers, pilot, names):
    if type(pilot.get("intra_state")) is not bool:
        return []
    kinds = {"CGST", "SGST"} if pilot["intra_state"] else {"IGST"}
    rows = []
    for name in names:
        match = fullmatch(r"(CGST|SGST|IGST) (\d+(?:\.\d+)?)%", name)
        matches = list(ledgers.filter(name=name)[:2])
        if not match or match[1] not in kinds or len(matches) != 1 or not tax_ledger_classification(matches[0]):
            return []
        rate = str((pilot.get("rates") or {}).get(f"{match[1].lower()}_rate", ""))
        if not fullmatch(r"\d+(?:\.\d+)?", rate) or not 0 < Decimal(rate) <= 100 or Decimal(rate) != Decimal(match[2]):
            return []
        rows.append({"ledger": name, "ledger_id": matches[0].pk, "kind": match[1], "rate": rate})
    return rows if len(rows) == len(kinds) and {row["kind"] for row in rows} == kinds else []


def verified_gst_class_tax_ledgers(connection, config, pilot):
    """Resolve the selected installed voucher class's exact GST ledgers."""
    voucher = TallyVoucherType.objects.filter(
        pk=config.get("voucher_type_id"), company_id=connection.company_id, connection=connection,
    ).first()
    if not voucher:
        return []
    classes = [row for row in _approved_voucher_classes(operating_context(connection.company_id), voucher)
               if (row["name"], row["sales_ledger"]) == (config.get("voucher_class"), config.get("sales_ledger"))]
    if len(classes) != 1:
        return []
    ledgers = TallyLedger.objects.filter(connection=connection, company_id=connection.company_id).select_related("parent_group")
    rows = _verified_class_tax_ledgers(ledgers, pilot, classes[0]["tax_ledgers"])
    if not rows:
        return []
    identities = {(row["ledger_id"], row["ledger"], row["kind"], Decimal(row["rate"])) for row in rows}
    matching = [row for row in (config.get("tax_ledgers") or []) if fullmatch(r"\d+(?:\.\d+)?", str(row.get("rate")))
                and (row.get("ledger_id"), row.get("ledger"), row.get("kind"), Decimal(str(row["rate"]))) in identities]
    return matching if len(matching) == len(rows) and len({row["kind"] for row in matching}) == len(rows) else rows


def verified_item_invoice_setups(context, connection):
    profile = installed_optional_profile(connection)
    if not profile or not installed_optional_runtime(connection):
        return []
    checkpoints = _partial_dispatch_checkpoints(connection, context, components=("stock_masters",))
    freshness = (dispatch_freshness_policy(context) or {}).get("stock_master")
    ledgers = TallyLedger.objects.filter(connection=connection, company_id=context.brand_id).select_related("parent_group")
    setups = []
    for proof in profile.get("verified_gst_item_profiles", []):
        if not isinstance(proof, dict):
            continue
        candidate = {
            "invoice_representation": "INVENTORY", "invoice_tax_mode": "NORMAL_GST", "sync_intent": "OPTIONAL",
            "optional_voucher_enabled": True, "voucher_type_id": proof.get("voucher_type_id"),
            "sales_ledger_id": proof.get("sales_ledger_id"), "invoice_stock_catalog_id": proof.get("stock_identity"),
            "voucher_class": proof.get("voucher_class"),
        }
        pilot = installed_gst_item_pilot(connection, candidate)
        if not pilot or not pilot.get("recurring_opt_in"):
            continue
        item = _catalog_stock_proof(context, connection, checkpoints, config=candidate)
        if not item or dispatch_evidence_status(item["observed_at"], freshness, timezone.now()) != "fresh":
            continue
        voucher = TallyVoucherType.objects.filter(connection=connection, company_id=context.brand_id,
                                                  pk=candidate["voucher_type_id"]).first()
        sales = ledgers.filter(pk=candidate["sales_ledger_id"]).first()
        if not voucher or not sales or sales_ledger_classification(sales) != "eligible":
            continue
        classes = [row for row in _approved_voucher_classes(context, voucher)
                   if row["name"] == candidate["voucher_class"] and row["sales_ledger"] == sales.name]
        if len(classes) != 1 or type(pilot.get("intra_state")) is not bool:
            continue
        tax_ledgers = _verified_class_tax_ledgers(ledgers, pilot, classes[0]["tax_ledgers"])
        if not tax_ledgers:
            continue
        setups.append({**candidate, "voucher_type": voucher.name, "sales_ledger": sales.name, "stock_item": item["name"],
                       "unit": item["unit"], "intra_state": pilot["intra_state"], "tax_ledgers": tax_ledgers})
    return sorted(setups, key=lambda row: (not row["intra_state"], row["voucher_type"], row["voucher_class"]))


def _pilot_observed_at(pilot, identity, previous):
    if not pilot or not previous or identity not in pilot.get("fresh_master_identities", []):
        return previous
    if not fullmatch(r"[a-f0-9]{64}", str(pilot.get("fresh_ledgers_sha256", ""))):
        return previous
    try:
        observed = parse_datetime(pilot.get("fresh_observed_at") or "")
    except ValueError:
        return previous
    if not observed or timezone.is_naive(observed) or not previous <= observed <= timezone.now():
        return previous
    return observed


def _voucher_observed_at(voucher, connection, run, checkpoints):
    if not voucher:
        return None
    identity = master_record_id(voucher.external_id, connection.dataset_observed_guid)
    if not identity or _duplicate_accounting_identity(voucher, connection.dataset_observed_guid):
        return None
    if run:
        return master_observed_at(voucher, run)
    checkpoint = checkpoints.get("voucher_types")
    if (checkpoint and voucher.last_seen_at and checkpoint.baseline.started_at <= voucher.last_seen_at <= checkpoint.publication.completed_at
            and identity.replace("-", "") in checkpoint.evidence["usable"]
            and checkpoint.evidence["records"].get(identity, {}).get("name") == voucher.name):
        return checkpoint.publication.source_snapshot_at
    return None


def _partial_dispatch_checkpoints(connection, context, *,
                                  components=("ledger_groups", "ledgers", "voucher_types", "stock_masters"), scope=None):
    if scope is None:
        from . import company_onboarding
        from .master_sync import active_actual_baseline

        scope = active_actual_baseline()
        if not scope and company_onboarding.enabled():
            scope = company_onboarding.active_scope(connection) or {}
    if (scope.get("connection"), scope.get("dataset"), scope.get("workspace_revision"), scope.get("company_guid")) != (
        connection.pk, context.dataset_id, context.provenance, str(connection.dataset_observed_guid),
    ) or not scope.get("epoch") or not scope.get("agent"):
        return {}
    return {row.component: row for row in _rows(connection.pk, context.provenance).filter(
        component__in=components, source__version__in=PARTIAL_ACTUAL,
        source__epoch=scope["epoch"], source__company_guid=scope["company_guid"], recovery_reason="",
        publication__status="COMPLETED", publication__connection=connection, publication__agent_id=scope["agent"],
        publication__agent__is_active=True, publication__agent__revoked_at__isnull=True,
    ).select_related("baseline", "publication")}


def _sales_ledger_observed_at(row, run, connection, sales_checkpoints):
    if not row or sales_ledger_classification(row) != "eligible":
        return None
    company_guid = connection.dataset_observed_guid
    if run:
        if _current_ledger(row, run, company_guid):
            return min(master_observed_at(row, run), master_observed_at(row.parent_group, run))
        return None
    return _checkpoint_ledger_observed_at(row, connection, sales_checkpoints)


def _checkpoint_ledger_observed_at(row, connection, checkpoints):
    company_guid = connection.dataset_observed_guid
    group = row.parent_group
    if (not group or row.group_path != group.path or row.company_id != connection.company_id or row.connection_id != connection.pk
            or group.company_id != connection.company_id or group.connection_id != connection.pk):
        return None
    ledger_id = master_record_id(row.external_id, company_guid)
    group_id = master_record_id(group.external_id, company_guid)
    if not ledger_id or not group_id:
        return None
    for component, master, identity in (("ledgers", row, ledger_id), ("ledger_groups", group, group_id)):
        checkpoint = checkpoints.get(component)
        if (not checkpoint or not master.last_seen_at
                or not checkpoint.baseline.started_at <= master.last_seen_at <= checkpoint.publication.completed_at
                or identity.replace("-", "") not in checkpoint.evidence["usable"]):
            return None
        record = checkpoint.evidence["records"].get(identity, {})
        if (record.get("name") != master.name or (component == "ledgers" and record.get("parent") != group_id)
                or _duplicate_accounting_identity(master, company_guid)):
            return None
    return min(checkpoints[key].publication.source_snapshot_at for key in ("ledgers", "ledger_groups"))


def _eligible_dispatch_sales_ledger(row, run, connection, sales_checkpoints):
    return _sales_ledger_observed_at(row, run, connection, sales_checkpoints) is not None


def dispatch_accounting_readiness(context, order_id, selected_sets, *, freshness=None, dispatched_at=None,
                                  invoice_created_at=None, sales_ledger_id=None, voucher_type_id=None, voucher_class=None,
                                  apply_sales_rules=False, quantities_in_pieces=False):
    """Evaluate selected dispatched sets or invoice pieces against current local evidence.

    The caller authorizes the order before invoking this check. Phase 6B must
    run it again at the mutation boundary.
    """
    now = timezone.now()
    result = {
        **context.metadata(), "connection_id": None, "customer_ledger_ready": False,
        "lines": [], "grouped_lines": [], "tax_allocations": [], "freshness": {},
        "accounting": {}, "accounting_config": {}, "blocking": [], "warnings": [], "ready": False,
    }

    def block(code, message, **details):
        result["blocking"].append({**diagnostic(code, message), **details})

    def evidence(kind, observed_at, **details):
        limit = freshness.get(kind) if freshness else None
        status = dispatch_evidence_status(observed_at, limit, now)
        result["freshness"].setdefault(kind, []).append({
            "observed_at": observed_at.isoformat() if observed_at else None,
            "max_age_seconds": limit.total_seconds() if isinstance(limit, timedelta) else None,
            "status": status, **details,
        })
        if status != "fresh":
            label = kind.replace('_', ' ').capitalize()
            if status == "policy_unavailable":
                message = f"Invoice preparation needs an approved verification policy for {label.lower()}. Contact your StockFlow administrator."
            elif kind == "master_sync" and status == "missing":
                message = (_catalog_invoice_hold(connection, run)
                           or "Verify Tally invoice masters, including stock items and GST, before creating an invoice.")
            else:
                message = f"{label} evidence is {status.replace('_', ' ')}."
            block(f"verification_{status}", message, evidence=kind, **details)
        return status == "fresh"

    current = operating_context(context.brand_id)
    if (not current.available or current.paused or
        (current.dataset_id, current.mode, current.event_scope) != (context.dataset_id, context.mode, context.event_scope)):
        block("workspace_changed", "The authorized commercial workspace is no longer operational.")
        return result

    customers = current.scope(company_customers(current.brand_id))
    order = current.scope(Order.objects.filter(customer__in=customers)).select_related(
        "customer__tally_ledger__parent_group",
    ).filter(pk=order_id).first()
    if not order:
        block("order_outside_workspace", "The order is outside the authorized commercial workspace.")
        return result
    if current.mode == "STANDALONE":
        if sales_ledger_id is not None:
            block("sales_ledger_unavailable", "A Tally Sales ledger requires a Tally workspace.")
            return result
        result.update(ready=True, accounting_required=False)
        return result
    result["accounting_required"] = True
    if current.legacy:
        block("company_identity_not_verified", "The Tally workspace requires a verified commercial dataset.")
        return result

    connection = operational_connections(current.brand_id, context=current).select_related("dataset").first()
    if not connection:
        block("operational_connection_unavailable", "There is no uniquely authorized Tally connection for this dataset.")
        return result
    result.update(connection_id=connection.pk, connector_status=connection.status)
    connector_issue, enrolled, observation = dispatch_connector_evidence(current, connection)
    if connector_issue:
        block(connector_issue, CONNECTOR_EVIDENCE_MESSAGES[connector_issue])
        return result
    result["connector_last_seen_at"] = enrolled.last_seen_at.isoformat() if enrolled.last_seen_at else None
    if connection.status != "CONNECTED":
        result["warnings"].append(diagnostic(
            "connector_offline", "Connector transport is unavailable or degraded. Local evidence is checked separately.",
            "info",
        ))
    evidence("company_identity", dispatch_company_observed_at(current, connection, enrolled, observation))

    run = current_master_run(connection, current)
    if run and run.agent_id != enrolled.pk:
        run = None
    sales_checkpoints = _partial_dispatch_checkpoints(connection, current) if run is None else {}
    base_config = connection.accounting_config or {}
    customer = order.customer
    ledger = customer.tally_ledger
    sales_rule = None
    if apply_sales_rules and connection.sales_rules is not None:
        from .sales_rules import resolve, scoped_config, selection

        try:
            sales_rule = resolve(connection, customer, timezone.localdate(invoice_created_at or now), context=context)
            if any(selected is not None and selected != expected for selected, expected in
                   zip((sales_ledger_id, voucher_type_id, voucher_class), selection(sales_rule))):
                raise ValidationError("Use the Sales rule selected for this shipment.")
            sales_ledger_id, voucher_type_id, voucher_class = selection(sales_rule)
            base_config = scoped_config(connection, sales_rule)
        except ValidationError as error:
            block("sales_rule_required", str(error.detail[0]))
            return result
    pilot = installed_gst_item_pilot(connection, base_config)
    if not pilot or pilot.get("recurring_opt_in"):
        selection = {
            **base_config, "voucher_type_id": voucher_type_id or base_config.get("voucher_type_id"),
            "sales_ledger_id": sales_ledger_id or base_config.get("sales_ledger_id"),
        }
        if voucher_class is None:
            selection.pop("voucher_class", None)
        else:
            selection["voucher_class"] = voucher_class
        pilot = installed_gst_item_pilot(connection, selection, party_ledger=ledger)
    recurring = bool(pilot and pilot.get("recurring_opt_in"))
    if pilot and not recurring and (order.pk != pilot["order_id"] or str(order.customer.tally_ledger.external_id if order.customer.tally_ledger else "")
                  != pilot["party_identity"] or voucher_class != pilot["voucher_class"]):
        block("gst_pilot_scope_mismatch", "The approved GST test applies to one order, party and voucher class.")
        return result
    place, place_code, supply, treatment, gst_errors = validate_customer_gst(customer)
    installed_gst = ((base_config.get("invoice_representation"), base_config.get("invoice_tax_mode")) == ("INVENTORY", "NORMAL_GST")
                     and installed_optional_runtime(connection)
                     and (installed_optional_profile(connection) or {}).get("verified_gst_item_profiles"))
    if installed_gst and (not pilot or recurring):
        if gst_errors or not customer.gst or supply != SUPPLY_DOMESTIC or treatment != "TAXABLE":
            block("customer_accounting_conflict", _gst_customer_hold(customer, gst_errors), gst=gst_errors)
            return result
        if not pilot:
            block("gst_voucher_selection_unverified", "Choose a verified Sales voucher type, GST class, and matching Sales ledger for this customer’s place of supply.")
            return result
        sales_ledger_id, voucher_type_id, voucher_class = pilot["sales_ledger_id"], pilot["voucher_type_id"], pilot["voucher_class"]
    stock_config = {
        **base_config, "voucher_type_id": voucher_type_id, "sales_ledger_id": sales_ledger_id,
        "voucher_class": voucher_class,
    }
    stock_proof = (_catalog_stock_proof(current, connection, sales_checkpoints, config=stock_config) if pilot
                   else _catalog_no_gst_stock_proof(current, connection, sales_checkpoints))
    result["master_sync_run_id"] = run.pk if run else None
    if stock_proof:
        evidence("master_sync", stock_proof["observed_at"],
                 basis="selected_gst_pilot_stock" if pilot else "selected_no_gst_invoice_stock")
    else:
        evidence("master_sync", master_sync_observed_at(run))

    no_gst_test = ((connection.accounting_config or {}).get("invoice_tax_mode") == "NO_GST_TEST"
                   and no_gst_invoice_test_allowed(connection))
    if no_gst_test:
        gst_errors = []
    elif not tally_gst_registration_type(customer.gst_registration_type) and "invalid_gst_registration_type" not in gst_errors:
        gst_errors.append("invalid_gst_registration_type")
    if supply != SUPPLY_DOMESTIC:
        gst_errors.append("non_domestic_supply")
    if pilot:
        supplier = resolve_supplier_registration(connection, base_config)
        jurisdiction_matches = (
            bool(place_code and supplier["state_code"])
            and (place_code == supplier["state_code"]) == pilot["intra_state"]
        ) if recurring else place_code == pilot["state_code"]
        if not jurisdiction_matches or treatment != "TAXABLE" or recurring and not customer.gst:
            message = ("Select the verified interstate GST class with IGST for this customer’s place of supply."
                       if recurring and place_code and supplier["state_code"] and place_code != supplier["state_code"]
                       else "Select the verified GST class for this registered customer’s place of supply.")
            block("gst_pilot_scope_mismatch", message)
            return result
    if not customer_association_ready(customer, connection):
        block("customer_ledger_not_verified", "The customer has no active, verified two-way ledger association in this connection.")
        ledger = None
    else:
        conflicts = ledger_accounting_conflicts(customer, ledger)
        if (_duplicate_accounting_identity(ledger, connection.dataset_observed_guid)
                or _duplicate_accounting_identity(ledger.parent_group, connection.dataset_observed_guid)):
            block("customer_ledger_identity_ambiguous", "More than one current ledger or group uses the verified customer accounting GUID.")
            ledger = None
        elif conflicts or gst_errors:
            block("customer_accounting_conflict", "Customer accounting facts require review.", fields=conflicts, gst=gst_errors)
            ledger = None
        else:
            verified_at = None
            ledger_observed = master_observed_at(ledger, run)
            group_observed = master_observed_at(ledger.parent_group, run)
            if ledger_observed and group_observed:
                verified_at = min(ledger_observed, group_observed)
            elif sales_checkpoints:
                verified_at = _checkpoint_ledger_observed_at(ledger, connection, sales_checkpoints)
            if not verified_at and TallyLedgerSyncJob.objects.filter(
                company_id=current.brand_id, connection=connection, workspace_revision=current.provenance,
                customer=customer, ledger=ledger, operation="CREATE", status="SYNCED_VERIFIED",
                verified_at=customer.tally_synced_at,
            ).exists() and (not run or customer.tally_synced_at > run.completed_at):
                verified_at = customer.tally_synced_at
            verified_at = _pilot_observed_at(pilot, ledger.external_id, verified_at)
            result["customer_ledger_ready"] = evidence("customer_ledger", verified_at)

    if not isinstance(selected_sets, dict) or any(type(item_id) is not int for item_id in selected_sets):
        block("invalid_dispatch_quantities", "Select order items by integer ID and specify packed sets.")
        return result
    items = {item.pk: item for item in order.items.filter(pk__in=selected_sets)}
    packed = {}
    for pk, item in items.items():
        size = line_piece_count(item)
        sets = min(item.quantity, item.packed_quantity // size)
        packed[pk] = sets * size if quantities_in_pieces else sets
    if not selected_sets or items.keys() != selected_sets.keys() or any(
        type(quantity) is not int or not 0 < quantity <= packed[pk] for pk, quantity in selected_sets.items()
    ):
        block("invalid_dispatch_quantities", "Select quantities within the shipped pieces." if quantities_in_pieces
              else "Select valid order lines and only fully packed sets.")
        return result
    lines, subtotal = dispatch_invoice_items(((items[pk], selected_sets[pk]) for pk in sorted(items)),
                                             quantities_in_pieces=quantities_in_pieces)
    if pilot and not recurring:
        price_groups = {}
        for line in lines:
            rate = Decimal(str(line["item_price"]))
            price_groups[rate] = price_groups.get(rate, 0) + line["quantity"] * line["piece_count"]
        expected_groups = pilot.get("price_groups")
        if expected_groups is None:
            expected_groups = [{"rate": pilot["rate"], "pieces": pilot["pieces"]}]
        if (subtotal != Decimal(pilot["subtotal"]) or sum(price_groups.values()) != pilot["pieces"]
                or sorted(price_groups.items()) != sorted((Decimal(group["rate"]), group["pieces"]) for group in expected_groups)):
            block("gst_pilot_scope_mismatch", "The quantities, rates and total must match the single approved GST test.")
            return result
    invoice = DispatchInvoice(
        original_order=order, dispatch_order=order, customer=customer, dataset_id=current.dataset_id,
        item_snapshot=lines, subtotal=subtotal, total=subtotal, dispatched_at=dispatched_at or now,
        created_at=invoice_created_at,
        place_of_supply=place, place_of_supply_code=place_code, supply_classification=supply,
        gst_treatment=customer.gst_treatment or treatment,
    )
    if not dispatch_config_valid(base_config):
        block("accounting_config_invalid", "Re-save accounting configuration with imported master IDs and explicit tax rates.")
        return result
    result["accounting_config"] = deepcopy(base_config)
    config = base_config
    selected_sales_ledger = None
    if sales_ledger_id is not None:
        sales = _dispatch_sales_ledgers(connection).filter(pk=sales_ledger_id).first()
        if not _eligible_dispatch_sales_ledger(sales, run, connection, sales_checkpoints):
            block("sales_ledger_unverified", "Select a current Sales ledger for this customer in the active Tally company.")
            return result
        selected_sales_ledger = {"id": sales.pk, "name": sales.name}
        result["selected_sales_ledger"] = selected_sales_ledger
        config = {**base_config, "sales_ledger_id": sales.pk, "sales_ledger": sales.name}
    selected_voucher_type = None
    selected_class = None
    if voucher_type_id is not None:
        voucher = _dispatch_voucher_types(connection, current).filter(pk=voucher_type_id).first()
        if not _voucher_observed_at(voucher, connection, run, sales_checkpoints):
            block("voucher_type_unverified", "Select a current Sales voucher type in the active Tally company.")
            return result
        selected_voucher_type = {"id": voucher.pk, "name": voucher.name}
        result["selected_voucher_type"] = selected_voucher_type
        config = dispatch_voucher_config(connection, config, selected_voucher_type)
    if voucher_class is not None:
        if (config.get("invoice_representation"), config.get("invoice_tax_mode")) != ("INVENTORY", "NORMAL_GST"):
            block("voucher_class_requires_gst_item_invoice", "Select Item Invoice and Normal GST in Invoice Setup to use a GST voucher class.")
            return result
        selected_class = next((entry for entry in _approved_voucher_classes(current, voucher)
                               if entry["name"] == voucher_class), None) if selected_voucher_type else None
        if not selected_class:
            observed = _observed_dispatch_vouchers(connection, current, checkpoints=sales_checkpoints)
            if selected_voucher_type and voucher_class in observed.get(voucher.external_id, {}).get("classes", []):
                block("voucher_class_unverified", "This GST class needs an approved ledger allocation for the active workspace. Contact your StockFlow administrator.")
            else:
                block("voucher_class_unverified", "Select a verified class for this Sales voucher type.")
            return result
        if selected_class["sales_ledger"] != config.get("sales_ledger"):
            block("voucher_class_sales_ledger_mismatch", "Select the Sales ledger verified for this voucher class.")
            return result
        result["selected_voucher_class"] = voucher_class
    setup_stock_master = invoice_setup_stock_master(connection)
    rate_day = None
    if pilot:
        rate_day = (timezone.localdate(invoice.created_at or invoice.dispatched_at, timezone.get_default_timezone())
                    if recurring else date.fromisoformat(pilot["voucher_date"]))
    mapped = resolve_invoice_stock_mappings(invoice, connection, require_explicit=True,
                                            setup_stock_master=setup_stock_master, invoice_date=rate_day)
    result["lines"] = mapped
    shared_id = setup_stock_master.pk if setup_stock_master else config.get("invoice_stock_master_id")
    masters = TallyStockMaster.objects.filter(
        company_id=current.brand_id, connection=connection, pk__in={
            line["stock_master_id"] for line in mapped if line["stock_master_id"]
        },
    ).in_bulk()
    configurations = TallyStockMasterConfiguration.objects.filter(
        company_id=current.brand_id, connection=connection, is_active=True, mapping_status="VERIFIED",
        pk__in={line["stock_master_configuration_id"] for line in mapped if line["stock_master_id"]},
    ).in_bulk()
    for line in mapped:
        master = masters.get(line["stock_master_id"])
        line_id = line["order_item_id"]
        if stock_proof and line["stock_mapping_issue"] != "stockflow_item_ineligible":
            line.update(stock_mapping_issue=None, stock_mapping_status="VERIFIED", stock_master_id=None,
                        stock_master_configuration_id=None, stock_item_description=stock_proof["name"],
                        tally_stock_item_name=stock_proof["name"], verified_tally_stock_identity=stock_proof["identity"],
                        unit=stock_proof["unit"], hsn=stock_proof["hsn"])
            if pilot:
                line.update(pilot["rates"])
            evidence("stock_master", stock_proof["observed_at"], order_item_id=line_id)
        elif line["stock_mapping_issue"]:
            block(line["stock_mapping_issue"], "Verify the selected line's explicit item or category stock mapping.", order_item_id=line_id)
        elif not master or not seen_in_master_run(master, run):
            block("stock_master_missing_from_current_sync", "The mapped stock master was not observed in the current completed sync.", order_item_id=line_id)
        else:
            if verified_master_baseline(run):
                evidence("master_sync", master_observed_at(master, run), order_item_id=line_id)
            config_row = configurations.get(line["stock_master_configuration_id"])
            mapped_at = min(master.verified_at, config_row.updated_at) if master.verified_at and config_row else None
            if no_gst_test and master.pk == shared_id and not line["stock_master_configuration_id"]:
                mapped_at = master.verified_at
            evidence("stock_master", mapped_at, order_item_id=line_id)
            if shared_id and shared_id != master.pk:
                block("invoice_shared_stock_conflict", "The company-wide invoice stock setting disagrees with the explicit line mapping.", order_item_id=line_id)
        line["quantity_pieces"] = line["quantity"] * line["piece_count"]

    readiness = invoice_readiness(invoice, connection, ledger, mapped_items=mapped, include_snapshot=True,
                                  selected_sales_ledger=selected_sales_ledger, selected_voucher_type=selected_voucher_type,
                                  voucher_class=voucher_class, config_override=base_config if sales_rule else None)
    if sales_rule:
        snapshot = readiness["snapshot"]
        snapshot["sales_rule"] = sales_rule
        rates = {Decimal(str(line["gst_rate"])) for line in snapshot["grouped_lines"] if line.get("gst_rate") is not None}
        if rates != {Decimal(sales_rule["rate"])} or any(line.get("gst_rate") is None for line in snapshot["grouped_lines"]):
            block("sales_rule_rate_unverified", "Verify the effective GST rate for every shipped item against the selected Sales rule.")
    accounting_config = ({**config, "tax_ledgers": readiness["snapshot"]["accounting_config"]["tax_ledgers"]}
                         if recurring else config)
    _check_accounting(connection, accounting_config, run, result, block, evidence, audited_config=connection.accounting_config or {},
                      sales_checkpoints=sales_checkpoints, pilot=pilot)
    for field in ("grouped_lines", "tax_allocations", "total"):
        result[field] = readiness[field]
    result["subtotal"] = str(subtotal)
    result["blocking"].extend(readiness["blocking"])
    result["warnings"].extend(readiness["warnings"])
    if pilot and (not stock_proof or not recurring and readiness["total"] != pilot["total"]
                  or readiness["snapshot"].get("installed_gst_item_invoice") != pilot):
        block("gst_pilot_scope_mismatch", "The invoice or configured stock evidence differs from the approved GST test.")
    if selected_class and (sorted(row["ledger"] for row in readiness["tax_allocations"]) != selected_class["tax_ledgers"]
            or any(row["sales_ledger"] not in ("", selected_class["sales_ledger"]) for row in readiness["grouped_lines"])):
        block("voucher_class_allocations_mismatch", "The verified Sales or tax allocations do not match this voucher class.")
    if settings.TALLY_RULE_ENGINE_ENABLED:
        _check_resolved_ledger_rules(connection, readiness, run, block, sales_checkpoints)
    if (not settings.TALLY_RULE_ENGINE_ENABLED and config.get("invoice_tax_mode", "NORMAL_GST") == "NORMAL_GST"
        and not readiness["blocking"]):
        supplier = resolve_supplier_registration(connection, config)
        tax_ledgers = applicable_tax_ledgers(accounting_config, supplier["state_code"], place_code, invoice.gst_treatment)
        components = {tax["kind"].lower(): Decimal(str(tax["rate"])) for tax in tax_ledgers}
        if "utgst" in components:
            components.setdefault("sgst", components["utgst"])
        tax_rate = sum((Decimal(tax["rate"]) for tax in readiness["tax_allocations"]), Decimal(0))
        exempt = invoice.gst_treatment in {TREATMENT_EXEMPT, TREATMENT_NIL}
        if any(
            (not exempt and (line["gst_rate"] is None or line["cess_rate"] is None))
            or Decimal(line["gst_rate"] or 0) != tax_rate or Decimal(line["cess_rate"] or 0) != 0
            or any(
                line.get(f"{kind}_rate") is not None and kind in components
                and Decimal(line[f"{kind}_rate"]) != components[kind]
                for kind in ("cgst", "sgst", "igst")
            )
            for line in mapped
        ):
            block("gst_allocation_mismatch", "The configured legacy tax allocations do not represent the selected lines' verified GST and Cess.")
    latest = operating_context(context.brand_id)
    if latest.event_scope != current.event_scope or latest.paused or latest.mode != current.mode:
        block("workspace_changed", "The workspace changed while checking accounting readiness.")
    result["ready"] = not result["blocking"]
    if result["ready"]:
        snapshot = readiness["snapshot"]
        result["approval_facts"] = _approval_facts(connection, ledger, snapshot, config)
        if selected_class:
            result["approval_facts"]["voucher_class"] = selected_class
        if pilot:
            result["approval_facts"]["installed_gst_item_invoice"] = pilot
        if installed_evidence := snapshot.get("installed_no_gst_accounting_evidence"):
            result["approval_facts"]["installed_no_gst_accounting_evidence"] = installed_evidence
        if stock_proof:
            result["approval_facts"]["selected_invoice_stock_proof"] = {
                name: stock_proof[name] for name in ("identity", "provider_sha256", "reference_sha256", "catalog_digest")
            }
        result["invoice_snapshot"] = snapshot
    return result


def _approval_facts(connection, ledger, snapshot, config, *, stock_effect=None):
    ledger_ids = {ledger.pk, config["sales_ledger_id"]}
    ledger_ids.update(tax["ledger_id"] for tax in snapshot["accounting_config"]["tax_ledgers"])
    ledger_ids.update(item["sales_ledger_id"] for item in snapshot["items"] if item.get("sales_ledger_id"))
    ledger_facts = [
        {"id": row.pk, "guid": row.external_id, "name": row.name,
         "group_guid": row.parent_group.external_id, "group_path": row.group_path}
        for row in TallyLedger.objects.filter(company=connection.company, connection=connection, pk__in=ledger_ids)
        .select_related("parent_group").order_by("pk")
    ]
    voucher = TallyVoucherType.objects.get(pk=config["voucher_type_id"], connection=connection)
    if snapshot["invoice_representation"] == "INVENTORY" and stock_effect is None:
        auth = TallyStockDeductionAuthorization.objects.get(company=connection.company, connection=connection)
        stock_effect = {"id": auth.pk, "authorized_by": auth.authorized_by_id,
                        "authorized_at": auth.authorized_at.isoformat(), "risk_acknowledged": auth.risk_acknowledged}
    return {
        "company_guid": snapshot["tally_company_guid"], "ledger_id": ledger.pk,
        "ledger_guid": ledger.external_id, "ledgers": ledger_facts,
        "voucher": {"id": voucher.pk, "guid": voucher.external_id, "name": voucher.name,
                    "numbering_method": voucher.numbering_method, "inventory": voucher.is_inventory_voucher},
        "stock_effect_authorization": stock_effect,
        "tax_and_party": {key: snapshot[key] for key in (
            "supplier_state", "supplier_state_code", "supplier_gstin", "gst_treatment", "supply_classification",
            "place_of_supply", "place_of_supply_code", "customer_gstin", "customer_gst_registration_type",
            "customer_state", "customer_state_code", "customer_country", "customer_pan",
        )},
    }


def _check_accounting(connection, config, run, result, block, evidence, *, audited_config=None, sales_checkpoints=None, pilot=None):
    company_id = connection.company_id
    representation = str(config.get("invoice_representation") or config.get("voucher_mode") or "").upper()
    result["accounting"] = {
        "representation": representation, "sales_ledger_id": config.get("sales_ledger_id"),
        "voucher_type_id": config.get("voucher_type_id"), "state": connection.accounting_config_state,
        "invoice_tax_mode": config.get("invoice_tax_mode", "NORMAL_GST"),
    }
    # Reuse the exact accounting setup audit. A heartbeat or unrelated update is
    # insufficient evidence that the stored accounting configuration was reviewed.
    event = TallyManagementAudit.objects.filter(
        company_id=company_id, connection=connection, action="ACCOUNTING_CONFIG_UPDATED",
    ).order_by("-created_at", "-pk").first()
    audited_at = event.created_at if event and event.details == (config if audited_config is None else audited_config) else None
    result["accounting_config_audit_id"] = event.pk if audited_at else None
    if connection.accounting_config_state != "VERIFIED":
        block("accounting_config_unverified", "The current accounting configuration has not been verified.")
    evidence("accounting_config", audited_at)

    tax_ledgers = config.get("tax_ledgers") or []
    if config.get("invoice_tax_mode") == "NO_GST_TEST" and no_gst_invoice_test_allowed(connection):
        tax_ledgers = []
    sales_id = config.get("sales_ledger_id")
    ledger_ids = {sales_id, *(tax.get("ledger_id") for tax in tax_ledgers)} - {None}
    ledgers = TallyLedger.objects.filter(
        company_id=company_id, connection=connection,
    ).select_related("parent_group").in_bulk(ledger_ids)

    def current_ledger(ledger, expected_name, eligible):
        if not (ledger and ledger.name == expected_name
                and _current_ledger(ledger, run, connection.dataset_observed_guid) and eligible(ledger)):
            return False
        if verified_master_baseline(run):
            evidence("master_sync", min(master_observed_at(ledger, run), master_observed_at(ledger.parent_group, run)),
                     ledger_id=ledger.pk)
        return True

    sales = ledgers.get(sales_id)
    sales_observed = _sales_ledger_observed_at(sales, run, connection, sales_checkpoints or {})
    if sales:
        sales_observed = _pilot_observed_at(pilot, sales.external_id, sales_observed)
    if sales_observed is None or sales.name != config.get("sales_ledger"):
        block("sales_ledger_unverified", "Select a current, explicitly configured Sales ledger.")
    elif sales_checkpoints or verified_master_baseline(run):
        evidence("master_sync", sales_observed, ledger_id=sales.pk)
    voucher = TallyVoucherType.objects.filter(
        company_id=company_id, connection=connection, pk=config.get("voucher_type_id"),
    ).first()
    voucher_observed = _voucher_observed_at(voucher, connection, run, sales_checkpoints or {})
    if voucher:
        voucher_observed = _pilot_observed_at(pilot, voucher.external_id, voucher_observed)
    if not voucher_observed or voucher.name != config.get("voucher_type"):
        block("voucher_type_unverified", "Select a current, explicitly configured voucher type.")
    elif verified_master_baseline(run) or not run:
        evidence("master_sync", voucher_observed, voucher_type_id=voucher.pk)

    for tax in tax_ledgers:
        try:
            if not Decimal(str(tax["rate"])).is_finite():
                raise ValueError
        except (ValueError, ArithmeticError):
            block("accounting_config_invalid", "A configured tax rate is invalid.")
            continue
        imported = ledgers.get(tax.get("ledger_id"))
        verified_tax = current_ledger(imported, tax.get("ledger"), tax_ledger_classification)
        if (not verified_tax and pilot and imported and imported.name == tax.get("ledger")
                and tax_ledger_classification(imported)):
            observed = _checkpoint_ledger_observed_at(imported, connection, sales_checkpoints or {})
            observed = _pilot_observed_at(pilot, imported.external_id, observed)
            verified_tax = evidence("master_sync", observed, ledger_id=imported.pk)
        if not verified_tax:
            block("tax_ledger_unverified", "A configured tax ledger is missing from the current verified accounting projection.")
    if representation == "INVENTORY" and not TallyStockDeductionAuthorization.objects.filter(
        company_id=company_id, connection=connection, is_authorized=True, risk_acknowledged=True,
        authorized_at__lte=timezone.now(), authorized_by__isnull=False,
    ).exists():
        block("tally_stock_deduction_not_allowed", "Inventory representation requires current explicit Tally stock-effect authorization.")


def _duplicate_accounting_identity(master, company_guid):
    identity = master_record_id(master.external_id, company_guid)
    return type(master).objects.filter(connection_id=master.connection_id).exclude(pk=master.pk).alias(
        identity=normalized_guid("external_id"),
    ).filter(identity=identity.replace("-", "")).exists()


def _current_ledger(ledger, run, company_guid):
    group = ledger.parent_group
    return bool(
        master_record_id(ledger.external_id, company_guid) and group and group.company_id == ledger.company_id
        and master_record_id(group.external_id, company_guid)
        and group.connection_id == ledger.connection_id
        and seen_in_master_run(ledger, run) and seen_in_master_run(group, run)
        and not _duplicate_accounting_identity(ledger, company_guid)
    )


def _check_resolved_ledger_rules(connection, readiness, run, block, sales_checkpoints):
    ledgers = TallyLedger.objects.filter(
        company_id=connection.company_id, connection=connection,
    ).select_related("parent_group")
    tax_ids = {row["ledger_id"] for row in readiness["tax_allocations"] if "ledger_id" in row}
    sales_ids = {
        item["sales_ledger_id"] for line in readiness["grouped_lines"] for item in line["original_items"]
        if item.get("sales_ledger_id")
    }
    by_id = ledgers.in_bulk(tax_ids | sales_ids)
    if any(pk not in by_id or not _current_ledger(by_id[pk], run, connection.dataset_observed_guid)
           or not tax_ledger_classification(by_id[pk]) for pk in tax_ids):
        block("tax_ledger_unverified", "A resolved tax ledger is missing from the current verified accounting projection.")
    if any(not _eligible_dispatch_sales_ledger(by_id.get(pk), run, connection, sales_checkpoints) for pk in sales_ids):
        block("sales_ledger_unverified", "A resolved Sales ledger is missing from the current verified accounting projection.")
