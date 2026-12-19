"""Read-only preparation and the disposable initial cutover entry point."""

import json
from collections import defaultdict

from django.apps import apps
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection, transaction
from django.db.models import F

from apps.customers.models import Customer
from apps.orders.models import DispatchInvoice, Order
from apps.tally.models import TallyCompanyConnection

from .datasets import COMMERCIAL_PROTOCOL
from .historical_ownership import (
    ARCHIVABLE_ORDER_FINDINGS, ORDER_SWITCH_REASONS, _authorized_historical_snapshot, _manifest_in_snapshot,
    canonical_digest,
)
from .historical_sources import PERMANENT
from .models import Brand, CommercialDataset


def tenant_checkpoint(manifest):
    """Hash full anchored source rows and permanent data in the caller's snapshot."""
    ids = defaultdict(list)
    for record in manifest["records"]:
        ids[record["model"]].append(record["id"])
    brand_id = manifest["brand_id"]
    data = {
        label: list(apps.get_model(label).objects.filter(pk__in=keys).order_by("pk").values())
        for label, keys in sorted(ids.items())
    }
    for label, (path, _) in PERMANENT.items():
        data[label] = list(apps.get_model(label).objects.filter(**{path: brand_id}).order_by("pk").values())
    data["business.Brand"] = list(Brand.objects.filter(pk=brand_id).values())
    data["business.CommercialDataset"] = list(CommercialDataset.objects.filter(brand_id=brand_id).order_by("pk").values())
    return canonical_digest({"data": data, "manifest": manifest["manifest_digest"]})


def assess_initial_cutover(manifest, *, active_id, archive_ids, operation_id, client_protocol):
    brand_id = manifest["brand_id"]
    brand = Brand.objects.get(pk=brand_id)
    datasets = {row["pk"]: row for row in manifest["datasets"]}
    active = datasets.get(active_id)
    archives = set(archive_ids)
    archived_orders = {row["id"] for row in manifest["records"] if row["model"] == Order._meta.label and (
        row["existing_dataset_id"] in archives or (
            row["existing_dataset_id"] is None and row["classification"] == "DETERMINISTIC"
            and row["destination"].get("dataset_id") in archives
        )
    )}
    blockers = []
    retained = set()
    for finding in manifest["readiness"]["company_switch"]:
        record = finding["record"]
        if (finding["code"] in ARCHIVABLE_ORDER_FINDINGS and record
                and record[0] == Order._meta.label and record[1] in archived_orders):
            if finding["code"] in ORDER_SWITCH_REASONS.values():
                retained.add(record[1])
        else:
            blockers.append(finding)

    def block(code):
        blockers.append({"code": code, "record": None})

    if brand.first_managed_at or brand.workspace_revision != 0 or not brand.is_active:
        block("INITIAL_LEGACY_WORKSPACE_REQUIRED")
    if brand.commercial_pause_id != operation_id or operation_id is None:
        block("COMMERCIAL_PAUSE_REQUIRED")
    if client_protocol != COMMERCIAL_PROTOCOL:
        block("UNSUPPORTED_CLIENT_PROTOCOL")
    if (active is None or active["status"] != "PREPARING" or active_id in archive_ids
            or len(set(archive_ids)) != len(archive_ids)
            or set(datasets) != {active_id, *archive_ids}
            or any(row["status"] != "PREPARING" for row in datasets.values())):
        block("INVALID_DATASET_LAYOUT")
    elif active["mode"] == "TALLY":
        histories = [
            row for row in manifest["connection_histories"]
            if row["verified_guid"] == active["verified_tally_company_guid"]
            and row["classification"] in ("DETERMINISTIC", "ALREADY_ATTRIBUTED")
        ]
        if len(histories) != 1 or not TallyCompanyConnection.objects.filter(
            pk=histories[0]["connection_id"], company_id=brand_id, is_enabled=True,
            agent__is_active=True, agent__revoked_at__isnull=True,
        ).exists():
            block("DESTINATION_IDENTITY_NOT_VERIFIED")
    return {
        "attribution": manifest["readiness"]["attribution"], "cutover": blockers,
        "retained_open_order_ids": sorted(retained),
        "production": [*manifest["readiness"]["production"],
                       {"code": "UNANCHORED_CENSUS_REQUIRED"}, {"code": "NOTIFICATION_DRAIN_UNVERIFIED"},
                       {"code": "TENANT_SQL_WRITE_FENCE_UNVERIFIED"}],
        "informational": manifest["readiness"]["informational"],
    }


