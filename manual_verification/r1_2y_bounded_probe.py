"""R1.2Y — Bounded read-only live probe of TallyPrime (7 requests max).
Approved by user on 2026-11-11. Read-only XML exports only.
"""
import os, sys, time, urllib.request, urllib.error
import xml.etree.ElementTree as ET

ENDPOINT = "http://localhost:9000"
COMPANY = "Stock_flow"
EXPECTED_GUID = "0d8bda67-9326-4c3a-8ce4-8c60862bbd4a"
MAX_RESPONSE_BYTES = 8 * 1024 * 1024
DEADLINE_SECONDS = 15

results = []


def export(collection, kind, fields, company=True, request_id=None):
    methods = "".join(f"<NATIVEMETHOD>{f}</NATIVEMETHOD>" for f in fields)
    sv = f"<SVCURRENTCOMPANY>{COMPANY}</SVCURRENTCOMPANY>" if company else ""
    body = (
        f"<ENVELOPE><HEADER><VERSION>1</VERSION><TALLYREQUEST>Export</TALLYREQUEST>"
        f"<TYPE>Collection</TYPE><ID>{collection}</ID></HEADER><BODY><DESC><STATICVARIABLES>"
        f"<SVEXPORTFORMAT>$$SysName:XML</SVEXPORTFORMAT>{sv}</STATICVARIABLES>"
        f'<TDL><TDLMESSAGE><COLLECTION NAME="{collection}" ISMODIFY="No"><TYPE>'
        + kind + "</TYPE>" + methods + "</COLLECTION></TDLMESSAGE></TDL></DESC></BODY></ENVELOPE>"
    )
    req = urllib.request.Request(ENDPOINT, body.encode(), {"Content-Type": "application/xml"})
    start = time.monotonic()
    try:
        with urllib.request.urlopen(req, timeout=DEADLINE_SECONDS) as resp:
            raw = resp.read(MAX_RESPONSE_BYTES + 1)
        elapsed = time.monotonic() - start
        if len(raw) > MAX_RESPONSE_BYTES:
            raise ValueError(f"Response exceeds {MAX_RESPONSE_BYTES} bytes")
        root = ET.fromstring(raw.replace(b"&#4;", b" "))
        return root, elapsed
    except Exception as ex:
        elapsed = time.monotonic() - start
        raise RuntimeError(f"Request {request_id or collection} failed after {elapsed:.2f}s: {ex}")


def clean(value):
    text = (value or "").strip().lstrip("\x04").strip()
    return "" if text.lower() in ("not found", "not applicable", "(null)", "") else text


def record(request_id, method, elapsed, status, detail):
    results.append({
        "request_id": request_id,
        "method": method,
        "duration_s": round(elapsed, 3),
        "status": status,
        "detail": detail,
    })
    print(f"[{request_id}] {method}: {status} ({elapsed:.3f}s) — {detail[:200]}")
    return status == "OK"


