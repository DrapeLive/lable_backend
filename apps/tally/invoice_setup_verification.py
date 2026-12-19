"""Read-only verification of a selected Optional GST Item Invoice setup."""

from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation
from hashlib import sha256
from json import dumps
from re import fullmatch
from xml.etree import ElementTree

from django.db.models import Q
from django.utils.dateparse import parse_datetime
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from . import fleet
from .invoicing import applicable_tax_ledgers, group_invoice_items, money
from .master_sync import require_actual, require_actual_database
from .models import TallyCompanyConnection, TallyFleetState, TallyLedger, TallyManagementAudit, TallyVoucherType
from .operating_scope import operational_connections
from .scheduling import WorkBlocked, active_provider_work, active_request_administrator, claimed_work
from .services import installed_gst_item_pilot, installed_optional_runtime, is_valid_gstin, tax_ledger_classification
from .stock_mapping import master_record_id, piece_unit, valid_hsn


REQUEST = "INVOICE_SETUP_CHECK_REQUESTED"
RESULT = "INVOICE_SETUP_CHECK_RESULT"
SLOT = "invoice_setup_check"
ACTIONS = {"claim_invoice_setup_check", "report_invoice_setup_check"}
MAX_AGE = timedelta(minutes=5)
PREPARED = "TALLY_SHIPMENT_PREPARED"
SHIPMENT_EVIDENCE = "SHIPMENT_PREPARATION_EVIDENCE"
EXECUTION_REQUIRED = "installed_invoice_execution_authorization_required"
EXECUTION_HOLD = "This invoice is ready for review. Optional sending is still on hold for this Tally company setup."
ITEM_TAX_SPLIT = ("cgst_rate", "sgst_rate", "igst_rate")


class CustomerLedgerConflict(ValueError):
    pass


def shipment_execution_message(snapshot):
    rule = (snapshot.get("sales_rule") or {}).get("name") or "This invoice setup"
    if snapshot.get("bill_wise") is True and snapshot.get("bill_allocation_policy") != "TALLY":
        allocation = (" Verify the Tally stock location and batch for this item and voucher class."
                      if snapshot.get("invoice_representation") == "INVENTORY" and not snapshot.get("stock_allocation") else "")
        return (f"{rule} needs company-level approval for bill-wise Optional Sales.{allocation} "
                "The invoice already includes a bill reference for the full amount.")
    if allocation := snapshot.get("stock_allocation"):
        return (f"Stock location {allocation['godown']} and batch {allocation['batch']} are verified. "
                "Optional sending is still on hold for this Tally company setup.")
    if snapshot.get("invoice_representation") == "INVENTORY" and not snapshot.get("installed_gst_item_invoice"):
        return ("This Optional invoice is ready for review. Before sending, verify the Tally stock location "
                "and batch for this item and confirm the effect on Tally stock.")
    return EXECUTION_HOLD


def stored_shipment_preparation(invoice):
    from .services import canonical_hash

    event = invoice.audit_events.filter(action=PREPARED).order_by("-pk").values_list("details", flat=True).first()
    if event and canonical_hash(event["snapshot"]) == event["sha256"]:
        return event["snapshot"]
    return {}


def revise_shipment_tax_split(connection, scope, proof, prior_digest, reviewer):
    from django.db import transaction

    from apps.orders.models import DispatchInvoice, DispatchInvoiceAudit
    from .models import TallyInvoiceSyncJob
    from .services import canonical_hash

    if not isinstance(prior_digest, str) or not fullmatch(r"[a-f0-9]{64}", prior_digest):
        raise ValidationError("Use the exact current shipment approval candidate.")
    with transaction.atomic():
        invoice = DispatchInvoice.objects.select_for_update().filter(
            dispatch_order_id=proof["order"], dataset_id=connection.dataset_id, review_status="AWAITING_REVIEW",
        ).first()
        previous = stored_shipment_preparation(invoice) if invoice else {}
        evidence = (invoice.audit_events.filter(action=PREPARED).order_by("-pk")
                    .values_list("details__evidence", flat=True).first()) if previous else {}
        if (not previous or invoice.approved_tally_snapshot or canonical_hash(previous) != prior_digest
                or any(evidence.get(key) != proof[key] for key in ("config", "party_fingerprint"))
                or any(previous.get(key) != expected for key, expected in {
                    "connection_id": connection.pk, "workspace_revision": scope["workspace_revision"],
                    "source_epoch": scope["epoch"], "installation": scope["manual_customer_refresh"]["installation"],
                    "invoice_date": proof["verified"]["date"], "master_identities": proof["master_identities"],
                }.items()) or TallyInvoiceSyncJob.objects.filter(order_id=proof["order"]).exists()):
            raise ValidationError("The invoice candidate, source or workspace changed, or an execution job already exists.")
        verified = proof["verified"]
        if (any(line.get(key) != verified[key] for line in previous["grouped_lines"] for key in ("hsn", "unit"))
                or any(Decimal(line["gst_rate"]) != Decimal(verified["gst_rate"])
                       for line in previous["grouped_lines"])
                or any(line[field] is not None for line in previous["grouped_lines"] for field in ITEM_TAX_SPLIT)
                or sorted(previous["tax_allocations"], key=lambda row: row["ledger"]) != sorted(
                    ({"ledger": tax["ledger"], "rate": tax["rate"], "amount": str(money(
                        invoice.subtotal * Decimal(tax["rate"]) / 100))}
                     for tax in applicable_tax_ledgers(previous["accounting_config"], previous["supplier_state_code"],
                                                      previous["place_of_supply_code"], previous["gst_treatment"])),
                    key=lambda row: row["ledger"])):
            raise ValidationError("The verified tax split would change previously reviewed accounting details.")
        split = {field: verified[field] for field in ITEM_TAX_SPLIT}
        items = [{**row, **split} for row in previous["items"]]
        snapshot = {**previous, "items": items, "grouped_lines": group_invoice_items(items)}
        DispatchInvoiceAudit.objects.create(invoice=invoice, actor=reviewer, action=PREPARED,
            new_status=invoice.review_status, details={"sha256": canonical_hash(snapshot), "snapshot": snapshot,
                "supersedes": prior_digest, "evidence": proof, "reviewer_decision": scope["onboarding_decision"]})


def _preparation_only():
    from django.conf import settings

    return not any(getattr(settings, flag, False) for flag in (
        "TALLY_OUTBOUND_WRITES_ENABLED", "TALLY_INVOICE_WRITES_ENABLED", "TALLY_LEDGER_WRITES_ENABLED",
        "TALLY_TEST_IMPORT_ENABLED", "TALLY_OPTIONAL_VOUCHER_ENABLED",
    ))


def _party_fingerprint(customer, gst_facts):
    from .services import canonical_hash

    return canonical_hash([customer.pk, customer.tally_ledger_id, customer.gst, customer.gst_registration_type,
                           customer.state, customer.country, *gst_facts])


def _current_party(order, expected):
    from .gst import validate_customer_gst

    *facts, errors = validate_customer_gst(order.customer)
    return not errors and _party_fingerprint(order.customer, facts) == expected.get("party_fingerprint")


def available(context):
    connection = operational_connections(context.brand_id, context=context).first()
    return bool(connection and verification_runtime(connection))


def verification_runtime(connection):
    from .invoice_class_qualification import approved_runtime
    from .company_onboarding import active_scope, enabled
    from .master_sync import ACTUAL_SETUP

    if _preparation_only() and connection.sales_rules is not None and enabled():
        scope = active_scope(connection)
        if scope and scope["profile"] == ACTUAL_SETUP:
            return scope["manual_customer_refresh"]
    return installed_optional_runtime(connection) or (_preparation_only() and approved_runtime(connection))


def _config_digest(connection):
    return sha256(dumps(connection.accounting_config or {}, sort_keys=True).encode()).hexdigest()


def review_config_matches(connection, digest):
    if _config_digest(connection) == digest:
        return True

    def review_settings(config):
        values = {key: value for key, value in config.items() if key != "tally_stock_deduction_allowed"}
        if "tax_ledgers" in values:
            values["tax_ledgers"] = [{**tax, "rate": Decimal(str(tax["rate"]))} for tax in values["tax_ledgers"]]
        return values

    configurations = TallyManagementAudit.objects.filter(connection=connection, company_id=connection.company_id,
        action="ACCOUNTING_CONFIG_UPDATED").order_by("-pk").values_list("details", flat=True)
    for saved in configurations:
        if sha256(dumps(saved, sort_keys=True).encode()).hexdigest() == digest:
            try:
                return review_settings(saved) == review_settings(connection.accounting_config or {})
            except (InvalidOperation, KeyError, TypeError):
                return False
    return False


