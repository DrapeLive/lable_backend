"""Correct only the local Stock_flow draft's imported Sales ledger/voucher selection."""

from django.db import connection as db_connection, transaction

from apps.tally.models import TallyCompanyConnection, TallyLedger, TallyManagementAudit, TallyVoucherType
from apps.tally.services import accounting_config_readiness, sales_ledger_classification
from manual_verification.r1_2f_refresh_local_stock_hsn import COMPANY, GUID, clean, export


@transaction.atomic
def run():
    if db_connection.settings_dict.get("HOST") != "db":
        raise RuntimeError("This verification update requires the local Compose database")
    companies = export("StockFlowCompanies", "Company", ("Name", "GUID"))
    if len([c for c in companies.iter("COMPANY") if clean(c.findtext("NAME")) == COMPANY
            and clean(c.findtext("GUID")) == GUID]) != 1:
        raise RuntimeError("Live local Tally company identity did not match; no update made")

    connection = TallyCompanyConnection.objects.select_for_update().get(
        pk=2, name=COMPANY, verified_company_identifier=GUID,
    )
    ledger = TallyLedger.objects.select_related("parent_group").get(
        connection=connection, company=connection.company, name="Local Sale",
    )
    if sales_ledger_classification(ledger) != "eligible":
        raise RuntimeError("Local Sale is not an imported, non-customer Sales ledger")
    voucher = TallyVoucherType.objects.get(
        connection=connection, company=connection.company, name="Gst Sale",
    )
    before = connection.accounting_config or {}
    if before.get("sales_ledger") not in ("Trends", "Local Sale"):
        raise RuntimeError("Saved Sales ledger changed since diagnosis; no update made")
    config = dict(before, sales_ledger=ledger.name, sales_ledger_id=ledger.pk,
                  voucher_type=voucher.name, voucher_type_id=voucher.pk,
                  voucher_numbering_verified=False)
    readiness = accounting_config_readiness(connection, config)
    connection.accounting_config = config
    connection.accounting_config_state = "VERIFIED" if readiness["ready"] else "NEEDS_REVIEW"
    connection.save(update_fields=["accounting_config", "accounting_config_state", "updated_at"])
    TallyManagementAudit.objects.create(
        company=connection.company, connection=connection,
        action="ACCOUNTING_CONFIG_UPDATED",
        details={"source": "local_verification", "sales_ledger_id": ledger.pk,
                 "voucher_type_id": voucher.pk, "ready": readiness["ready"]},
    )
    print("Draft saved:", config["voucher_type"], config["sales_ledger"])
    print("Ready:", readiness["ready"])
    print("Blocking:", [i["code"] for i in readiness["issues"] if i["invoice_blocking"]])


if __name__ == "__main__":
    run()