def main():
    stop = False

    # 1. Server health — GET /
    try:
        start = time.monotonic()
        req = urllib.request.Request(ENDPOINT + "/")
        with urllib.request.urlopen(req, timeout=DEADLINE_SECONDS) as resp:
            body = resp.read().decode("utf-8", "replace")
        elapsed = time.monotonic() - start
        stop = not record("1", "GET /", elapsed, "OK", body.strip()[:80])
    except Exception as ex:
        stop = record("1", "GET /", 0, "FAILED", str(ex))

    if not stop:
        # 2. Company identity
        try:
            root, elapsed = export("Company", "Company", ("Name", "GUID", "GSTIN"), company=True, request_id="2")
            companies = list(root.iter("COMPANY"))
            match = None
            for c in companies:
                name = clean(c.findtext("NAME"))
                guid = clean(c.findtext("GUID"))
                gstin = clean(c.findtext("GSTIN"))
                if name == COMPANY or guid == EXPECTED_GUID:
                    match = c
            if match is None:
                stop = record("2", "Company export", elapsed, "MISMATCH", f"{len(companies)} companies, none matched {COMPANY}/{EXPECTED_GUID}")
            else:
                detail = f"name={clean(match.findtext('NAME'))!r} guid={clean(match.findtext('GUID'))!r} gstin={clean(match.findtext('GSTIN'))!r}"
                stop = not record("2", "Company export", elapsed, "OK", detail)
        except Exception as ex:
            stop = record("2", "Company export", 0, "FAILED", str(ex))

    if not stop:
        # 3. Voucher type metadata — Sales and Gst Sale
        try:
            root, elapsed = export("VoucherType", "VoucherType", (
                "NAME", "NUMBERINGMETHOD", "USEDAUTOMATICNUMBERING",
                "PREFIX", "SUFFIX", "STARTINGNUMBER", "WIDTHOFNUMBER",
                "PREVENTDUPLICATES", "ISINVENTORYVOUCHER",
            ), company=True, request_id="3")
            vts = {}
            for v in root.iter("VOUCHERTYPE"):
                name = clean(v.get("NAME") or v.findtext("NAME") or "")
                if not name:
                    continue
                vts[name] = {
                    "numbering_method": clean(v.findtext("NUMBERINGMETHOD")),
                    "auto": clean(v.findtext("USEDAUTOMATICNUMBERING")),
                    "prefix": clean(v.findtext("PREFIX")),
                    "is_inventory": clean(v.findtext("ISINVENTORYVOUCHER")),
                }
            sales = vts.get("Sales") or vts.get("Gst Sale")
            detail = ", ".join(f"{k}={vts[k]!r}" for k in sorted(vts))
            stop = not record("3", "VoucherType export", elapsed, "OK", detail if sales else "No Sales/Gst Sale found")
        except Exception as ex:
            stop = record("3", "VoucherType export", 0, "FAILED", str(ex))

    if not stop:
        # 4. Ledger export — Sales ledger classification using PARENT
        try:
            root, elapsed = export("Ledger", "Ledger", (
                "NAME", "PARENT", "ISCUSTOMER", "CLOSINGBALANCE", "GSTIN",
            ), company=True, request_id="4")
            ledgers = {}
            for l in root.iter("LEDGER"):
                name = clean(l.get("NAME") or l.findtext("NAME") or "")
                if not name:
                    continue
                ledgers[name] = {
                    "parent": clean(l.findtext("PARENT")),
                    "customer": clean(l.findtext("ISCUSTOMER")),
                    "balance": clean(l.findtext("CLOSINGBALANCE")),
                    "gstin": clean(l.findtext("GSTIN")),
                }
            trends = ledgers.get("Trends")
            local_sale = ledgers.get("Local Sale")
            detail = f"total={len(ledgers)}; Trends={trends!r}; Local Sale={local_sale!r}"
            stop = not record("4", "Ledger export", elapsed, "OK", detail)
        except Exception as ex:
            stop = record("4", "Ledger export", 0, "FAILED", str(ex))

    if not stop:
        # 5. GST registration export
        try:
            root, elapsed = export("TaxUnit", "TaxUnit", (
                "NAME", "GSTREGNUMBER", "STATENAME",
                "GSTREGISTRATIONDETAILS.LIST", "GSTREGISTRATIONDETAILS.LIST.FROMDATE",
                "GSTREGISTRATIONDETAILS.LIST.REGISTRATIONTYPE", "GSTREGISTRATIONDETAILS.LIST.STATE",
                "GSTREGISTRATIONDETAILS.LIST.ISINACTIVE", "GSTREGISTRATIONDETAILS.LIST.GSTR1PERIODICITY",
            ), company=True, request_id="5")
            units = []
            for u in root.iter("TAXUNIT"):
                units.append({
                    "name": clean(u.get("NAME") or u.findtext("NAME") or ""),
                    "gstin": clean(u.findtext("GSTREGNUMBER") or u.findtext("TAXREGISTRATION") or ""),
                    "state": clean(u.findtext("STATENAME")),
                })
            detail = f"total={len(units)}; {units[:3]!r}"
            stop = not record("5", "TaxUnit export", elapsed, "OK", detail)
        except Exception as ex:
            stop = record("5", "TaxUnit export", 0, "FAILED", str(ex))

    if not stop:
        # 6. Stock item Juniour Shirt
        try:
            root, elapsed = export("StockItem", "StockItem", (
                "NAME", "BASEUNITS", "PARENT", "OPENINGBALANCE", "CLOSINGBALANCE",
                "GSTHSNCODE", "GSTHSNNAME", "GSTCLASSIFICATION",
                "GSTDETAILS.LIST", "GSTDETAILS.LIST.RATE", "GSTDETAILS.LIST.GSTRATE",
                "HSNDETAILS.LIST", "HSNDETAILS.LIST.HSNCODE",
            ), company=True, request_id="6")
            junior = None
            for s in root.iter("STOCKITEM"):
                name = clean(s.get("NAME") or "")
                if name == "Juniour Shirt":
                    gst_rates = []
                    hsn_nodes = []
                    for lst in s.findall(".//GSTDETAILS.LIST"):
                        rate_node = lst.find("GSTRATE") or lst.find("RATE")
                        rate = clean(rate_node.text) if rate_node is not None else ""
                        if rate:
                            gst_rates.append(rate)
                    for lst in s.findall(".//HSNDETAILS.LIST"):
                        code = clean(lst.findtext("HSNCODE"))
                        if code:
                            hsn_nodes.append(code)
                    junior = {
                        "unit": clean(s.findtext("BASEUNITS")),
                        "opening": clean(s.findtext("OPENINGBALANCE")),
                        "closing": clean(s.findtext("CLOSINGBALANCE")),
                        "hsn_direct": clean(s.findtext("GSTHSNCODE") or s.findtext("GSTHSNNAME")),
                        "classif": clean(s.findtext("GSTCLASSIFICATION")),
                        "gst_rates": gst_rates,
                        "hsn_list": hsn_nodes,
                    }
                    break
            detail = f"Juniour Shirt={junior!r}"
            stop = not record("6", "StockItem export", elapsed, "OK" if junior else "NOT_FOUND", detail)
        except Exception as ex:
            stop = record("6", "StockItem export", 0, "FAILED", str(ex))

    if not stop:
        # 7. Customer ledger Shalu
        try:
            root, elapsed = export("Ledger", "Ledger", (
                "NAME", "PARENT", "ISCUSTOMER", "PARTYTYPE",
                "CLOSINGBALANCE", "GSTIN",
            ), company=True, request_id="7")
            shalu = None
            for l in root.iter("LEDGER"):
                name = clean(l.get("NAME") or l.findtext("NAME") or "")
                if name == "Shalu":
                    shalu = {
                        "parent": clean(l.findtext("PARENT")),
                        "customer": clean(l.findtext("ISCUSTOMER")),
                        "balance": clean(l.findtext("CLOSINGBALANCE")),
                        "gstin": clean(l.findtext("GSTIN")),
                    }
                    break
            detail = f"Shalu={shalu!r}"
            stop = not record("7", "Ledger export (Shalu)", elapsed, "OK" if shalu else "NOT_FOUND", detail)
        except Exception as ex:
            stop = record("7", "Ledger export (Shalu)", 0, "FAILED", str(ex))

    print("\n" + "=" * 60)
    print("R1.2Y PROBE SUMMARY")
    print("=" * 60)
    for r in results:
        print(f"  [{r['request_id']}] {r['method']}: {r['status']} ({r['duration_s']}s) — {r['detail'][:150]}")
    if stop:
        print("\nPROBE STOPPED: an error or instability was detected.")
        sys.exit(1)
    print("\nPROBE COMPLETE: all seven requests succeeded.")


if __name__ == "__main__":
    main()