def seal_shipment_preparation(connection, scope, data):
    """An independent reviewer may approve evidence for one shipped test order, without execution authority."""
    from apps.business.datasets import operating_context
    from apps.orders.models import Order
    from .dispatch_readiness import customer_association_ready, _partial_dispatch_checkpoints
    from .gst import validate_customer_gst
    from .master_sync import ACTUAL_SETUP
    from .models import TallyGstRegistration
    from .services import canonical_hash, sales_ledger_classification

    context = operating_context(connection.company_id)
    keys = {"order", "observed_at", "voucher_class", "evidence", "party",
            "sales_tax_sources", "prior_optional_sha256", "runtime_evidence_sha256"}
    if (not _preparation_only() or scope["profile"] != ACTUAL_SETUP or context.dataset_id != connection.dataset_id
            or not isinstance(data, dict) or data.keys() != keys or type(data["order"]) is not int
            or not isinstance(data["voucher_class"], str) or not 0 < len(data["voucher_class"]) <= 100
            or any(not fullmatch(r"[a-f0-9]{64}", str(data[key]))
                   for key in ("prior_optional_sha256", "runtime_evidence_sha256"))):
        raise ValidationError("Supply scoped read-only evidence for one shipped Optional invoice in the active test workspace.")
    try:
        observed = parse_datetime(str(data["observed_at"]))
    except ValueError:
        observed = None
    now = timezone.now()
    if not observed or timezone.is_naive(observed) or not now - MAX_AGE <= observed <= now:
        raise ValidationError("The installed Tally evidence must come from a fresh read.")
    order = Order.objects.filter(pk=data["order"], dataset_id=context.dataset_id,
                                 status="DISPATCHED").select_related("customer__tally_ledger__parent_group").first()
    config = connection.accounting_config or {}
    checkpoints = _partial_dispatch_checkpoints(connection, context,
        components=("ledger_groups", "ledgers", "stock_masters", "units", "voucher_types", "gst_registrations"),
        scope={**scope, "workspace_revision": context.provenance})
    if (not order or not customer_association_ready(order.customer, connection)
            or len(checkpoints) != 6 or any(row.source["epoch"] != scope["epoch"] for row in checkpoints.values())
            or (config.get("invoice_representation"), config.get("invoice_tax_mode"), config.get("sync_intent"),
                config.get("invoice_approval_policy"), config.get("optional_voucher_enabled"))
            != ("INVENTORY", "NORMAL_GST", "OPTIONAL", "MANUAL", True) or connection.auto_invoice_sync_enabled):
        raise ValidationError("Refresh the shipped order, imported invoice masters and Manual Optional setup.")

    def present(component, identity):
        checkpoint = checkpoints[component]
        return identity and identity.replace("-", "") in checkpoint.evidence["usable"]

    stock = config.get("invoice_stock_catalog_id")
    voucher = TallyVoucherType.objects.filter(connection=connection, pk=config.get("voucher_type_id")).first()
    sales = TallyLedger.objects.filter(connection=connection, pk=config.get("sales_ledger_id")).select_related("parent_group").first()
    supplier = TallyGstRegistration.objects.filter(connection=connection, pk=config.get("gst_registration_id"),
        is_active=True, verified_at__isnull=False, effective_from__lte=timezone.localdate()).first()
    place, code, supply, treatment, errors = validate_customer_gst(order.customer)
    party = order.customer.tally_ledger
    if (not present("stock_masters", stock) or not voucher or voucher.pk != config.get("optional_voucher_type_id")
            or voucher.is_inventory_voucher is False or not present("voucher_types", voucher.external_id)
            or not sales or not sales.parent_group_id or sales_ledger_classification(sales) != "eligible"
            or not present("ledgers", sales.external_id) or not present("ledgers", party.external_id)
            or not supplier or not present("gst_registrations", supplier.external_id) or not is_valid_gstin(supplier.gstin)
            or supplier.registration_type.casefold() != "regular" or supplier.state != place
            or supplier.gstin != config.get("supplier_gstin") or supplier.gstin[:2] != config.get("supplier_state_code")
            or errors or not place or code != supplier.gstin[:2] or supply != "DOMESTIC" or treatment != "TAXABLE"):
        raise ValidationError("The selected item, voucher, ledgers or dated intrastate GST registration is unverified.")
    taxes = []
    for row in applicable_tax_ledgers(config, supplier.gstin[:2], code, treatment):
        ledger = TallyLedger.objects.filter(connection=connection, pk=row["ledger_id"]).select_related("parent_group").first()
        if (not ledger or not ledger.parent_group_id or not tax_ledger_classification(ledger)
                or not present("ledgers", ledger.external_id) or row["ledger"] != ledger.name):
            raise ValidationError("Verify the imported GST ledger for this voucher class.")
        taxes.append({"ledger": ledger.external_id, "name": ledger.name, "parent": ledger.parent_group.name,
                      "kind": row["kind"], "rate": row["rate"]})
    if len(taxes) != 2 or {row["kind"] for row in taxes} != {"CGST", "SGST"}:
        raise ValidationError("The verified intrastate invoice requires one CGST and one SGST ledger.")
    record = checkpoints["stock_masters"].evidence["records"].get(stock, {})
    if not record or record["unit"] != config.get("unit"):
        raise ValidationError("The saved item unit does not match the imported item.")
    expected = {"date": timezone.localdate().isoformat(), "stock": {"id": stock, **record},
        "voucher": {"id": voucher.external_id, "name": voucher.name, "class": data["voucher_class"]},
        "sales": {"id": sales.external_id, "name": sales.name, "parent": sales.parent_group.name}, "taxes": taxes}
    try:
        verified = verify_evidence(expected, data["evidence"])
        _verify_shipment_tax_sources(data, sales)
        actual_party = _xml(data, "party", "LEDGER")
        _identity(actual_party, {"id": party.external_id, "name": party.name})
        if _value(actual_party, "ISBILLWISEON") != "No" or not is_valid_gstin(order.customer.gst):
            raise ValueError("The customer’s GSTIN or bill-wise status does not match this shipment approval.")
        _verify_domestic_party_registration(actual_party, order.customer.gst, place, timezone.localdate())
    except (ValueError, InvalidOperation, ElementTree.ParseError) as error:
        raise ValidationError(str(error)) from None
    return {"order": order.pk, "selection": [sales.pk, voucher.pk, data["voucher_class"]],
        "stock_identity": stock, "verified": verified, "observed_at": observed.isoformat(),
        "config": _config_digest(connection), "checkpoints": {key: row.digest for key, row in checkpoints.items()},
        "party_fingerprint": _party_fingerprint(order.customer, (place, code, supply, treatment)),
        "master_identities": {"customer": party.external_id, "stock": stock, "sales": sales.external_id,
                              "voucher_type": voucher.external_id, "registration": supplier.external_id,
                              "tax_ledgers": {row["kind"]: row["ledger"] for row in taxes}},
        "bill_wise": False, "party_sha256": canonical_hash(data["party"]),
        "prior_optional_sha256": data["prior_optional_sha256"],
        "runtime_evidence_sha256": data["runtime_evidence_sha256"],
        "sales_tax_sources_sha256": canonical_hash(data["sales_tax_sources"])}


def _verify_shipment_tax_sources(data, sales):
    sources = _xml(data, "sales_tax_sources", "SOURCES")
    ledger, group = sources.find("LEDGER"), sources.find("GROUP")
    if len(sources) != 2 or ledger is None or group is None:
        raise ValueError("The exact Sales ledger and group GST sources are required.")
    _identity(ledger, {"id": sales.external_id, "name": sales.name})
    _identity(group, {"id": sales.parent_group.external_id, "name": sales.parent_group.name})
    if _value(ledger, "PARENT") != sales.parent_group.name or _value(group, "PARENT") != "Primary":
        raise ValueError("The Sales ledger hierarchy needs accounting review.")
    for row in (ledger, group):
        for history, field in (("GSTDETAILS.LIST", "SRCOFGSTDETAILS"), ("HSNDETAILS.LIST", "SRCOFHSNDETAILS")):
            if _value(_active(row, history, timezone.localdate()), field) != "As per Company/Group":
                raise ValueError("The Sales ledger hierarchy defines a competing GST or HSN rule.")


