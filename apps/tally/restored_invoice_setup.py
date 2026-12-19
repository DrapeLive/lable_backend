"""Match read-only invoice setup to an already verified test voucher."""

from decimal import Decimal, InvalidOperation
from re import fullmatch

from apps.business.datasets import operating_context

from .master_sync import ACTUAL_SETUP
from .models import TallyLedger, TallyMasterCheckpoint, TallyUnitOfMeasure, TallyVoucherType
from .prepared_sync import active_test_scope


def reference_for_setup(connection, config):
    context = operating_context(connection.company_id)
    scope = active_test_scope(context)
    approved = scope.get("invoice_setup_reference")
    if (not approved or scope.get("connection") != connection.pk or scope.get("dataset") != connection.dataset_id
            or scope.get("company_guid") != str(connection.dataset_observed_guid)
            or approved["epoch"] != scope["epoch"] or approved["company_guid"] != scope["company_guid"]
            or (config.get("invoice_representation"), config.get("invoice_tax_mode"), config.get("sync_intent"))
            != ("INVENTORY", "NORMAL_GST", "OPTIONAL")
            or config.get("optional_voucher_enabled") is not True
            or config.get("optional_voucher_type_id") != config.get("voucher_type_id")):
        return None

    stock = approved["stock"]
    if (config.get("invoice_stock_catalog_id"), config.get("unit")) != (stock["identity"], stock["unit"]):
        return None
    checkpoints = {row.component: row for row in TallyMasterCheckpoint.objects.filter(
        connection=connection, workspace_revision=context.provenance, recovery_reason="",
        component__in=("stock_masters", "voucher_types", "ledgers", "units"), source__version=ACTUAL_SETUP,
        source__company_guid=scope["company_guid"], source__epoch=scope["epoch"], publication__status="COMPLETED",
        publication__connection=connection, publication__agent_id=scope["agent"],
    )}
    if len(checkpoints) != 4 or checkpoints["stock_masters"].digest != stock["catalog_digest"]:
        return None

    def catalog_match(component, identity, name):
        checkpoint = checkpoints[component]
        return (identity.replace("-", "") in checkpoint.evidence["usable"]
                and checkpoint.evidence["records"].get(identity, {}).get("name") == name)

    if not catalog_match("stock_masters", stock["identity"], stock["name"]):
        return None
    voucher = TallyVoucherType.objects.filter(
        connection=connection, pk=config.get("voucher_type_id"), name=config.get("voucher_type"),
        numbering_method__iexact="Automatic",
    ).exclude(is_inventory_voucher=False).first()
    unit = TallyUnitOfMeasure.objects.filter(
        connection=connection, pk=config.get("unit_id"), name=stock["unit"],
    ).first()
    tax_ledgers = config.get("tax_ledgers") or []
    if not voucher or not unit or not catalog_match("units", unit.external_id, unit.name):
        return None
    if not isinstance(tax_ledgers, list) or not all(isinstance(row, dict) for row in tax_ledgers):
        return None

    sales_id = config.get("sales_ledger_id")
    ledger_ids = [row.get("ledger_id") for row in tax_ledgers]
    if not all(type(pk) is int and pk > 0 for pk in [sales_id, *ledger_ids]):
        return None
    ledger_ids.append(sales_id)
    ledgers = {row.pk: row for row in TallyLedger.objects.filter(connection=connection, pk__in=ledger_ids)}
    sales = ledgers.get(sales_id)
    if not sales or sales.name != config.get("sales_ledger") or not catalog_match("ledgers", sales.external_id, sales.name):
        return None
    if not catalog_match("voucher_types", voucher.external_id, voucher.name):
        return None

    try:
        if not all(row["ledger_id"] in ledgers
                   and catalog_match("ledgers", ledgers[row["ledger_id"]].external_id, row.get("ledger"))
                   for row in tax_ledgers):
            return None
        taxes = {(ledgers[row["ledger_id"]].external_id, row["kind"], Decimal(row["rate"])) for row in tax_ledgers}
    except (InvalidOperation, KeyError, TypeError):
        return None
    for reference in approved["vouchers"]:
        if ((voucher.external_id, sales.external_id) != (reference["voucher"], reference["sales_ledger"])
                or not fullmatch(r"[a-f0-9]{64}", reference["readback_sha256"])
                or config.get("voucher_class", reference["voucher_class"]) != reference["voucher_class"]):
            continue
        expected = {(row["ledger"], row["kind"], Decimal(row["rate"])) for row in reference["taxes"]}
        other_split = {"CGST", "SGST", "UTGST"} if any(kind == "IGST" for _, kind, _ in expected) else {"IGST"}
        if {tax for tax in taxes if tax[1] not in other_split} == expected:
            return {"date": reference["date"], "voucher_class": reference["voucher_class"],
                    "stock_item": {"external_id": stock["identity"], "name": stock["name"], "unit": stock["unit"]}}
    return None
