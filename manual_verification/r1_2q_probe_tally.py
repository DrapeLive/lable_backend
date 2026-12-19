"""R1.2Q — Tally live probe for final invoice blockers."""
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
import sys
import os

ENDPOINT = "http://localhost:9000"
COMPANY = "Stock_flow"


def export(collection, kind, fields, company=True):
    methods = "".join(f"<NATIVEMETHOD>{f}</NATIVEMETHOD>" for f in fields)
    sv = f"<SVCURRENTCOMPANY>{COMPANY}</SVCURRENTCOMPANY>" if company else ""
    body = (
        "<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST>"
        "<TYPE>Collection</TYPE><ID>" + collection + "</ID></HEADER><BODY><DESC><STATICVARIABLES>"
        "<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>" + sv + "</STATICVARIABLES>"
        '<TDL><TDLMESSAGE><COLLECTION NAME="' + collection + '" ISMODIFY="No"><TYPE>'
        + kind + "</TYPE>" + methods + "</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    )
    req = Request(ENDPOINT, body.encode(), {"Content-Type": "application/xml"})
    with urlopen(req, timeout=15) as resp:
        raw = resp.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Tally response exceeds 8 MiB; stop probing")
    return ET.fromstring(raw.replace(b"&#4;", b" "))


def clean(value):
    text = (value or "").strip().lstrip("\x04").strip()
    return "" if text.lower() in ("not found", "not applicable", "(null)", "") else text


def main():
    errors = []
    
    # 1. Company identity
    companies = export("Company", "Company", ("Name", "GUID", "GSTIN"), company=True)
    matched = None
    for c in companies.iter("COMPANY"):
        name = clean(c.findtext("NAME"))
        guid = clean(c.findtext("GUID"))
        gstin = clean(c.findtext("GSTIN"))
        print(f"[1] COMPANY: name={name!r} guid={guid!r} gstin={gstin!r}")
        if name == COMPANY or guid == "0d8bda67-9326-4c3a-8ce4-8c60862bbd4a":
            matched = c
    
    # 2. Voucher types FULL detail
    vts = export("VoucherType", "VoucherType", (
        "NAME", "NUMBERINGMETHOD", "USEDAUTOMATICNUMBERING",
        "PREFIX", "SUFFIX", "STARTINGNUMBER", "WIDTHOFNUMBER",
        "PREVENTDUPLICATES", "ISINVENTORYVOUCHER",
    ), company=True)
    vt_map = {}
    print("\n[2] VOUCHER TYPES")
    for v in vts.iter("VOUCHERTYPE"):
        name = clean(v.get("NAME") or v.findtext("NAME") or "")
        if not name:
            continue
        nm = clean(v.findtext("NUMBERINGMETHOD"))
        auto = clean(v.findtext("USEDAUTOMATICNUMBERING"))
        prefix = clean(v.findtext("PREFIX"))
        inv = clean(v.findtext("ISINVENTORYVOUCHER"))
        vt_map[name] = {"numbering_method": nm, "auto_numbering": auto, 
                        "prefix": prefix, "is_inventory": inv}
        print(f"  {name!r} num={nm!r} auto={auto!r} prefix={prefix!r} inv={inv!r}")
    
    sales_vt = vt_map.get("Sales") or vt_map.get("Gst Sale")
    
    # 3. ALL ledgers with full detail
    ledgers = export("Ledger", "Ledger", (
        "NAME", "GROUP", "ISCUSTOMER", "PARTYTYPE",
        "CLOSINGBALANCE", "GSTIN", "LEDGERALIAS",
    ), company=True)
    ledger_map = {}
    print("\n[3] ALL LEDGERS")
    for l in ledgers.iter("LEDGER"):
        name = clean(l.get("NAME") or l.findtext("NAME") or "")
        if not name:
            continue
        grp = clean(l.findtext("GROUP"))
        is_cust = clean(l.findtext("ISCUSTOMER"))
        party_type = clean(l.findtext("PARTYTYPE"))
        bal = clean(l.findtext("CLOSINGBALANCE"))
        gstin = clean(l.findtext("GSTIN"))
        alias = clean(l.findtext("LEDGERALIAS"))
        ledger_map[name] = {"group": grp, "customer": is_cust, "party_type": party_type,
                           "balance": bal, "gstin": gstin, "alias": alias}
        print(f"  {name!r} GROUP={grp!r} customer={is_cust!r} gstin={gstin!r}")
    
    # 4. Stock items with HSN/GST details
    items = export("StockItem", "StockItem", (
        "NAME", "BASEUNITS", "PARENT", "OPENINGBALANCE", "CLOSINGBALANCE",
        "GSTHSNCODE", "GSTHSNNAME", "GSTCLASSIFICATION",
        "GSTDETAILS.LIST", "GSTDETAILS.LIST.RATE", "GSTDETAILS.LIST.GSTRATE",
        "HSNDETAILS.LIST", "HSNDETAILS.LIST.HSNCODE",
    ), company=True)
    junior = None
    print("\n[4] STOCK ITEMS WITH GST")
    for s in items.iter("STOCKITEM"):
        name = clean(s.get("NAME") or "")
        if not name:
            continue
        unit = clean(s.findtext("BASEUNITS"))
        obal = clean(s.findtext("OPENINGBALANCE"))
        cbal = clean(s.findtext("CLOSINGBALANCE"))
        hsn_dir = clean(s.findtext("GSTHSNCODE") or s.findtext("GSTHSNNAME"))
        classif = clean(s.findtext("GSTCLASSIFICATION"))
        
        # Gather GST rate entries
        gst_rates = []
        for lst in s.findall(".//GSTDETAILS.LIST"):
            rate_node = lst.find("GSTRATE") or lst.find("RATE")
            rate = clean(rate_node.text) if rate_node is not None else ""
            if rate:
                gst_rates.append(rate)
        
        hsn_nodes = []
        for lst in s.findall(".//HSNDETAILS.LIST"):
            code = clean(lst.findtext("HSNCODE"))
            if code:
                hsn_nodes.append(code)
        
        print(f"  {name!r} unit={unit!r} ob={obal!r} cb={cbal!r} hsn_dir={hsn_dir!r} classif={classif!r} rates={gst_rates} hsn_list={hsn_nodes}")
        if name == "Juniour Shirt":
            junior = s
            junior_unit = unit
            junior_hsn = hsn_dir
            junior_gst_rates = gst_rates
            junior_hsn_list = hsn_nodes
    
    # 5. Existing vouchers count & SF references
    vv = export("Voucher", "Voucher", (
        "DATE", "VOUCHERNUMBER", "PARTYLEDGERNAME", "VOUCHERTYPENAME", "REFERENCE",
    ), company=True)
    all_vouchers = list(vv.iter("VOUCHER"))
    sf_refs = [clean(v.findtext("REFERENCE")) for v in all_vouchers 
               if clean(v.findtext("REFERENCE")).startswith("SF-INV-")]
    sales_count = sum(1 for v in all_vouchers if clean(v.findtext("VOUCHERTYPENAME")) in ("Sales", "Gst Sale"))
    print(f"\n[5] VOUCHERS: total={len(all_vouchers)} sales-type={sales_count} SF-referenced={sf_refs}")
    
    # 6. Ledger groups for classification
    groups = export("LedgerGroup", "LedgerGroup", ("NAME", "PARENT"), company=True)
    print("\n[6] LEDGER GROUPS")
    for g in groups.iter("LEDGERGROUP"):
        name = clean(g.findtext("NAME"))
        parent = clean(g.findtext("PARENT"))
        if name:
            print(f"  {name!r} parent={parent!r}")
    
    # Summary
    print("\n" + "=" * 60)
    print("PROBE COMPLETE")
    if junior:
        print(f"Juniour Shirt: unit={junior_unit!r} hsn={junior_hsn!r} gst_rates={junior_gst_rates} hsn_list={junior_hsn_list}")
    if sales_vt:
        print(f"Sales VT: numbering={sales_vt['numbering_method']!r} auto={sales_vt['auto_numbering']!r} inventory={sales_vt['is_inventory']!r}")
    local_sale = ledger_map.get("Local Sale")
    shalu = ledger_map.get("Shalu")
    trends = ledger_map.get("Trends")
    if local_sale:
        print(f"Local Sale: group={local_sale['group']!r} customer={local_sale['customer']!r}")
    if shalu:
        print(f"Shalu: group={shalu['group']!r} customer={shalu['customer']!r} gstin={shalu['gstin']!r}")
    if trends:
        print(f"Trends: group={trends['group']!r} customer={trends['customer']!r} gstin={trends['gstin']!r}")


if __name__ == "__main__":
    if os.environ.get("STOCKFLOW_LIVE_TALLY_APPROVED") != "1":
        sys.exit("Requires separately approved live probe and exclusive access to Tally; set STOCKFLOW_LIVE_TALLY_APPROVED=1 after approval")
    main()