def shipment_preparation_snapshot(order, context, shipment, subtotal, selection, *, lock=False, allow_saved_setup=False):
    """Build from the exact shipment approval without creating an invoice or granting sending authority."""
    from apps.orders.models import DispatchInvoice
    from .company_onboarding import active_scope, enabled
    from .dispatch_readiness import customer_association_ready, _partial_dispatch_checkpoints
    from .gst import validate_customer_gst
    from .models import TallyInvoiceSyncJob
    from .services import _outbound_invoice_snapshot

    if not enabled() or not _preparation_only():
        return None
    connections = operational_connections(context.brand_id, context=context)
    connection = (connections.select_for_update(of=("self",)) if lock else connections).first()
    scope = active_scope(connection) if connection else None
    if not scope:
        return None
    proof = TallyManagementAudit.objects.filter(company_id=context.brand_id, connection=connection,
        action=SHIPMENT_EVIDENCE, details__onboarding=scope["onboarding_decision"], details__proof__order=order.pk,
        details__proof__selection=list(selection)).order_by("-pk").values_list("details__proof", flat=True).first()
    automatic = _reusable_shipment_proof(order, context, connection, selection, lock=lock,
                                          allow_saved_setup=allow_saved_setup)
    if automatic:
        proof = automatic
    if not proof:
        return None
    checked_at = parse_datetime(proof["observed_at"])
    checkpoints = _partial_dispatch_checkpoints(connection, context, components=tuple(proof["checkpoints"]))
    place, code, supply, treatment, errors = validate_customer_gst(order.customer)
    if (scope["workspace_revision"] != context.provenance or proof["config"] != _config_digest(connection)
            or not checked_at or checked_at > timezone.now()
            or (not automatic and checked_at < timezone.now() - MAX_AGE)
            or proof["verified"]["date"] != timezone.localdate().isoformat()
            or any(field not in proof["verified"] for field in ITEM_TAX_SPLIT)
            or proof["checkpoints"] != {key: row.digest for key, row in checkpoints.items()}
            or errors or not customer_association_ready(order.customer, connection)
            or _party_fingerprint(order.customer, (place, code, supply, treatment)) != proof["party_fingerprint"]
            or TallyInvoiceSyncJob.objects.filter(order_id=order.pk, invoice__isnull=True).exists()):
        raise WorkBlocked("The approved shipment evidence changed or expired. Verify this invoice setup again.")
    verified = proof["verified"]
    lines = [{**row, "stock_mapping_status": "VERIFIED", "verified_tally_stock_identity": proof["stock_identity"],
              "tally_stock_item_name": verified["item"], "stock_item_description": verified["item"],
              "hsn": verified["hsn"], "unit": verified["unit"], "gst_rate": verified["gst_rate"],
              **{field: verified[field] for field in ITEM_TAX_SPLIT},
              "cess_rate": verified["cess_rate"], "state_cess_rate": verified["state_cess_rate"]} for row in shipment]
    draft = DispatchInvoice(dispatch_order=order, original_order=order, customer=order.customer,
        dispatched_at=order.dispatched_at or timezone.now(), subtotal=subtotal, total=subtotal, discount=Decimal(0), place_of_supply=place,
        place_of_supply_code=code, supply_classification=supply, gst_treatment=treatment)
    snapshot = _outbound_invoice_snapshot(draft, connection, order.customer.tally_ledger, mapped_items=lines,
                                          voucher_class=selection[2], config_override=proof.get("rule_config"))
    if proof.get("sales_rule"):
        snapshot["sales_rule"] = proof["sales_rule"]
    if (sorted(row["ledger"] for row in snapshot["tax_allocations"]) != verified["tax_ledgers"]
            or any(row.get("invoice_blocking") for row in snapshot["rule_diagnostics"])):
        raise ValidationError("The generated application invoice differs from the verified GST allocation.")
    if any(row["round_limit"] and Decimal(snapshot["total"]) % Decimal(row["round_limit"])
           for row in verified.get("adjustments", [])):
        raise ValidationError("This shipment total requires a Tally round-off allocation that has not been qualified.")
    snapshot["invoice_date"] = verified["date"]
    return snapshot, scope, proof


def _reusable_shipment_proof(order, context, connection, selection, *, lock, allow_saved_setup=False):
    if not verification_runtime(connection):
        return None
    try:
        expected = _expectations(order, connection, context, *selection)
        state, owner, _, _ = _entry(connection)
        outcome = _latest_result(order, context, state, owner, expected, lock=lock, for_preparation=True)
        if allow_saved_setup and expected.get("sales_rule") and (not outcome or outcome["status"] != "VERIFIED"):
            outcome = _saved_shipment_setup(state, owner, expected)
    except (PermissionDenied, ValidationError, WorkBlocked):
        return None
    if not (expected.get("decision") or expected.get("sales_rule")) or not outcome or outcome["status"] != "VERIFIED":
        return None
    return {
        "observed_at": outcome["checked_at"], "config": expected["config"],
        "party_fingerprint": expected["party_fingerprint"], "stock_identity": expected["stock"]["id"],
        "checkpoints": expected["checkpoints"], "verified": outcome,
        "master_identities": {"customer": expected["party"]["id"], "stock": expected["stock"]["id"],
                              "sales": expected["sales"]["id"], "voucher_type": expected["voucher"]["id"],
                              "registration": expected["supplier"]["id"],
                              "tax_ledgers": {row["kind"]: row["ledger"] for row in expected["taxes"]}},
        "class_review": expected.get("decision"), "verification_request": outcome["request"],
        **{key: expected[key] for key in ("sales_rule", "rule_config") if key in expected},
    }


def _saved_shipment_setup(state, owner, expected):
    """Reuse verified rates and layout facts for drafting under the current Sales rule."""
    from .ledger_outstandings import bill_tracking_mode

    ignored = {"order", "party", "party_fingerprint", "date", "checkpoints", "stock_allocation", "allocation_review"}
    facts = {key: value for key, value in expected.items() if key not in ignored}
    # The current party and relevant ledger masters were validated by _expectations.
    checkpoints = {key: value for key, value in expected["checkpoints"].items() if key != "ledgers"}
    requests = TallyManagementAudit.objects.filter(connection_id=state.connection_id, action=REQUEST,
        details__scope=fleet.public_scope(state), details__installation=owner,
        details__expected__contains={**facts, "checkpoints": checkpoints}, details__expected__date__lte=expected["date"])
    request_ids = list(requests.values_list("pk", flat=True))
    outcome = TallyManagementAudit.objects.filter(connection_id=state.connection_id, action=RESULT,
        details__request__in=request_ids, details__result__status__in=("VERIFIED", "FAILED"),
    ).filter(Q(details__result__issue__isnull=True) | ~Q(details__result__issue="CUSTOMER_LEDGER")).order_by("-pk").first()
    fields = ("checked_at", "item", "unit", "hsn", "gst_rate", *ITEM_TAX_SPLIT,
              "cess_rate", "state_cess_rate", "tax_ledgers", "adjustments")
    if (not outcome or (verified := outcome.details["result"])["status"] != "VERIFIED"
            or any(key not in verified for key in fields)
            or Decimal(verified["gst_rate"]) != Decimal(expected["sales_rule"]["rate"])):
        return None
    tracking = bill_tracking_mode(state.connection_id, expected["revision"], expected["party"]["id"])
    return {**{key: verified[key] for key in fields}, "status": "VERIFIED", "request": outcome.details["request"],
            "date": expected["date"], "saved_setup": True,
            "bill_wise": {"BILL_WISE": True, "NON_BILL_WISE": False}.get(tracking)}


def prepared_shipment(order, context, shipment, subtotal, selection, prepared=None, *, preparation_digest=None):
    """Generate a reviewable application invoice while leaving all sending gates in force."""
    from apps.orders.models import DispatchInvoiceAudit
    from .invoice_stock_allocation import allocated, current
    from .services import canonical_hash, create_dispatch_invoice, new_optional_invoice_reference

    if prepared is None:
        prepared = shipment_preparation_snapshot(order, context, shipment, subtotal, selection, lock=True)
    if not prepared:
        return None
    snapshot, scope, proof = prepared
    invoice = create_dispatch_invoice(order, order.dispatched_at, {row["order_item_id"]: row["quantity"] for row in shipment},
        quantities_in_pieces=shipment[0].get("quantity_is_pieces") is True, preparation_digest=preparation_digest)
    invoice.tax, invoice.total = snapshot["tax"], snapshot["total"]
    invoice.place_of_supply, invoice.place_of_supply_code = snapshot["place_of_supply"], snapshot["place_of_supply_code"]
    invoice.gst_registration_type = order.customer.gst_registration_type
    invoice.supply_classification, invoice.gst_treatment, invoice.intra_state = (
        snapshot["supply_classification"], snapshot["gst_treatment"],
        snapshot["place_of_supply_code"] == snapshot["supplier_state_code"],
    )
    invoice.save(update_fields=["tax", "total", "gst_registration_type", "place_of_supply",
                                "place_of_supply_code", "supply_classification", "gst_treatment", "intra_state"])
    snapshot.update(invoice_id=invoice.pk, invoice_number=invoice.invoice_number,
        original_order_id=invoice.original_order_id, company_id=context.brand_id,
        dataset_id=context.dataset_id, workspace=context.event_scope, workspace_revision=context.provenance,
        source_epoch=scope["epoch"], installation=scope["manual_customer_refresh"]["installation"],
        external_reference=new_optional_invoice_reference(), idempotency_key=f"dispatch-invoice:{invoice.pk}",
        bill_wise=proof["verified"].get("bill_wise", False), preparation_only=True, numbering="TALLY_AUTOMATIC",
        master_identities=proof["master_identities"], runtime_directory=scope["data_directory"],
        provider_release=scope["provider_version"], expected_stock_effect="NONE_PENDING_INSTALLED_CONFIRMATION",
        operation="OPTIONAL_SALES", bill_allocation_policy="TALLY")
    snapshot["bill_allocations"] = new_bill_allocations(snapshot)
    connection = TallyCompanyConnection.objects.get(pk=snapshot["connection_id"], dataset_id=context.dataset_id)
    if decision := current(connection, scope, snapshot["master_identities"], selection[2]):
        snapshot = allocated(snapshot, decision)
    digest = canonical_hash(snapshot)
    DispatchInvoiceAudit.objects.create(invoice=invoice, action=PREPARED, new_status=invoice.review_status,
        details={"sha256": digest, "snapshot": snapshot, "evidence": proof,
                 "reviewer_decision": proof.get("class_review", scope["onboarding_decision"])})
    return invoice


