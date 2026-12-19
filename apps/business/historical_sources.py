"""Scoped, allowlisted source reads for the historical ownership report."""

from django.apps import apps
from django.db.models import Q


CUSTOMER = "customers.Customer"
ORDER = "orders.Order"
INVOICE = "orders.DispatchInvoice"
CONNECTION = "tally.TallyCompanyConnection"
LEDGER = "tally.TallyLedger"
INVOICE_JOB = "tally.TallyInvoiceSyncJob"
LEDGER_JOB = "tally.TallyLedgerSyncJob"
RUN = "tally.TallySyncRun"
EVIDENCE = "tally.CompanyIdentityEvidence"
CHALLENGE = "tally.CompanyIdentityChallenge"
ROOTS = {CUSTOMER, ORDER, INVOICE, CONNECTION}
INVOICE_BUSINESS_FIELDS = ("invoice_number", "subtotal", "discount", "tax", "total")

# Each projection includes only ownership, integrity and readiness inputs. JSON
# fields here are private inputs to the analyzer, never emitted as payloads.
FIELDS = {
    CUSTOMER: "source import_status tally_synced_at",
    ORDER: "status draft_workspace_revision",
    INVOICE: "review_status approved_at approved_tally_snapshot item_snapshot " + " ".join(INVOICE_BUSINESS_FIELDS),
    "orders.OrderItem": "quantity packed_quantity stock_reserved",
    "orders.OrderLog": "action details",
    "orders.UserViewedOrder": "",
    "orders.DispatchInvoiceAudit": "action old_status new_status",
    CONNECTION: "external_id name dataset_observed_guid dataset_verified_at dataset_verification_source dataset_verification_connector verified_company_identifier is_enabled retired_at successor_review_id",
    "tally.TallyAgent": "identifier",
    CHALLENGE: "connector_identifier expected_guid created_at expires_at consumed_at workspace_revision",
    EVIDENCE: "observed_guid observed_at source decision payload_sha256",
    "tally.TallyLedgerGroup": "",
    LEDGER: "external_id link_source mapping_status",
    "tally.TallyStockGroup": "external_id",
    "tally.TallyStockMaster": "external_id",
    "tally.TallyUnitOfMeasure": "external_id",
    "tally.TallyVoucherType": "external_id",
    "tally.TallyGstRegistration": "",
    "tally.TallyGstRate": "source",
    "tally.TallyMappingRule": "action",
    "tally.TallyTaxLedgerRule": "",
    "tally.TallyStockMasterConfiguration": "mapping_status",
    "tally.TallyStockDeductionAuthorization": "",
    "tally.TallyAgentGroupAssignment": "",
    "tally.TallyManagementAudit": "action",
    "tally.TallyOutstandingSnapshot": "status snapshot_at",
    "tally.TallyCustomerOutstanding": "",
    "tally.TallyBillOutstanding": "",
    "tally.TallyVoucher": "external_id is_cancelled is_optional",
    "tally.TallyVoucherEntry": "",
    "tally.TallyVoucherBillAllocation": "",
    "tally.TallyVoucherBatch": "payload_hash",
    RUN: "status workspace_revision source_snapshot_at",
    "tally.TallySyncBatch": "payload_hash",
    "tally.TallySyncRequest": "status workspace_revision",
    INVOICE_JOB: "status workspace_revision invoice_snapshot reconciliation_details reconciliation_status tally_voucher_identifier voucher_state tally_is_optional optional_voucher error_code",
    LEDGER_JOB: "status workspace_revision ledger_snapshot",
    "tally.TallyInvoiceSyncAction": "action previous_status new_status",
    "tally.TallyLedgerSyncAction": "action previous_status new_status",
}

PERMANENT = {
    "accounts.User": ("brand_id", ""),
    "agents.Agent": ("user__brand_id", "user_id"),
    "agents.AgentItem": ("agent__user__brand_id", "agent_id variant_id"),
    "items.Item": ("brand_id", ""),
    "items.ItemVariant": ("item__brand_id", "item_id"),
    "items.ItemVariantSize": ("item_variant__item__brand_id", "item_variant_id stock"),
}