def plan_initial_cutover(manifest, *, active_id, archive_ids, operation_id, client_protocol):
    readiness = assess_initial_cutover(
        manifest, active_id=active_id, archive_ids=archive_ids,
        operation_id=operation_id, client_protocol=client_protocol,
    )
    if readiness["attribution"] or readiness["cutover"]:
        codes = sorted({row["code"] for row in readiness["attribution"] + readiness["cutover"]})
        raise ValidationError("Initial cutover requires review: " + ", ".join(codes))
    return {
        "operation_id": str(operation_id), "source_workspace": "legacy",
        "active_id": active_id, "archive_ids": sorted(archive_ids),
        "client_protocol": client_protocol, "scoped_checkpoint": tenant_checkpoint(manifest),
        "readiness": readiness,
    }


def inspect_initial_cutover(*, actor_id, brand_id, active_id, archive_ids, operation_id, client_protocol):
    """Read-only Brand-authorized preparation. Production prerequisites remain separate."""
    with _authorized_historical_snapshot(actor_id=actor_id, brand_id=brand_id):
        manifest = _manifest_in_snapshot(brand_id)
        return {
            "manifest_digest": manifest["manifest_digest"],
            "scoped_checkpoint": tenant_checkpoint(manifest),
            "workspace_revision": manifest["workspace_revision"],
            "readiness": assess_initial_cutover(
                manifest, active_id=active_id, archive_ids=archive_ids, operation_id=operation_id,
                client_protocol=client_protocol,
            ),
        }


def execute_synthetic_initial_cutover(*, approval_id, execution_id):
    """The SQL entry point exists only in the verified disposable harness."""
    with transaction.atomic(durable=True), connection.cursor() as cursor:
        cursor.execute("SELECT phase2b_api.execute_initial_cutover(%s::uuid, %s::uuid)::text",
                       [approval_id, execution_id])
        return json.loads(cursor.fetchone()[0])


def verify_archived_history(*, actor_id, brand_id, dataset_id):
    """Return narrow verification evidence for an authorized archived dataset."""
    with _authorized_historical_snapshot(actor_id=actor_id, brand_id=brand_id):
        if not CommercialDataset.objects.filter(pk=dataset_id, brand_id=brand_id, status="ARCHIVED").exists():
            raise PermissionDenied("The requested archive is outside the authorized scope.")
        customers = Customer.objects.filter(company_id=brand_id, dataset_id=dataset_id).order_by("pk")
        orders = Order.objects.filter(customer__in=customers, dataset_id=dataset_id).order_by("pk")
        invoices = DispatchInvoice.objects.filter(
            dataset_id=dataset_id, customer__in=customers, original_order__in=orders, dispatch_order__in=orders,
            original_order__customer_id=F("customer_id"), dispatch_order__customer_id=F("customer_id"),
        ).order_by("pk")
        return {
            "dataset_id": dataset_id,
            "customer_ids": list(customers.values_list("pk", flat=True)),
            "order_ids": list(orders.values_list("pk", flat=True)),
            "invoice_snapshots": [
                {"id": pk, "approved_sha256": canonical_digest(approved), "items_sha256": canonical_digest(items)}
                for pk, approved, items in invoices.values_list("pk", "approved_tally_snapshot", "item_snapshot")
            ],
        }