def new_bill_allocations(snapshot):
    if snapshot.get("bill_allocation_policy") == "TALLY" or snapshot.get("bill_wise") is not True:
        return []
    return [{"name": snapshot["invoice_number"], "type": "New Ref",
             "amount": format(-Decimal(snapshot["total"]), ".2f")}]


def _entry(connection):
    from .company_onboarding import enabled

    runtime = verification_runtime(connection)
    state = fleet.state_for(connection) if runtime else None
    if not state or not fleet.current_credential(state):
        raise WorkBlocked("Pair the Windows connector before verifying the invoice setup.")
    owner = runtime["installation"]
    entry = state.installations.get(owner, {})
    durable_enrollment = enabled() and entry.get("protocol") == fleet.PROTOCOL and bool(entry.get("secret"))
    if not (entry.get("paired") or durable_enrollment) or entry.get("revoked"):
        raise WorkBlocked("The approved Windows connector is unavailable.")
    return state, owner, entry, runtime


def _durable_expectations(order, connection, context, scope, selection, *, legacy=False, voucher_date=None):
    from .dispatch_readiness import (customer_association_ready, _checkpoint_ledger_observed_at,
                                    _partial_dispatch_checkpoints, _observed_dispatch_vouchers, _voucher_observed_at)
    from .gst import normalize_gst_registration_type, validate_customer_gst
    from .invoice_class_qualification import current
    from .invoice_stock_allocation import current as current_allocation
    from .models import TallyGstRegistration

    if not _preparation_only():
        raise PermissionDenied("The reusable class review authorizes preparation only.")
    from .sales_rules import resolve, scoped_config, selection as rule_selection

    day = voucher_date or timezone.localdate()
    rule = None if legacy else resolve(connection, order.customer, day, context=context)
    if rule and selection != rule_selection(rule):
        raise ValidationError("Use the Sales rule selected for the customer’s place of supply and GST treatment.")
    rule_config = scoped_config(connection, rule) if rule else None
    try:
        facts = (current(connection, context, scope, selection, config_override=rule_config)
                 or current(connection, context, scope, selection)) if rule else current(connection, context, scope, selection)
    except ValidationError:
        if not rule:
            raise
        facts = None
    checkpoints = _partial_dispatch_checkpoints(connection, context,
        components=("ledger_groups", "ledgers", "stock_masters", "units", "voucher_types", "gst_registrations"), scope=scope)
    if rule:
        config = rule_config
        if (not selection[2] or config.get("invoice_representation") != "INVENTORY"
                or config.get("invoice_tax_mode") != "NORMAL_GST" or not rule["taxes"]):
            raise ValidationError("This invoice format or GST treatment needs a verified preparation contract before use.")
        sales = TallyLedger.objects.select_related("parent_group").get(pk=selection[0], connection=connection)
        voucher = TallyVoucherType.objects.get(pk=selection[1], connection=connection)
        catalog = _observed_dispatch_vouchers(connection, context, checkpoints=checkpoints)
        allocation = catalog.get(voucher.external_id, {}).get("allocations", {}).get(selection[2])
        ledger_ids = [tax["ledger_id"] for tax in config["tax_ledgers"]]
        taxes = TallyLedger.objects.filter(pk__in=ledger_ids, connection=connection).select_related("parent_group").in_bulk()
        if (not allocation or allocation["sales_ledger"] != sales.name
                or sorted(allocation["tax_ledgers"]) != sorted(tax["ledger"] for tax in config["tax_ledgers"])
                or not _voucher_observed_at(voucher, connection, None, checkpoints)
                or not _checkpoint_ledger_observed_at(sales, connection, checkpoints)
                or len(taxes) != len(ledger_ids)
                or any(not _checkpoint_ledger_observed_at(ledger, connection, checkpoints) for ledger in taxes.values())):
            raise ValidationError("Sync the Sales and GST masters and check the selected voucher class in Invoice Setup.")
        observed_taxes = [{"ledger": taxes[tax["ledger_id"]].external_id, "name": tax["ledger"],
                           "parent": taxes[tax["ledger_id"]].parent_group.name, "kind": tax["kind"], "rate": str(tax["rate"])}
                          for tax in sorted(config["tax_ledgers"], key=lambda item: item["kind"])]
        if not facts or any({**old, "rate": Decimal(old["rate"])} != {**new, "rate": Decimal(new["rate"])}
                            for old, new in zip(facts["taxes"], observed_taxes)) or len(facts["taxes"]) != len(observed_taxes):
            facts = {"decision": 0, "selection": list(selection), "config": _config_digest(connection),
                     "voucher": {"id": voucher.external_id, "name": voucher.name, "class": selection[2]},
                     "sales": {"id": sales.external_id, "name": sales.name, "parent": sales.parent_group.name},
                     "group": {"id": sales.parent_group.external_id, "name": sales.parent_group.name},
                     "taxes": observed_taxes}
        facts.update(sales_rule=rule, rule_config=config, discover_item_invoice=True)
    else:
        if not facts:
            raise ValidationError("The current voucher class and accounting configuration need independent qualification.")
        config = connection.accounting_config or {}

    def record(component, identity):
        if not identity or not (checkpoint := checkpoints.get(component)):
            return None
        if identity.replace("-", "") in checkpoint.evidence["usable"]:
            return checkpoint.evidence["records"].get(identity)

    stock = master_record_id(config.get("invoice_stock_catalog_id"), connection.dataset_observed_guid)
    item = record("stock_masters", stock)
    if (not item or item.get("unit") != config.get("unit") or not piece_unit(item["unit"])
            or not any(unit.get("name") == item["unit"] and record("units", key)
                       for key, unit in (checkpoints["units"].evidence["records"].items() if "units" in checkpoints else ()))):
        raise ValidationError("Verify the exact configured stock item and piece unit in Invoice Setup.")
    supplier = TallyGstRegistration.objects.filter(connection=connection, pk=config.get("gst_registration_id"),
        is_active=True, verified_at__isnull=False, effective_from__lte=day).first()
    if (not supplier or not record("gst_registrations", supplier.external_id) or not is_valid_gstin(supplier.gstin)
            or supplier.registration_type.casefold() != "regular" or supplier.gstin != config.get("supplier_gstin")
            or supplier.gstin[:2] != config.get("supplier_state_code")):
        raise ValidationError("Verify the configured supplier GST registration for the invoice date.")
    customer = order.customer
    party = customer.tally_ledger
    place, code, supply, treatment, errors = validate_customer_gst(customer)
    registration_type = normalize_gst_registration_type(customer.gst_registration_type)
    if (errors or not customer_association_ready(customer, connection)
            or not _checkpoint_ledger_observed_at(party, connection, checkpoints)
            or not place or not code or supply != "DOMESTIC"
            or (treatment == "TAXABLE" and (not is_valid_gstin(customer.gst) or code != customer.gst[:2]))
            or (treatment == "UNREGISTERED" and (registration_type != "UNREGISTERED" or bool(customer.gst)))
            or treatment not in {"TAXABLE", "UNREGISTERED"}
            or {row["kind"] for row in facts["taxes"]} != ({"CGST", "SGST"} if code == supplier.gstin[:2] else {"IGST"})):
        raise ValidationError("Select a verified customer ledger and the GST class for the customer’s place of supply.")
    allocation = current_allocation(connection, scope, {"stock": stock, "voucher_type": facts["voucher"]["id"]}, selection[2])
    return {**facts, "order": order.pk, "epoch": scope["epoch"], "revision": context.provenance,
        **({"stock_allocation": allocation["details"]["allocation"], "allocation_review": allocation["id"]} if allocation else {}),
        "date": day.isoformat(), "stock": {"id": stock, "name": item["name"], "unit": item["unit"]},
        "checkpoints": {key: row.digest for key, row in checkpoints.items()},
        "party_fingerprint": _party_fingerprint(customer, (place, code, supply, treatment)),
        "party": {"id": party.external_id, "name": party.name, "parent": party.parent_group.name,
                  "gstin": customer.gst, "state": place,
                  **({"registration_type": "Unregistered"} if treatment == "UNREGISTERED" else {})},
        "supplier": {"id": supplier.external_id, "name": supplier.name, "gstin": supplier.gstin,
                     "state": supplier.state, "effective_from": supplier.effective_from.isoformat()},
    }


