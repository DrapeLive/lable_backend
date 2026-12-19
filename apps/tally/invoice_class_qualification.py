"""Independent, reusable authority to verify and prepare one accounting setup."""

from hashlib import sha256
from json import dumps
from xml.etree import ElementTree
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, connections
from rest_framework.exceptions import PermissionDenied, ValidationError

from . import company_onboarding, fleet
from .master_sync import ACTUAL_SETUP
from .models import TallyLedger, TallyManagementAudit, TallyVoucherType


REVIEW = "INVOICE_CLASS_REVIEW"


def _facts(connection, context, scope, selection, *, config_override=None):
    from .dispatch_readiness import (
        _checkpoint_ledger_observed_at, _observed_dispatch_vouchers, _partial_dispatch_checkpoints, _voucher_observed_at,
    )
    from .invoice_setup_verification import _config_digest
    from .services import sales_ledger_classification, tax_ledger_classification

    config = config_override if config_override is not None else connection.accounting_config or {}
    sales_id, voucher_id, class_name = selection
    if (scope["profile"] != ACTUAL_SETUP or scope["workspace_revision"] != context.provenance
            or config.get("invoice_representation") != "INVENTORY" or config.get("invoice_tax_mode") != "NORMAL_GST"
            or config.get("sync_intent") != "OPTIONAL" or config.get("optional_voucher_enabled") is not True
            or voucher_id != config.get("voucher_type_id") or voucher_id != config.get("optional_voucher_type_id")
            or sales_id != config.get("sales_ledger_id") or not class_name):
        raise ValidationError("Choose the saved GST Item Invoice voucher type and Sales ledger.")
    checkpoints = _partial_dispatch_checkpoints(
        connection, context, components=("ledger_groups", "ledgers", "voucher_types"), scope=scope,
    )
    voucher = TallyVoucherType.objects.filter(connection=connection, pk=voucher_id).first()
    sales = TallyLedger.objects.filter(connection=connection, pk=sales_id).select_related("parent_group").first()
    if (not _voucher_observed_at(voucher, connection, None, checkpoints)
            or not sales or not _checkpoint_ledger_observed_at(sales, connection, checkpoints)
            or sales.name != config.get("sales_ledger") or sales_ledger_classification(sales) != "eligible"):
        raise ValidationError("The selected voucher type or Sales ledger needs a current master checkpoint.")
    catalog = _observed_dispatch_vouchers(connection, context, checkpoints=checkpoints)
    allocation = catalog.get(voucher.external_id, {}).get("allocations", {}).get(class_name)
    if not allocation or allocation.get("sales_ledger") != sales.name:
        raise ValidationError("The selected Tally class does not allocate to this Sales ledger.")
    taxes = []
    for rule in config.get("tax_ledgers") or []:
        if rule.get("ledger") not in allocation["tax_ledgers"]:
            continue
        ledger = TallyLedger.objects.filter(connection=connection, pk=rule["ledger_id"]).select_related("parent_group").first()
        if (not ledger or ledger.name != rule["ledger"] or not tax_ledger_classification(ledger)
                or not _checkpoint_ledger_observed_at(ledger, connection, checkpoints)):
            raise ValidationError("A tax ledger required by the selected class needs a current master checkpoint.")
        taxes.append({"ledger": ledger.external_id, "name": ledger.name, "parent": ledger.parent_group.name,
                      "kind": rule["kind"], "rate": str(rule["rate"])})
    taxes.sort(key=lambda row: row["kind"])
    if ([row["kind"] for row in taxes] not in (["CGST", "SGST"], ["IGST"])
            or sorted(row["name"] for row in taxes) != allocation["tax_ledgers"]):
        raise ValidationError("The saved tax ledgers do not match the allocation of the selected GST class.")
    return {
        "runtime": {key: scope[key] for key in ("company", "company_guid", "epoch", "workspace_revision", "endpoint",
                    "data_directory", "provider_version", "provider_edition", "onboarding_decision", "credential")},
        "selection": list(selection), "config": _config_digest(connection),
        **({"rule_config": config_override} if config_override is not None else {}),
        "voucher": {"id": voucher.external_id, "name": voucher.name, "class": class_name},
        "sales": {"id": sales.external_id, "name": sales.name, "parent": sales.parent_group.name},
        "group": {"id": sales.parent_group.external_id, "name": sales.parent_group.name},
        "taxes": taxes,
    }


