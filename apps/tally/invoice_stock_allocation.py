"""Qualify the explicit allocation used by a specific Tally Item Invoice setup."""

from json import dumps
from re import fullmatch
from xml.etree import ElementTree

from django.db import IntegrityError, OperationalError, connections, transaction
from rest_framework.exceptions import ValidationError

from .invoice_setup_verification import PREPARED, _config_digest, _identity, _value, _xml, review_config_matches
from .models import TallyManagementAudit
from .stock_mapping import master_record_id


REVIEW = "INVOICE_STOCK_ALLOCATION_REVIEW"


def current(connection, scope, identities, voucher_class):
    binding = _scope(connection, scope, identities, voucher_class)
    digest = binding.pop("config")
    reviews = TallyManagementAudit.objects.filter(
        company_id=connection.company_id, connection=connection, action=REVIEW,
        details__scope__contains=binding,
    ).order_by("-pk").values("id", "details")
    if exact := reviews.filter(details__scope__config=digest).first():
        return exact
    for saved in reviews:
        if review_config_matches(connection, saved["details"]["scope"].get("config")):
            return saved


def _scope(connection, scope, identities, voucher_class):
    return {"onboarding": scope["onboarding_decision"], "revision": scope["workspace_revision"],
            "epoch": scope["epoch"], "credential": scope["credential"], "config": _config_digest(connection),
            "provider": scope["provider_version"], "stock": identities["stock"],
            "voucher": identities["voucher_type"], "class": voucher_class}


def review(connection, scope, snapshot, evidence, reviewer):
    from .company_onboarding import REVIEW_DB
    from .services import canonical_hash

    line = snapshot["grouped_lines"][0]
    identities = snapshot["master_identities"]
    config = snapshot["accounting_config"]
    allocation = verify_allocation(evidence, company=scope["company_guid"],
        stock={"id": identities["stock"], "name": line["tally_stock_item_name"], "unit": line["unit"]},
        voucher_type=config["voucher_type"], voucher_class=config["voucher_class"])
    details = {"scope": _scope(connection, scope, identities, config["voucher_class"]),
               "allocation": allocation, "evidence": {key: canonical_hash(value) for key, value in evidence.items()}}
    existing = current(connection, scope, identities, config["voucher_class"])
    if existing and all(existing["details"][key] == value for key, value in details.items()):
        return existing
    try:
        with transaction.atomic(using=REVIEW_DB), connections[REVIEW_DB].cursor() as cursor:
            cursor.execute("SET LOCAL lock_timeout = '5s'")
            cursor.execute("SELECT public.sf_tally_record_invoice_allocation(%s,%s,%s,%s::jsonb)",
                           [connection.company_id, connection.pk, reviewer.pk, dumps(details)])
            identifier = cursor.fetchone()[0]
    except OperationalError as error:
        if getattr(error.__cause__, "sqlstate", None) != "55P03":
            raise
        raise ValidationError("A company update is in progress. Retry the stock allocation review.") from None
    except IntegrityError:
        raise ValidationError("The independent allocation evidence could not be recorded.") from None
    return {"id": identifier, "details": details}


def revise_invoice(connection, context, scope, reviewer, data):
    from apps.orders.models import DispatchInvoice, DispatchInvoiceAudit
    from .services import canonical_hash, invoice_operation_jobs

    invoice_id, prior_digest = data.get("invoice"), data.get("replace_sha256")
    if (type(invoice_id) is not int or not isinstance(prior_digest, str)
            or not fullmatch(r"[a-f0-9]{64}", prior_digest)):
        raise ValidationError("Select the exact current Item Invoice candidate for the allocation review.")
    invoice = DispatchInvoice.objects.select_for_update(of=("self",)).filter(pk=invoice_id, dataset_id=context.dataset_id,
        review_status="AWAITING_REVIEW", dispatch_order__status="DISPATCHED", approved_tally_snapshot={}).first()
    candidate = (invoice.audit_events.filter(action=PREPARED).order_by("-pk").values_list("details", flat=True)
                 .first()) if invoice else None
    if (not candidate or candidate["sha256"] != prior_digest or canonical_hash(candidate["snapshot"]) != prior_digest
            or invoice_operation_jobs(invoice).exists()):
        raise ValidationError("The draft or its original operation changed. Refresh the current invoice candidate.")
    snapshot = candidate["snapshot"]
    expected = {"connection_id": connection.pk, "workspace_revision": context.provenance, "source_epoch": scope["epoch"],
                "installation": scope["manual_customer_refresh"]["installation"], "invoice_representation": "INVENTORY",
                "sync_intent": "OPTIONAL", "invoice_tax_mode": "NORMAL_GST", "preparation_only": True}
    grouped = snapshot["grouped_lines"]
    if (any(snapshot.get(key) != value for key, value in expected.items())
            or candidate["evidence"].get("config") != _config_digest(connection)
            or not grouped or any(line["verified_tally_stock_identity"] != snapshot["master_identities"]["stock"]
                                  for line in grouped)):
        raise ValidationError("The qualified Item Invoice setup or one of its stock mappings changed.")
    decision = review(connection, scope, snapshot, data.get("evidence"), reviewer)
    revised = allocated(snapshot, decision)
    digest = canonical_hash(revised)
    if digest != prior_digest:
        DispatchInvoiceAudit.objects.create(invoice=invoice, actor=reviewer, action=PREPARED,
            old_status=invoice.review_status, new_status=invoice.review_status,
            details={**candidate, "snapshot": revised, "sha256": digest, "supersedes": prior_digest})
    return {"invoice": invoice.pk, "sha256": digest, "allocation": revised["stock_allocation"]}