def _expectations(order, connection, context, sales_id, voucher_id, class_name, *, legacy=False, voucher_date=None):
    from .company_onboarding import active_scope, enabled
    from .dispatch_readiness import _approved_voucher_classes, _partial_dispatch_checkpoints
    from .gst import validate_customer_gst
    from .services import resolve_supplier_registration, sales_ledger_classification

    if enabled():
        scope = active_scope(connection)
        if not scope:
            raise PermissionDenied("Confirm the active approved Tally company.")
        return _durable_expectations(order, connection, context, scope, (sales_id, voucher_id, class_name),
                                     legacy=legacy, voucher_date=voucher_date)
    baseline = require_actual_database()
    config = connection.accounting_config or {}
    checkpoints = _partial_dispatch_checkpoints(connection, context)
    stock = master_record_id(config.get("invoice_stock_catalog_id"), connection.dataset_observed_guid)
    checkpoint = checkpoints.get("stock_masters")
    record = checkpoint.evidence["records"].get(stock) if checkpoint and stock else None
    if ((config.get("invoice_representation"), config.get("invoice_tax_mode")) != ("INVENTORY", "NORMAL_GST")
            or not record or stock.replace("-", "") not in checkpoint.evidence["usable"]):
        raise ValidationError("Select an imported Tally stock item and Item Invoice in Invoice Setup.")
    voucher = TallyVoucherType.objects.filter(connection=connection, pk=voucher_id).first()
    sales = TallyLedger.objects.filter(connection=connection, pk=sales_id).select_related("parent_group").first()
    if not voucher or not sales or not sales.parent_group_id or sales_ledger_classification(sales) != "eligible":
        raise ValidationError("Select an imported Sales voucher type and Sales ledger.")
    classes = [row for row in _approved_voucher_classes(context, voucher)
               if (row["name"], row["sales_ledger"]) == (class_name, sales.name)]
    if len(classes) != 1:
        raise ValidationError("Select a GST class with an approved Sales ledger for this voucher type.")
    approved = baseline.get("invoice_setup_reference") or {}
    references = [row for row in approved.get("vouchers", [])
                  if (row["voucher"], row["sales_ledger"], row["voucher_class"])
                  == (voucher.external_id, sales.external_id, class_name)]
    if (len(references) != 1 or approved.get("epoch") != baseline["epoch"]
            or approved.get("company_guid") != baseline["company_guid"]):
        raise ValidationError("This voucher class has no qualified GST ledger allocation for this company.")
    taxes = []
    for row in references[0]["taxes"]:
        candidates = list(TallyLedger.objects.filter(
            connection=connection, external_id=row["ledger"],
        ).select_related("parent_group")[:2])
        if len(candidates) != 1 or not candidates[0].parent_group_id or not tax_ledger_classification(candidates[0]):
            raise ValidationError("A GST ledger required by this voucher class is unavailable.")
        ledger = candidates[0]
        taxes.append({**row, "name": ledger.name, "parent": ledger.parent_group.name})
    if sorted(row["name"] for row in taxes) != classes[0]["tax_ledgers"]:
        raise ValidationError("The verified class and imported GST ledgers differ.")
    place, code, supply, treatment, errors = validate_customer_gst(order.customer)
    supplier = resolve_supplier_registration(connection, config)["state_code"]
    if (errors or not code or not supplier or supply != "DOMESTIC" or treatment != "TAXABLE"
            or {row["kind"] for row in taxes} != ({"CGST", "SGST"} if code == supplier else {"IGST"})):
        raise ValidationError("Select the GST class that matches this customer's place of supply and GST registration.")
    return {
        "order": order.pk, "epoch": baseline["epoch"], "revision": context.provenance,
        "date": timezone.localdate().isoformat(), "stock": {"id": stock, "name": record["name"], "unit": record["unit"]},
        "voucher": {"id": voucher.external_id, "name": voucher.name, "class": class_name},
        "sales": {"id": sales.external_id, "name": sales.name, "parent": sales.parent_group.name},
        "taxes": taxes, "config": _config_digest(connection),
        "party_fingerprint": _party_fingerprint(order.customer, (place, code, supply, treatment)),
    }


def refresh_status(order, context, connection, selection, *, online):
    """Describe the existing live check without admitting provider work."""
    if not verification_runtime(connection):
        return {"status": "UNSUPPORTED", "message": (
            "This company has no qualified automatic GST class check. Select a verified setup or contact support."
        )}
    try:
        _expectations(order, connection, context, *selection)
        _entry(connection)
        fleet.prevent_new(connection)
    except PermissionDenied:
        return {"status": "UNSUPPORTED", "message": (
            "Automatic GST verification is unavailable for this company. Select a verified setup or contact support."
        )}
    except ValidationError as error:
        return {"status": "CONFLICT", "message": str(error.detail[0])}
    except WorkBlocked as error:
        return {"status": "REQUIRED", "message": str(error.detail)}
    if not online:
        return {"status": "OFFLINE", "message": "Open the Windows connector and the active company in Tally."}
    return {"status": "REQUIRED", "can_refresh": True, "message": "The selected setup needs a current Tally check."}


def queue(order, context, actor, sales_id, voucher_id, class_name, *, legacy=False, voucher_date=None):
    if order.status not in ("PACKED", "PENDING", "DISPATCHED") or context.mode != "TALLY":
        raise ValidationError("This order cannot be verified in Tally.")
    connection = operational_connections(context.brand_id, context=context).select_for_update(of=("self",)).first()
    if connection is None or not active_request_administrator(actor.pk, context.brand_id):
        raise PermissionDenied("An active Tally workspace administrator is required.")
    expected = _expectations(order, connection, context, sales_id, voucher_id, class_name, legacy=legacy,
                             voucher_date=voucher_date)
    state, owner, _, _ = _entry(connection)
    state = TallyFleetState.objects.select_for_update().get(pk=state.pk)
    entry = state.installations[owner]
    fleet.prevent_new(connection)
    if pending := entry.get(SLOT):
        original = _request(state, pending)
        if original.created_at >= timezone.now() - MAX_AGE:
            if original.details["expected"] != expected:
                raise WorkBlocked("Finish the pending Tally verification before checking another selection.")
            return read(order, context, original.pk)
    if any(item.get("window", {}).get(SLOT) for item in state.installations.values()):
        raise WorkBlocked("The original verification window requires provider recovery.")
    recent = TallyManagementAudit.objects.filter(connection=connection, action=REQUEST,
        details__scope=fleet.public_scope(state), details__installation=owner, details__expected=expected,
        created_at__gte=timezone.now() - MAX_AGE).order_by("-pk").first()
    if recent:
        cached = read(order, context, recent.pk)
        if cached["status"] == "VERIFIED":
            return cached
    work = fleet.audit(state, REQUEST, actor, expected=expected, installation=owner)
    entry[SLOT] = work.pk
    state.save(update_fields=["installations"])
    return {"request": work.pk, "status": "QUEUED"}


def _request(state, pk):
    return TallyManagementAudit.objects.get(pk=pk, connection_id=state.connection_id,
                                           company_id=state.scope["brand"], action=REQUEST)


def _expectations_current(order, connection, context, expected):
    from .master_sync import active_actual_baseline

    if (order is None or expected["config"] != _config_digest(connection) or not _current_party(order, expected)):
        return False
    if not (expected.get("decision") or expected.get("sales_rule")):
        return (expected["date"] == timezone.localdate().isoformat()
                and expected["epoch"] == active_actual_baseline().get("epoch"))
    try:
        day = datetime.strptime(expected["date"], "%Y-%m-%d").date()
        return expected == _expectations(order, connection, context, *expected["selection"],
                                         legacy=not expected.get("sales_rule"), voucher_date=day)
    except (ValueError, PermissionDenied, ValidationError, WorkBlocked):
        return False