def review(connection, context, scope, actor, data):
    from .invoice_setup_verification import verify_class_evidence

    if (not isinstance(data, dict) or data.keys() - {"selection", "provider", "independent", "sales_rule"}
            or not {"selection", "provider", "independent"} <= data.keys()
            or not isinstance(data["selection"], list) or len(data["selection"]) != 3
            or any(type(pk) is not int or pk <= 0 for pk in data["selection"][:2])
            or not isinstance(data["selection"][2], str) or not 0 < len(data["selection"][2]) <= 100):
        raise ValidationError("Supply the selected class and both independent accounting captures.")
    configuration = None
    if "sales_rule" in data:
        from .sales_rules import scoped_config, selection

        rule = next((item for item in connection.sales_rules or [] if item["id"] == data["sales_rule"] and item["enabled"]), None)
        if not rule or list(selection(rule)) != data["selection"]:
            raise ValidationError("Choose the current enabled Sales rule that matches the independent reference.")
        configuration = scoped_config(connection, rule)
    facts = _facts(connection, context, scope, data["selection"], config_override=configuration)
    proofs = {}
    try:
        for key in ("provider", "independent"):
            evidence = data[key]
            if not isinstance(evidence, dict) or evidence.keys() != {"voucher", "ledgers"}:
                raise ValueError("Each accounting capture needs the voucher and exact allocated ledgers.")
            allocation = verify_class_evidence(facts, evidence, qualify_adjustments=True)
            facts["adjustments"] = allocation["adjustments"]
            proofs[key] = sha256(dumps(evidence, sort_keys=True).encode()).hexdigest()
        if proofs["provider"] == proofs["independent"]:
            raise ValueError("Supply a separately obtained accounting reference.")
    except (ValueError, InvalidOperation, ElementTree.ParseError) as error:
        raise ValidationError(str(error)) from None
    state = fleet.state_for(connection)
    if not state or state.pause or any(item.get("window") for item in state.installations.values()):
        raise ValidationError("Finish the active Tally operation before recording the class decision.")
    try:
        with connections[company_onboarding.REVIEW_DB].cursor() as cursor:
            cursor.execute("SELECT public.sf_tally_record_invoice_class(%s,%s,%s,%s::jsonb)",
                           [context.brand_id, connection.pk, actor.pk, dumps({"facts": facts, "proofs": proofs})])
    except IntegrityError:
        raise PermissionDenied("The independent class review could not be recorded.") from None


def current(connection, context, scope, selection, *, config_override=None):
    from .invoice_setup_verification import review_config_matches

    reviews = TallyManagementAudit.objects.filter(
        connection=connection, company_id=context.brand_id, action=REVIEW,
        details__facts__selection=list(selection),
    )
    reviews = (reviews.filter(details__facts__rule_config=config_override) if config_override is not None else
               reviews.exclude(details__facts__has_key="rule_config"))
    event = reviews.order_by("-pk").values("pk", "details").first()
    if event:
        facts = _facts(connection, context, scope, selection, config_override=config_override)
        reviewed = event["details"].get("facts", {})
        if "adjustments" not in reviewed or not review_config_matches(connection, reviewed.get("config")):
            return None
        def comparable(value):
            return {**{key: item for key, item in value.items() if key not in {"adjustments", "config"}},
                    "taxes": [{**tax, "rate": Decimal(tax["rate"])} for tax in value["taxes"]]}
        if comparable(reviewed) == comparable(facts):
            return {**facts, "adjustments": reviewed["adjustments"], "decision": event["pk"]}


def dispatch_choices(connection, context, voucher):
    """List independently reviewed classes for the current saved preparation setup."""
    config = connection.accounting_config or {}
    scope = company_onboarding.active_scope(connection) if company_onboarding.enabled() else None
    if not scope or voucher.pk != config.get("voucher_type_id") or not config.get("sales_ledger_id"):
        return {}
    selected = TallyManagementAudit.objects.filter(connection=connection, company_id=context.brand_id, action=REVIEW,
        details__facts__runtime__onboarding_decision=scope["onboarding_decision"],
        details__facts__selection__0=config["sales_ledger_id"], details__facts__selection__1=voucher.pk,
    ).values_list("details__facts__selection__2", flat=True).distinct()
    choices = {}
    for name in selected:
        try:
            approved = current(connection, context, scope, (config["sales_ledger_id"], voucher.pk, name))
        except ValidationError:
            continue
        if approved:
            choices[name] = {"name": name, "sales_ledger": approved["sales"]["name"],
                             "tax_ledgers": sorted(tax["name"] for tax in approved["taxes"])}
    return choices


def approved_runtime(connection):
    """Advertise only targeted read capability to the enrolled installation."""
    if not company_onboarding.enabled():
        return None
    scope = company_onboarding.active_scope(connection)
    if scope and scope["profile"] == ACTUAL_SETUP and TallyManagementAudit.objects.filter(
        connection=connection, company_id=connection.company_id, action=REVIEW,
        details__facts__runtime__onboarding_decision=scope["onboarding_decision"],
    ).exists():
        return scope["manual_customer_refresh"]
