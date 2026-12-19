"""Probe local TallyPrime on localhost:9000 — full fields."""
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET
import os

ENDPOINT = "http://localhost:9000"
COMPANY = "Stock_flow"


def export(collection, kind, fields, company=False):
    methods = "".join(f"<NATIVEMETHOD>{f}</NATIVEMETHOD>" for f in fields)
    sv = f"<SVCURRENTCOMPANY>{COMPANY}</SVCURRENTCOMPANY>" if company else ""
    body = (
        f"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST>"
        f"<TYPE>Collection</TYPE><ID>{collection}</ID></HEADER><BODY><DESC><STATICVARIABLES>"
        f"<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>{sv}</STATICVARIABLES>"
        '<TDL><TDLMESSAGE><COLLECTION NAME="' + collection + '" ISMODIFY="No"><TYPE>'
        + kind + "</TYPE>" + methods + "</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    )
    req = Request(ENDPOINT, body.encode(), {"Content-Type": "application/xml"})
    with urlopen(req, timeout=15) as resp:
        raw = resp.read(8 * 1024 * 1024 + 1)
    if len(raw) > 8 * 1024 * 1024:
        raise ValueError("Tally response exceeds 8 MiB; stop probing")
    # Also try without COMPANY filter
    if b"<ENVELOPE" not in raw or len(raw) < 100:
        return None
    return ET.fromstring(raw.replace(b"&#4;", b" "))


def clean(value):
    text = (value or "").strip().lstrip("\x04").strip()
    return "" if text.lower() in ("not found", "not applicable", "(null)", "") else text


def main():
    print("=" * 60)
    print("LOCAL TALLYPRIME PROBE — http://localhost:9000")
    print("=" * 60)

    # 1. Company identity (with full fields)
    companies = export("Company", "Company", ("Name", "GUID", "STANDARDFEATURES", "YEARSTART"))
    print("\n[1] COMPANIES")
    if companies is None:
        print("  FAILED to get company data — trying alternative request...")
    else:
        for c in companies.iter("COMPANY"):
            name = clean(c.findtext("NAME"))
            guid = clean(c.findtext("GUID"))
            print(f"  {name!r}  GUID={guid!r}")

    # 2. Stock items with full detail
    items = export("StockItem", "StockItem",
        ("NAME","GUID","PARENT","BASEUNITS","OPENINGBALANCE","CLOSINGBALANCE",
         "GSTHSNCODE","GSTHSNNAME","GSTDETAILS.LIST","HSNDETAILS.LIST"),
        company=True)
    print("\n[2] STOCK ITEMS")
    if items is not None:
        for s in items.iter("STOCKITEM"):
            name = clean(s.get("NAME") or "")
            guid = clean(s.findtext("GUID"))
            unit = clean(s.findtext("BASEUNITS"))
            parent = clean(s.findtext("PARENT"))
            obal = clean(s.findtext("OPENINGBALANCE"))
            cbal = clean(s.findtext("CLOSINGBALANCE"))
            gsthsc = clean(s.findtext("GSTHSNCODE") or s.findtext("GSTHSNNAME"))
            hsn_node = s.find(".//HSNDETAILS.LIST/HSNCODE")
            hsn_live = clean(hsn_node.text) if hsn_node is not None else "(none)"
            src_node = s.find(".//HSNDETAILS.LIST/SRCOFHSNDETAILS")
            hsn_src = clean(src_node.text) if src_node is not None else "(none)"
            print(f"  {name!r}  unit={unit!r} parent={parent!r} ob={obal!r} cb={cbal!r}")
            print(f"       gsthsc={gsthsc!r} hsn_live={hsn_live!r} hsn_src={hsn_src!r} guid={guid!r}")

    # 3. Ledger groups
    groups = export("LedgerGroup", "LedgerGroup", ("NAME","PARALLELCLASSIFICATION"), company=True)
    print("\n[3] LEDGER GROUPS")
    if groups is not None:
        for g in groups.iter("LEDGERGROUP"):
            name = clean(g.findtext("NAME"))
            pc = clean(g.findtext("PARALLELCLASSIFICATION"))
            print(f"  {name!r} pc={pc!r}")

    # 4. Ledgers with group info
    ledgers = export("Ledger", "Ledger",
        ("NAME","GROUP","ISCUSTOMER","CLOSINGBALANCE","PARTYNAME","LEDGERALIAS"),
        company=True)
    print("\n[4] LEDGERS")
    if ledgers is not None:
        for l in ledgers.iter("LEDGER"):
            name = clean(l.get("NAME") or l.findtext("NAME") or "")
            grp = clean(l.findtext("GROUP"))
            alias = clean(l.findtext("LEDGERALIAS"))
            iscust = clean(l.findtext("ISCUSTOMER"))
            bal = clean(l.findtext("CLOSINGBALANCE"))
            party = clean(l.findtext("PARTYNAME"))
            if name:
                print(f"  {name!r} GROUP={grp!r} ALIAS={alias!r} CUSTOMER={iscust!r} BAL={bal!r}")

    # 5. Voucher types with full numbering details
    vt = export("VoucherType", "VoucherType",
        ("NAME","NUMBERINGMETHOD","USEDAUTOMATICNUMBERING","ISDELETEALLOWED"),
        company=True)
    print("\n[5] VOUCHER TYPES")
    if vt is not None:
        for v in vt.iter("VOUCHERTYPE"):
            name = clean(v.get("NAME") or v.findtext("NAME") or "")
            nm = clean(v.findtext("NUMBERINGMETHOD"))
            auto = clean(v.findtext("USEDAUTOMATICNUMBERING"))
            print(f"  {name!r} numbering={nm!r} auto={auto!r}")

    # 6. Existing Sales vouchers
    vv = export("Voucher", "Voucher",
        ("DATE","VOUCHERNUMBER","PARTYLEDGERNAME","VOUCHERTYPENAME","REFERENCE","ISDEEMEDPOSITIVE"),
        company=True)
    print("\n[6] EXISTING VOUCHERS")
    if vv is not None:
        all_vouchers = list(vv.iter("VOUCHER"))
        sales_vouchers = [v for v in all_vouchers if clean(v.findtext("VOUCHERTYPENAME")) in ("Sales","Gst Sale")]
        print(f"  Total: {len(all_vouchers)}  Sales-type: {len(sales_vouchers)}")
        for i, v in enumerate(sales_vouchers[-10:], start=len(sales_vouchers)-9 if len(sales_vouchers)>10 else 1):
            ref = clean(v.findtext("REFERENCE"))
            vn = clean(v.findtext("VOUCHERNUMBER"))
            pt = clean(v.findtext("PARTYLEDGERNAME"))
            vt2 = clean(v.findtext("VOUCHERTYPENAME"))
            date = clean(v.findtext("DATE"))
            print(f"  #{i} type={vt2!r} num={vn!r} party={pt!r} ref={ref!r} date={date!r}")

        sf_refs = [v for v in all_vouchers if (v.findtext("REFERENCE") or "").startswith("SF-INV-")]
        print(f"\n[7] StockFlow-referenced vouchers: {len(sf_refs)}")
        for v in sf_refs:
            print(f"  ref={(v.findtext('REFERENCE') or '').strip()} num={(v.findtext('VOUCHERNUMBER') or '').strip()}")

    print("\n" + "=" * 60)


if __name__ == "__main__":
    if os.environ.get("STOCKFLOW_LIVE_TALLY_APPROVED") != "1":
        raise SystemExit("Requires separately approved live probe and exclusive access to Tally; set STOCKFLOW_LIVE_TALLY_APPROVED=1 after approval")
    main()
