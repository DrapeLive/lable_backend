"""One-item local verification refresh; run via manage.py shell in backend-web-1."""

from types import SimpleNamespace
import os
from urllib.request import Request, urlopen
from xml.etree import ElementTree as ET

from django.db import transaction

from apps.tally.models import TallyCompanyConnection, TallyStockMaster
from apps.tally.services import accounting_config_readiness, upsert_stock_masters


COMPANY = "Stock_flow"
GUID = "0d8bda67-9326-4c3a-8ce4-8c60862bbd4a"
ENDPOINT = "http://host.docker.internal:9000"


def export(collection, kind, fields, company=False):
    methods = "".join(f"<NATIVEMETHOD>{field}</NATIVEMETHOD>" for field in fields)
    current = f"<SVCURRENTCOMPANY>{COMPANY}</SVCURRENTCOMPANY>" if company else ""
    body = (
        f"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST>"
        f"<TYPE>Collection</TYPE><ID>{collection}</ID></HEADER><BODY><DESC><STATICVARIABLES>"
        f"<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>{current}</STATICVARIABLES>"
        f'<TDL><TDLMESSAGE><COLLECTION NAME="{collection}" ISMODIFY="No"><TYPE>{kind}</TYPE>'
        f"{methods}</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    )
    request = Request(ENDPOINT, body.encode(), {"Content-Type": "application/xml"})
    with urlopen(request, timeout=15) as response:
        raw = response.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Tally response exceeds 8 MiB")
    return ET.fromstring(raw.replace(b"&#4;", b" "))


def clean(value):
    text = (value or "").strip().lstrip("\x04").strip()
    return "" if text.lower() in ("not found", "not applicable") else text


def run():
    if os.environ.get("STOCKFLOW_LIVE_TALLY_APPROVED") != "1":
        raise RuntimeError("Requires separately approved live Tally access and exclusive endpoint use")
    companies = export("StockFlowCompanies", "Company", ("Name", "GUID"))
    if len([c for c in companies.iter("COMPANY") if clean(c.findtext("NAME")) == COMPANY
            and clean(c.findtext("GUID")) == GUID]) != 1:
        raise RuntimeError("Live Tally company name/GUID is not the authorized local company")

    connection = TallyCompanyConnection.objects.get(pk=2, name=COMPANY, verified_company_identifier=GUID)
    items = export("StockFlowStockItems", "StockItem", (
        "Name", "GUID", "BASEUNITS", "PARENT", "GSTHSNCODE", "GSTHSNNAME",
        "GSTDETAILS.LIST", "HSNDETAILS.LIST",
    ), company=True)
    matches = [node for node in items.iter("STOCKITEM") if node.get("NAME") == "Juniour Shirt"]
    if len(matches) != 1:
        raise RuntimeError(f"Expected one Juniour Shirt stock item, received {len(matches)}")
    item = matches[0]
    identity = clean(item.findtext("GUID"))
    direct = clean(item.findtext("GSTHSNCODE")) or clean(item.findtext("GSTHSNNAME"))
    nested = next((hsn for node in item.findall(".//HSNDETAILS.LIST/HSNCODE")
                   if (hsn := clean(node.text))), "")
    if direct and nested and direct != nested:
        raise RuntimeError("Direct and HSN-details codes disagree; no update made")
    hsn = direct or nested
    if not hsn or not hsn.isdigit():
        raise RuntimeError("No verified numeric HSN in the live stock master; no update made")
    unit = clean(item.findtext("BASEUNITS"))
    with transaction.atomic():
        master = TallyStockMaster.objects.select_for_update().get(
            connection=connection, external_id=identity, name="Juniour Shirt",
        )
        if not unit or master.unit != unit:
            raise RuntimeError("Live base unit differs from the imported master; no update made")
        before = (master.hsn, master.hsn_source)
        upsert_stock_masters(SimpleNamespace(company=connection.company, connection=connection), [{
            "external_id": identity, "name": master.name, "hsn": hsn,
            "hsn_source": "STOCK_ITEM" if direct else "GST_DETAILS",
            "unit": unit, "raw_xml": ET.tostring(item, encoding="unicode"),
        }])
        master.refresh_from_db()
        if master.hsn != hsn:
            raise RuntimeError("Local master HSN did not persist")
    readiness = accounting_config_readiness(connection, connection.accounting_config)
    print("Verified company:", COMPANY, GUID)
    print("Master HSN:", before, "->", (master.hsn, master.hsn_source))
    print("Invoice readiness:", readiness["ready"])
    print("Remaining blockers:", [i["code"] for i in readiness["issues"] if i.get("invoice_blocking")])


if __name__ == "__main__":
    run()