def allocated(snapshot, decision):
    return {**snapshot, "stock_allocation": decision["details"]["allocation"], "stock_allocation_review": decision["id"]}


def _reference(packet, key, company, stock_name, voucher_type, voucher_class, *, optional):
    voucher = _xml(packet, key, "VOUCHER")
    identity = _value(voucher, "GUID")
    if (not master_record_id(identity, company) or not identity.startswith(f"{company}-")
            or _value(voucher, "VOUCHERTYPENAME") != voucher_type or _value(voucher, "CLASSNAME") != voucher_class
            or _value(voucher, "VCHENTRYMODE") != "Item Invoice"
            or _value(voucher, "ISINVOICE") != "Yes" or _value(voucher, "ISOPTIONAL") != optional
            or _value(voucher, "ISCANCELLED") != "No" or _value(voucher, "ISDELETED") != "No"):
        raise ValueError("The allocation witness does not match this company's Item Invoice class and voucher state.")
    lines = [line for tag in ("ALLINVENTORYENTRIES.LIST", "INVENTORYENTRIES.LIST")
             for line in voucher.findall(tag) if len(line)]
    if not lines or len(lines) > 50:
        raise ValueError("Supply a bounded Item Invoice witness for the selected stock item.")
    allocations = []
    for line in lines:
        parts = [part for part in line.findall("BATCHALLOCATIONS.LIST") if len(part)]
        if (_value(line, "STOCKITEMNAME") != stock_name or len(parts) != 1
                or any(not _value(line, key) or _value(line, key) != _value(parts[0], key)
                       for key in ("ACTUALQTY", "BILLEDQTY", "AMOUNT"))):
            raise ValueError("The witness has a different stock item, split allocation or unmatched allocation amount.")
        allocations.append(tuple(_value(parts[0], key) for key in ("GODOWNNAME", "BATCHNAME", "TRACKINGNUMBER")))
    if len(set(allocations)) != 1 or any(not 0 < len(value) <= 120 for value in allocations[0]):
        raise ValueError("The witness must explicitly identify one stock location, batch and tracking value.")
    return identity, allocations[0]


def observed_invoice_layout(stock, evidence, expected):
    """Use the enrolled provider's existing voucher and current godown as layout evidence."""
    from datetime import datetime

    if _value(stock, "ISBATCHWISEON") != "No":
        return None
    witness = _xml(evidence, "item_invoice_example", "VOUCHER")
    company = expected["stock"]["id"].rsplit("-", 1)[0]
    optional = _value(witness, "ISOPTIONAL")
    if optional not in ("Yes", "No"):
        raise ValueError("The source voucher state is unavailable.")
    identity, allocation = _reference(evidence, "item_invoice_example", company, expected["stock"]["name"],
                                      expected["voucher"]["name"], expected["voucher"]["class"], optional=optional)
    day = datetime.strptime(_value(witness, "DATE"), "%Y%m%d").date()
    master_id = int(_value(witness, "MASTERID"))
    if not 0 < master_id < 2**31 or day.isoformat() > expected["date"]:
        raise ValueError("The source voucher date or identity is outside the invoice layout scope.")
    location = _xml(evidence, "example_stock_location", "GODOWN")
    location_id = master_record_id(_value(location, "GUID"), company)
    if not location_id:
        raise ValueError("The source invoice does not identify a company-owned Tally stock location.")
    _identity(location, {"id": location_id, "name": allocation[0]})
    return {
        "allocation": {**dict(zip(("godown", "batch", "tracking"), allocation)), "godown_identity": location_id,
                       "stock_identity": expected["stock"]["id"]},
        "reference": {"reference_voucher_guid": identity, "reference_master_id": master_id,
                      "reference_voucher_date": day.isoformat()},
    }


def verify_allocation(packet, *, company, stock, voucher_type, voucher_class):
    if not isinstance(packet, dict) or packet.keys() != {"optional", "independent", "stock", "location"}:
        raise ValidationError("Supply both allocation witnesses and the independent stock and location masters.")
    try:
        master = _xml(packet, "stock", "STOCKITEM")
        _identity(master, stock)
        if _value(master, "ISBATCHWISEON") != "No" or _value(master, "BASEUNITS") != stock["unit"]:
            raise ValueError("This allocation requires the exact unit on a verified non-batch-managed stock item.")
        native, allocation = _reference(packet, "optional", company, stock["name"], voucher_type, voucher_class,
                                       optional="Yes")
        independent, comparison = _reference(packet, "independent", company, stock["name"], voucher_type, voucher_class,
                                             optional="No")
        location = _xml(packet, "location", "GODOWN")
        location_id = _value(location, "GUID")
        if (native == independent or allocation != comparison or not location_id.startswith(f"{company}-")
                or not master_record_id(location_id, company)):
            raise ValueError("The independent evidence must match the Optional allocation and a company-owned location.")
        _identity(location, {"id": location_id, "name": allocation[0]})
    except (ValueError, ElementTree.ParseError) as error:
        raise ValidationError(str(error)) from None
    return {**dict(zip(("godown", "batch", "tracking"), allocation)), "godown_identity": location_id,
            "stock_identity": stock["id"], "optional_witness": native, "independent_witness": independent}