def read(order, context, pk, *, lock=False, for_preparation=False):
    work = TallyManagementAudit.objects.filter(
        pk=pk, company_id=context.brand_id, action=REQUEST, connection__dataset_id=context.dataset_id,
        details__expected__order=order.pk, details__expected__revision=context.provenance,
    ).select_related("connection").first()
    if work is None:
        raise NotFound("This verification belongs to a different order or workspace.")
    results = TallyManagementAudit.objects.filter(
        connection=work.connection, company_id=context.brand_id, action=RESULT, details__request=work.pk,
    ).order_by("-pk")
    enrollment_changed = {"request": work.pk, "status": "FAILED", "message": "The connector enrollment changed. Verify again."}
    result = results.first()
    if result is None:
        _, owner, entry, _ = _entry(work.connection)
        if work.details.get("installation") != owner:
            return enrollment_changed
        if entry.get(SLOT) == work.pk:
            return {"request": work.pk, "status": "READING" if entry.get("window", {}).get(SLOT) == work.pk else "QUEUED"}
        # The connector commits the result and clears the slot in the same transaction.
        result = results.first()
        if result is None:
            return enrollment_changed
    if result.details["result"]["status"] == "VERIFIED":
        expected = work.details["expected"]
        shared_checked_at = result.details["result"].get("setup_checked_at")
        setup_checked_at = parse_datetime(shared_checked_at) if shared_checked_at else result.created_at
        if not for_preparation and (not setup_checked_at or setup_checked_at < timezone.now() - MAX_AGE):
            return {"request": work.pk, "status": "EXPIRED", "message": "The Tally check expired. Refresh the invoice review."}
        if (not _expectations_current(order, work.connection, context, expected)
                or not active_request_administrator(work.actor_id, context.brand_id, lock=lock)):
            return {"request": work.pk, "status": "FAILED", "message": "The invoice date, setup or verification access changed. Verify again."}
        state, owner, _, _ = _entry(work.connection)
        if work.details.get("scope") != fleet.public_scope(state) or work.details.get("installation") != owner:
            return enrollment_changed
    return {"request": work.pk, **result.details["result"]}


def _latest_result(order, context, state, owner, expected, *, lock=False, for_preparation=False):
    requests = TallyManagementAudit.objects.filter(
        company_id=context.brand_id, connection_id=state.connection_id, action=REQUEST,
        details__scope=fleet.public_scope(state), details__installation=owner,
    )
    if not for_preparation:
        work = requests.filter(details__expected=expected).order_by("-pk").first()
        return read(order, context, work.pk, lock=lock) if work else None
    from apps.orders.models import Order

    facts = {key: value for key, value in expected.items() if key != "order"}
    work = requests.filter(details__expected__contains=facts).order_by("-pk").first()
    if work:
        original = work.details["expected"]
        if {key: value for key, value in original.items() if key != "order"} != facts:
            return None
        source = order if original["order"] == order.pk else Order.objects.filter(
            pk=original["order"], dataset_id=context.dataset_id, customer_id=order.customer_id,
        ).select_related("customer").first()
        if source:
            return read(source, context, work.pk, lock=lock, for_preparation=True)


def shipment_invoice_preview(order, context, readiness, shipment, subtotal, sales_id, voucher_id, class_name):
    """Project the recorded shipment using the exact completed provider check."""
    from .dispatch_readiness import customer_association_ready, dispatch_freshness_policy

    if not class_name or not readiness.get("connection_id"):
        return None
    connection = operational_connections(context.brand_id, context=context).filter(pk=readiness["connection_id"]).first()
    if not connection or not verification_runtime(connection) or not customer_association_ready(order.customer, connection):
        return None
    config = connection.accounting_config or {}
    if config.get("sync_intent") != "OPTIONAL" or config.get("optional_voucher_enabled") is not True:
        return None
    try:
        state, owner, _, _ = _entry(connection)
        expected = _expectations(order, connection, context, sales_id, voucher_id, class_name)
        result = _latest_result(order, context, state, owner, expected)
    except (PermissionDenied, ValidationError, WorkBlocked):
        return None
    if not result or result["status"] != "VERIFIED":
        return None

    selected = {**config, "sales_ledger_id": sales_id, "voucher_type_id": voucher_id, "voucher_class": class_name}
    execution = installed_gst_item_pilot(connection, selected, party_ledger=order.customer.tally_ledger)
    requirements = _sending_requirements(readiness["blocking"], execution, dispatch_freshness_policy(context))
    taxes = [
        {"ledger": row["name"], "rate": row["rate"], "amount": str(money(subtotal * Decimal(row["rate"]) / 100))}
        for row in expected["taxes"]
    ]
    total_tax = sum((Decimal(row["amount"]) for row in taxes), Decimal("0.00"))
    return {
        **{key: result[key] for key in ("date", "checked_at", "item", "hsn", "unit", "gst_rate")},
        "voucher_type": expected["voucher"]["name"], "voucher_class": class_name,
        "sales_ledger": expected["sales"]["name"], "taxes": taxes, "tax": str(total_tax),
        "total": str(money(subtotal + total_tax)),
        "lines": [
            {key: line[key] for key in ("rate", "quantity_pieces", "amount")}
            for line in group_invoice_items(shipment)
        ],
        "sending_requirements": requirements,
    }


def _sending_requirements(blocking, execution, policy):
    # The live check supplies preview facts only. Execution still requires all of its own evidence.
    requirements = []
    if not execution:
        requirements.append("The selected item and GST class need an approved Optional Item Invoice sending profile.")
    if not policy:
        requirements.append("The test workspace needs an evidence age policy for invoice sending.")
    execution_codes = {
        "accounting_config_unverified", "tax_ledger_unverified", "voucher_class_allocations_mismatch",
        "category_mapping_missing", "stock_mapping_incomplete", "stock_master_missing_from_current_sync",
        "gst_rate_not_extracted", "voucher_inventory_capability_unverified", "optional_capability_unverified",
    }
    for issue in blocking:
        code = issue["code"]
        if not policy and code == "verification_policy_unavailable":
            continue
        if not execution and code in execution_codes:
            continue
        if not execution and code == "verification_missing" and issue.get("evidence") in {"master_sync", "stock_master"}:
            continue
        if code == "tally_stock_deduction_not_allowed":
            requirements.append("An administrator must approve the effect on Tally stock before sending.")
        else:
            requirements.append(issue["message"])
    return list(dict.fromkeys(requirements))


def pending(state, owner, *, include_busy=False):
    return bool(not state.pause and state.installations[owner].get(SLOT)
                and (include_busy or not any(item.get("window") for item in state.installations.values())))


def checking_queued_invoice(job):
    if job.status != "QUEUED" or job.attempt_count or not job.invoice_snapshot.get("operation_profile"):
        return False
    state = fleet.state_for(job.connection)
    if not state or state.pause or state.workspace_revision != job.workspace_revision:
        return False
    pending_checks = [entry[SLOT] for entry in state.installations.values() if entry.get(SLOT)]
    return bool(pending_checks and TallyManagementAudit.objects.filter(
        pk__in=pending_checks, connection_id=job.connection_id, action=REQUEST,
        details__expected__order=job.order_id, details__expected__revision=job.workspace_revision,
    ).exists())


def _finish(state, owner, pk, outcome):
    fleet.audit(state, RESULT, request=pk, installation=owner, result=outcome)
    entry = state.installations[owner]
    if entry.get(SLOT) == pk:
        entry.pop(SLOT)
    state.save(update_fields=["installations"])


def close_interrupted(state, owner, window):
    pk = window.get(SLOT)
    if pk and state.installations[owner].get(SLOT) == pk:
        _finish(state, owner, pk, {"status": "FAILED", "message": "The read was interrupted. Verify again."})


def _shared_invoice_setup(state, owner, expected):
    if not expected.get("sales_rule"):
        return None
    customer_fields = {"order", "party", "party_fingerprint"}
    fields = {key: value for key, value in expected.items() if key not in customer_fields}
    requests = TallyManagementAudit.objects.filter(
        company_id=state.scope["brand"], connection_id=state.connection_id, action=REQUEST,
        details__scope=fleet.public_scope(state), details__installation=owner,
        details__expected__contains=fields, created_at__gte=timezone.now() - MAX_AGE,
    )
    request_ids = [pk for pk, original in requests.values_list("pk", "details__expected")
                   if {key: value for key, value in original.items() if key not in customer_fields} == fields]
    # Failures of the shared configuration supersede older observations of it.
    for audit in TallyManagementAudit.objects.filter(
        connection_id=state.connection_id, action=RESULT, details__request__in=request_ids,
        created_at__gte=timezone.now() - MAX_AGE,
    ).order_by("-pk").values_list("details__result", flat=True):
        if audit["status"] != "VERIFIED":
            if audit.get("issue") == "CUSTOMER_LEDGER":
                continue
            return None
        checked = parse_datetime(audit.get("setup_checked_at", audit["checked_at"]))
        if audit.get("item_invoice_layout") and checked and timezone.now() - MAX_AGE <= checked <= timezone.now():
            return {key: value for key, value in audit.items()
                    if key not in {"status", "bill_wise", "bill_credit_period", "checked_at", "sha256", "setup_checked_at"}}, checked
    return None