# Scope of children without direct Brand or connection columns.
INHERITED = {
    "orders.OrderItem": ("order",),
    "orders.OrderLog": ("order",),
    "orders.UserViewedOrder": ("order",),
    "orders.DispatchInvoiceAudit": ("invoice",),
    EVIDENCE: ("challenge__brand_id", "challenge__connection__company_id"),
    "tally.TallyCustomerOutstanding": ("snapshot__company_id", "snapshot__connection__company_id", "ledger__company_id"),
    "tally.TallyBillOutstanding": ("snapshot__company_id", "snapshot__connection__company_id", "ledger__company_id"),
    "tally.TallyVoucherEntry": ("voucher__company_id", "voucher__connection__company_id", "ledger__company_id"),
    "tally.TallyVoucherBillAllocation": ("entry__voucher__company_id", "entry__voucher__connection__company_id"),
    "tally.TallyVoucherBatch": ("run__company_id", "run__connection__company_id"),
    "tally.TallySyncBatch": ("run__company_id", "run__connection__company_id"),
    "tally.TallyAgentGroupAssignment": ("group__company_id", "group__connection__company_id", "agent__user__brand_id"),
    "tally.TallyManagementAudit": ("ledger__company_id", "group__company_id"),
}


def _any_scope(brand_id, paths):
    scope = Q(pk__in=[])
    for path in paths:
        scope |= Q(**{path: brand_id})
    return scope


def read_sources(brand_id):
    """One selection per model. Foreign rows selected by a broken edge are redacted later."""
    customer_scope = _any_scope(brand_id, (
        "company_id", "agent__user__brand_id", "dataset__brand_id",
        "tally_ledger__company_id", "tally_ledger__connection__company_id",
    ))
    for path in ("tally_ledgers", "tally_invoice_jobs", "tally_ledger_jobs"):
        # Reverse relations use independent EXISTS-like subqueries to avoid a
        # many-to-many product when a customer has many jobs and links.
        customer_scope |= Q(pk__in=apps.get_model(CUSTOMER).objects.filter(
            **{f"{path}__company_id": brand_id}
        ).values("pk"))
    customer_ids = apps.get_model(CUSTOMER).objects.filter(customer_scope).values("pk")
    order_scope = Q(customer_id__in=customer_ids) | _any_scope(
        brand_id, ("agent__user__brand_id", "dataset__brand_id", "split_from__customer__company_id"),
    )
    order_ids = apps.get_model(ORDER).objects.filter(order_scope).values("pk")
    invoice_scope = (
        Q(customer_id__in=customer_ids) | Q(original_order_id__in=order_ids)
        | Q(dispatch_order_id__in=order_ids) | Q(dataset__brand_id=brand_id)
    )
    invoice_ids = apps.get_model(INVOICE).objects.filter(invoice_scope).values("pk")
    root_scopes = {CUSTOMER: customer_scope, ORDER: order_scope, INVOICE: invoice_scope}

    rows = {}
    relations = {}
    for label, columns in FIELDS.items():
        model = apps.get_model(label)
        # A successor review records lineage to the predecessor and is not an ownership edge.
        parents = {
            field.attname: field.related_model._meta.label
            for field in model._meta.concrete_fields
            if (field.many_to_one or field.one_to_one) and field.attname != "successor_review_id"
        }
        relations[label] = parents
        if label in root_scopes:
            scope = root_scopes[label]
        else:
            paths = [key for key in ("company_id", "brand_id") if key in parents]
            if "connection_id" in parents:
                paths.append("connection__company_id")
            scope = _any_scope(brand_id, paths)
            for path in INHERITED.get(label, ()):
                if path in ("order", "invoice"):
                    scope |= Q(**{f"{path}_id__in": order_ids if path == "order" else invoice_ids})
                else:
                    scope |= Q(**{path: brand_id})
            for key, ids in (("customer_id", customer_ids), ("order_id", order_ids), ("invoice_id", invoice_ids)):
                if key in parents and label in (LEDGER, INVOICE_JOB, LEDGER_JOB):
                    scope |= Q(**{f"{key}__in": ids})
        rows[label] = {
            row["pk"]: row for row in model.objects.filter(scope).order_by("pk")
            .values("pk", *parents, *columns.split()).iterator(chunk_size=1000)
        }
        if label == CONNECTION:
            for row in rows[label].values():
                if row["successor_review_id"] is None:
                    del row["successor_review_id"]
    return rows, relations


def read_permanent(brand_id):
    return {
        label: list(apps.get_model(label).objects.filter(**{path: brand_id})
                    .order_by("pk").values("pk", *columns.split()))
        for label, (path, columns) in PERMANENT.items()
    }
