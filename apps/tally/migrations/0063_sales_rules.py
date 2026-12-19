from decimal import Decimal, InvalidOperation

from django.db import migrations, models


def migrate_sales_rules(apps, schema_editor):
    Connection = apps.get_model("tally", "TallyCompanyConnection")
    Audit = apps.get_model("tally", "TallyManagementAudit")
    database = schema_editor.connection.alias
    for connection in Connection.objects.using(database).filter(is_enabled=True, dataset_id__isnull=False).iterator():
        config = connection.accounting_config or {}
        sales, voucher = config.get("sales_ledger_id"), config.get("voucher_type_id")
        if not sales or not voucher or config.get("invoice_tax_mode") == "NO_GST_TEST":
            continue
        review = Audit.objects.using(database).filter(connection_id=connection.pk, action="INVOICE_CLASS_REVIEW",
            details__facts__selection__0=sales, details__facts__selection__1=voucher).order_by("-pk").first()
        facts = review.details.get("facts", {}) if review else {}
        selection = facts.get("selection", [])
        voucher_class = selection[2] if len(selection) == 3 else config.get("voucher_class", "")
        rows = config.get("tax_ledgers") or []
        rules = []
        for supply, kinds in (("INTRASTATE", {"CGST", "SGST"}), ("INTERSTATE", {"IGST"})):
            taxes = [row for row in rows if row.get("kind") in kinds and row.get("ledger_id")]
            if len(taxes) != len(kinds) or {row["kind"] for row in taxes} != kinds:
                continue
            try:
                rate = sum(Decimal(str(row["rate"])) for row in taxes)
            except (KeyError, InvalidOperation):
                continue
            if not rate.is_finite() or not 0 < rate <= 100:
                continue
            try:
                reviewed_taxes = {(row["name"], row["kind"], Decimal(str(row["rate"]))) for row in facts.get("taxes", [])}
                configured_taxes = {(row["ledger"], row["kind"], Decimal(str(row["rate"]))) for row in taxes}
            except (KeyError, InvalidOperation):
                continue
            approved = bool(voucher_class and config.get("gst_registration_id") and reviewed_taxes == configured_taxes)
            rules.append({
                "id": supply.lower(), "name": "Local Sales" if supply == "INTRASTATE" else "Interstate Sales",
                "supply": supply, "treatment": "TAXABLE", "rate": format(rate, "f"),
                "sales_ledger_id": sales, "voucher_type_id": voucher, "voucher_class": voucher_class,
                "taxes": [{"ledger_id": row["ledger_id"], "kind": row["kind"], "rate": str(row["rate"])} for row in taxes],
                "registration_id": config.get("gst_registration_id"), "starts_on": None, "ends_on": None,
                "enabled": approved,
            })
        # Drafts without positive allocation evidence must not take over the legacy setup.
        if any(rule["enabled"] for rule in rules):
            Connection.objects.using(database).filter(pk=connection.pk).update(sales_rules=rules)


class Migration(migrations.Migration):
    dependencies = [("tally", "0062_optional_operation_profile")]
    operations = [
        migrations.AddField("tallycompanyconnection", "sales_rules", models.JSONField(blank=True, editable=False, null=True)),
        migrations.RunPython(migrate_sales_rules, migrations.RunPython.noop),
    ]