def connector_action(state, owner, request):
    from apps.business.datasets import operating_context
    from apps.orders.models import Order

    from .optional_execution_authority import reviewed_item_layout

    connection = state.connection
    approved = require_actual(connection, request.auth)
    runtime = verification_runtime(connection)
    if not runtime or runtime["installation"] != owner:
        raise PermissionDenied("Only the paired verification connector may perform this read.")
    action = request.data["action"]
    fleet.require_window(state, owner, request, admitted=action == "report_invoice_setup_check")
    entry = state.installations[owner]
    window = entry["window"]
    pk = entry.get(SLOT)
    if action == "claim_invoice_setup_check":
        if not pk:
            return {"check": None}
        if (any(key in window for key in (SLOT, "master_request", "optional_invoice"))
                or any(value.get("window") for key, value in state.installations.items() if key != owner)
                or active_provider_work(connection) or claimed_work(connection)):
            raise WorkBlocked("Wait for the current Tally operation to finish.")
        work = _request(state, pk)
        expected = work.details["expected"]
        current = operating_context(connection.company_id)
        order = Order.objects.filter(pk=expected["order"], dataset_id=connection.dataset_id).select_related("customer").first()
        if (work.details.get("installation") != owner or expected["epoch"] != approved["epoch"]
                or work.created_at < timezone.now() - MAX_AGE or not _expectations_current(order, connection, current, expected)
                or not active_request_administrator(work.actor_id, connection.company_id)):
            _finish(state, owner, pk, {"status": "FAILED", "message": "The verification request expired. Verify again."})
            return {"check": None}
        window[SLOT] = pk
        window["invoice_stock_location_check"] = request.data.get("stock_location_check") is True
        shared = (_shared_invoice_setup(state, owner, expected) if window["invoice_stock_location_check"]
                  and request.data.get("reuse_setup") is True else None)
        if shared:
            window["shared_invoice_setup"] = {"facts": shared[0], "checked_at": shared[1].isoformat()}
        state.save(update_fields=["installations"])
        advertised = expected if window["invoice_stock_location_check"] else {
            key: value for key, value in expected.items() if key not in ("stock_allocation", "allocation_review")
        }
        if window["invoice_stock_location_check"] and reviewed_item_layout(connection, expected):
            advertised = {**advertised, "discover_item_invoice": False}
        return {"check": {"request": pk, **advertised, **({"party_only": True} if shared else {}),
                          **{key: approved[key] for key in ("company", "company_guid", "endpoint")},
                          "data_directory": runtime["data_directory"], "provider_version": runtime["provider_version"]}}
    if not pk or type(request.data.get("request")) is not int or pk != request.data["request"] or window.get(SLOT) != pk:
        raise PermissionDenied("The original verification request and provider window are required.")
    work = _request(state, pk)
    evidence = request.data.get("evidence")
    if evidence is None:
        busy = request.data.get("provider_busy") is True
        outcome = {"status": "PROVIDER_BUSY" if busy else "FAILED", "message": (
            "Tally may still be processing. Use Test Connection in the Windows connector after Tally responds."
            if busy else "Tally could not return the exact selected masters. Check the connected company and retry.")}
    else:
        try:
            expected = work.details["expected"]
            order = Order.objects.filter(pk=expected["order"], dataset_id=connection.dataset_id).select_related("customer").first()
            if (expected["epoch"] != approved["epoch"] or work.created_at < timezone.now() - MAX_AGE
                    or not _expectations_current(order, connection, operating_context(connection.company_id), expected)
                    or not active_request_administrator(work.actor_id, connection.company_id)):
                raise ValueError("The invoice date, customer, setup or authorization changed. Verify again.")
            if (shared := window.get("shared_invoice_setup")) and isinstance(evidence, dict) and evidence.keys() == {"party"}:
                if parse_datetime(shared["checked_at"]) < timezone.now() - MAX_AGE:
                    raise ValueError("The shared invoice setup expired. Refresh Invoice Setup and retry.")
                party = verify_invoice_party(expected, evidence, datetime.fromisoformat(expected["date"]).date())
                observed = {**shared["facts"], **party, "setup_checked_at": shared["checked_at"],
                            "checked_at": timezone.now().isoformat(), "sha256": {"party": sha256(evidence["party"].encode()).hexdigest()}}
            else:
                observed = verify_evidence(expected, evidence, check_stock_location=window.get("invoice_stock_location_check", False))
            if observed.get("stock_allocation_review") and not observed.get("item_invoice_layout"):
                if layout := reviewed_item_layout(connection, expected):
                    observed["item_invoice_layout"] = layout
            outcome = {"status": "VERIFIED", **observed}
        except CustomerLedgerConflict as error:
            outcome = {"status": "FAILED", "issue": "CUSTOMER_LEDGER", "message": str(error)}
        except ValueError as error:
            outcome = {"status": "FAILED", "message": str(error)}
        except (InvalidOperation, ElementTree.ParseError):
            outcome = {"status": "FAILED", "message": "Tally returned incomplete numeric or XML evidence."}
    _finish(state, owner, pk, outcome)
    return {"status": outcome["status"]}


def _value(row, tag):
    fields = row.findall(tag)
    if len(fields) > 1:
        raise ValueError("Tally returned ambiguous accounting fields.")
    return (fields[0].text or "").strip() if fields else ""


def _active(item, tag, until, *, date_tag="APPLICABLEFROM"):
    try:
        dated = [(datetime.strptime(_value(row, date_tag), "%Y%m%d").date(), row)
                 for row in item.findall(tag) if len(row)]
    except ValueError:
        raise ValueError("Tally returned an invalid effective date.") from None
    dates = [date for date, _ in dated if date <= until]
    rows = [row for date, row in dated if dates and date == max(dates)]
    if len(rows) != 1:
        raise ValueError("Tally did not provide a unique effective HSN or GST entry for this invoice date.")
    return rows[0]


def _xml(evidence, key, tag):
    raw = evidence.get(key)
    if not isinstance(raw, str) or not 1 <= len(raw) <= 262144 or "<!" in raw:
        raise ValueError("Tally returned missing or oversized invoice setup evidence.")
    root = ElementTree.fromstring(raw)
    if root.tag != tag:
        raise ValueError("Tally returned a different invoice setup record.")
    return root


def _identity(row, expected):
    if (_value(row, "GUID").casefold(), (row.get("NAME") or _value(row, "NAME")).strip()) != (
        expected["id"], expected["name"],
    ):
        raise ValueError("A Tally master’s identity or name changed. Refresh the imported masters.")


def verify_evidence(expected, evidence, *, check_stock_location=True):
    keys = {"stock", "voucher", "ledgers"}
    if expected.get("decision") or expected.get("sales_rule"):
        keys.update(("party", "sales_tax_sources", "supplier"))
    stock_allocation = expected.get("stock_allocation") if check_stock_location else None
    if stock_allocation:
        keys.add("stock_location")
    example_keys = {"item_invoice_example", "example_stock_location"}
    has_example = bool(expected.get("discover_item_invoice") and isinstance(evidence, dict)
                       and example_keys <= evidence.keys())
    if has_example:
        keys.update(example_keys)
    if not isinstance(evidence, dict) or evidence.keys() != keys:
        raise ValueError("The connector returned incomplete invoice setup evidence.")
    stock = _xml(evidence, "stock", "STOCKITEM")
    _identity(stock, expected["stock"])
    if stock_allocation:
        verify_current_stock_location(stock, evidence, stock_allocation)
    unit = _value(stock, "BASEUNITS")
    if unit != expected["stock"]["unit"] or not piece_unit(unit):
        raise ValueError("The imported item and Tally do not have the same piece-compatible unit.")
    until = datetime.strptime(expected["date"], "%Y-%m-%d").date()
    active_hsn = _active(stock, "HSNDETAILS.LIST", until)
    hsn = _value(active_hsn, "HSNCODE")
    if not valid_hsn(hsn) or _value(active_hsn, "SRCOFHSNDETAILS") != "Specify Details Here":
        raise ValueError("Tally did not provide an explicit item HSN/SAC for the invoice date.")
    gst = _active(stock, "GSTDETAILS.LIST", until)
    states = [row for row in gst.findall("STATEWISEDETAILS.LIST") if len(row)]
    if (_value(gst, "SRCOFGSTDETAILS"), _value(gst, "TAXABILITY"), _value(gst, "CALCULATIONTYPE")) != (
        "Specify Details Here", "Taxable", "On Value",
    ) or len(states) != 1 or _value(states[0], "STATENAME") != "Any":
        raise ValueError("Tally returned an inherited or state-specific GST rule that needs accounting review.")
    heads = {"CGST": "CGST", "SGST/UTGST": "SGST", "IGST": "IGST", "Cess": "cess", "State Cess": "state_cess"}
    rates = {}
    for row in states[0].findall("RATEDETAILS.LIST"):
        if not len(row):
            continue
        head = _value(row, "GSTRATEDUTYHEAD")
        key = heads.get(head)
        rate = Decimal(_value(row, "GSTRATE"))
        if (not key or key in rates or not rate.is_finite() or not 0 <= rate <= 100
                or Decimal(_value(row, "GSTRATEPERUNIT")) != 0
                or _value(row, "GSTRATEVALUATIONTYPE").lstrip("\x04") != ("Not Applicable" if head == "Cess" else "Based on Value")):
            raise ValueError("Tally returned ambiguous or unsupported GST and cess rules.")
        rates[key] = rate
    if rates.keys() != set(heads.values()) or rates["cess"] or rates["state_cess"] or rates["CGST"] + rates["SGST"] != rates["IGST"]:
        raise ValueError("Tally did not confirm the complete GST split and zero cess for this item.")
    if any(rates[row["kind"]] != Decimal(row["rate"]) for row in expected["taxes"]):
        raise ValueError("The GST rate effective on the invoice date differs from the selected voucher class.")
    allocation = verify_class_evidence(expected, evidence, qualify_adjustments=bool(expected.get("sales_rule")))
    party = (_verify_reusable_dependencies(expected, evidence, until)
             if expected.get("decision") or expected.get("sales_rule") else {})
    layout = None
    if has_example:
        from .invoice_stock_allocation import observed_invoice_layout

        layout = observed_invoice_layout(stock, evidence, expected)
    return {"date": expected["date"], "item": expected["stock"]["name"], "unit": unit, "hsn": hsn,
            "voucher_class": expected["voucher"]["class"], "gst_rate": str(rates["IGST"]),
            **{f"{head.lower()}_rate": format(rate, "f") for head, rate in rates.items()},
            **allocation, **party, **({"stock_allocation_review": expected["allocation_review"]} if stock_allocation else {}),
            **({"item_invoice_layout": layout} if layout else {}),
            "checked_at": timezone.now().isoformat(),
            "sha256": {key: sha256(value.encode()).hexdigest() for key, value in evidence.items()}}


def verify_current_stock_location(stock, evidence, allocation):
    location = _xml(evidence, "stock_location", "GODOWN")
    _identity(location, {"id": allocation["godown_identity"], "name": allocation["godown"]})
    if _value(stock, "ISBATCHWISEON") != "No":
        raise ValueError("The item’s Tally batch-management setting changed or is unavailable. Review the stock allocation.")


def verify_class_evidence(expected, evidence, *, qualify_adjustments=False):
    """Check exact Sales class allocations and native ledger identities."""
    voucher = _xml(evidence, "voucher", "VOUCHERTYPE")
    _identity(voucher, expected["voucher"])
    classes = [row for row in voucher.findall("VOUCHERCLASSLIST.LIST")
               if _value(row, "CLASSNAME") == expected["voucher"]["class"]]
    if len(classes) != 1 or _value(voucher, "PARENT") != "Sales" or _value(voucher, "NUMBERINGMETHOD") != "Automatic":
        raise ValueError("The selected Sales type or GST class changed in Tally.")
    sales = [row for row in classes[0].findall("LEDGERFORINVENTORYLIST.LIST") if len(row)]
    extras = [row for row in classes[0].findall("LEDGERENTRIESLIST.LIST") if len(row)]
    taxes = sorted(_value(row, "NAME") for row in extras if _value(row, "METHODTYPE") == "GST")
    if (len(sales) != 1 or _value(sales[0], "NAME") != expected["sales"]["name"]
            or Decimal(_value(sales[0], "CLASSRATE")) != 100
            or taxes != sorted(row["name"] for row in expected["taxes"])):
        raise ValueError("The Sales or GST ledger allocation changed in the selected Tally class.")
    ledger_xml = _xml(evidence, "ledgers", "LEDGERS")
    required = [expected["sales"], *({"id": row["ledger"], **row} for row in expected["taxes"])]
    ledger_rows = ledger_xml.findall("LEDGER")
    if len(ledger_rows) != len(required):
        raise ValueError("Tally did not return exactly the selected Sales and GST ledgers.")
    for ledger in required:
        rows = [row for row in ledger_rows if _value(row, "GUID").casefold() == ledger["id"]]
        if len(rows) != 1 or _value(rows[0], "PARENT") != ledger["parent"]:
            raise ValueError("A selected Sales or GST ledger changed its Tally group.")
        _identity(rows[0], ledger)
    result = {"tax_ledgers": taxes}
    if qualify_adjustments or "adjustments" in expected:
        adjustments = []
        for row in extras:
            method = _value(row, "METHODTYPE")
            if method == "GST":
                continue
            limit = _value(row, "ROUNDLIMIT")
            round_type = _value(row, "ROUNDTYPE")
            if method == "As User Defined Value" and not round_type and limit in ("", "0"):
                round_limit = None
            elif (method, round_type, limit) == ("As Total Amount Rounding", "Normal Rounding", "1"):
                round_limit = 1
            else:
                raise ValueError("The class has a charge or rounding rule that needs independent accounting review.")
            if _value(row, "REMOVEZEROENTRIES") != "Yes" or _value(row, "LEDGERFROMITEM") != "No":
                raise ValueError("The class does not omit unused invoice adjustments.")
            adjustments.append({"ledger": _value(row, "NAME"), "method": method, "round_limit": round_limit})
        adjustments.sort(key=lambda row: (row["ledger"], row["method"]))
        if len({row["ledger"] for row in adjustments}) != len(adjustments):
            raise ValueError("Tally returned ambiguous adjustment ledgers.")
        if "adjustments" in expected and adjustments != expected["adjustments"]:
            raise ValueError("The current class charge or round-off configuration changed.")
        result["adjustments"] = adjustments
    return result


def _verify_domestic_party_registration(party, gstin, place, until, *, registration_type="Regular"):
    countries = {_value(party, "COUNTRYNAME"), _value(party, "COUNTRYOFRESIDENCE")} - {""}
    if countries != {"India"}:
        raise CustomerLedgerConflict("Tally did not confirm India as the customer ledger’s country.")
    registration = _active(party, "LEDGSTREGDETAILS.LIST", until)
    if _value(registration, "GSTREGISTRATIONTYPE") != registration_type or _value(registration, "GSTIN") != gstin:
        raise CustomerLedgerConflict("The customer ledger’s GST registration in Tally differs from the saved customer. Review the GST details for this customer.")
    state = _value(registration, "STATE")
    if (_value(registration, "PLACEOFSUPPLY") or state) != place or state not in ("", place):
        raise CustomerLedgerConflict("The customer ledger’s GST state or place of supply differs from the invoice. Review the place of supply for this shipment.")


def verify_invoice_party(expected, evidence, until):
    party = _xml(evidence, "party", "LEDGER")
    _identity(party, expected["party"])
    bill_wise = _value(party, "ISBILLWISEON")
    if bill_wise not in {"Yes", "No"}:
        raise CustomerLedgerConflict("Tally did not confirm whether this customer’s ledger tracks bills individually.")
    if _value(party, "PARENT") != expected["party"]["parent"]:
        raise CustomerLedgerConflict("The customer ledger’s parent group changed in Tally. Refresh the imported ledgers.")
    _verify_domestic_party_registration(party, expected["party"]["gstin"], expected["party"]["state"], until,
                                        registration_type=expected["party"].get("registration_type", "Regular"))
    period = _value(party, "BILLCREDITPERIOD") if bill_wise == "Yes" else ""
    return {"bill_wise": bill_wise == "Yes", **({"bill_credit_period": period} if period else {})}


def _verify_reusable_dependencies(expected, evidence, until):
    party = verify_invoice_party(expected, evidence, until)
    sources = _xml(evidence, "sales_tax_sources", "SOURCES")
    ledger, group = sources.find("LEDGER"), sources.find("GROUP")
    if len(sources) != 2 or ledger is None or group is None:
        raise ValueError("The exact Sales ledger and group GST sources are required.")
    _identity(ledger, expected["sales"])
    _identity(group, expected["group"])
    if _value(ledger, "PARENT") != expected["group"]["name"] or _value(group, "PARENT") != "Primary":
        raise ValueError("The Sales ledger hierarchy needs accounting review.")
    for row in (ledger, group):
        for history, field in (("GSTDETAILS.LIST", "SRCOFGSTDETAILS"), ("HSNDETAILS.LIST", "SRCOFHSNDETAILS")):
            if _value(_active(row, history, until), field) != "As per Company/Group":
                raise ValueError("The Sales ledger hierarchy defines a competing GST or HSN rule.")
    supplier = _xml(evidence, "supplier", "TAXUNIT")
    _identity(supplier, expected["supplier"])
    registration = _active(supplier, "GSTREGISTRATIONDETAILS.LIST", until, date_tag="FROMDATE")
    if (_value(supplier, "USEDFOR") != "GST" or _value(supplier, "GSTREGNUMBER") != expected["supplier"]["gstin"]
            or _value(registration, "REGISTRATIONTYPE") != "Regular" or _value(registration, "ISINACTIVE") != "No"
            or _value(registration, "STATE") != expected["supplier"]["state"]
            or _value(registration, "FROMDATE") != expected["supplier"]["effective_from"].replace("-", "")
            or _value(registration, "ISSTATECESSON") != "No"):
        raise ValueError("The supplier GST registration or its State Cess setting changed.")
    return party
