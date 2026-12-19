"""Phase 2B review contract. Installation is confined to the disposable harness."""

import json

from django.core.exceptions import ValidationError
from django.db import connection, transaction

from .historical_ownership import ANALYZER_VERSION, SCHEMA_VERSION, _canonical_json, _manifest_in_snapshot
from .historical_sources import CONNECTION, ROOTS


def _approved_roots(manifest, *, cutover_plan=None):
    if (manifest["manifest_schema_version"], manifest["analyzer_version"]) != (SCHEMA_VERSION, ANALYZER_VERSION):
        raise ValidationError("Unsupported attribution analysis version.")
    readiness = manifest["readiness"]
    if readiness["attribution"] or (cutover_plan is None and readiness["company_switch"]):
        raise ValidationError("Unresolved ownership or open commercial work requires review.")
    datasets = {row["pk"]: row for row in manifest["datasets"]}
    histories = {row["connection_id"]: row for row in manifest["connection_histories"]}
    scope = []
    for record in manifest["records"]:
        if record["model"] not in ROOTS or record["classification"] == "ALREADY_ATTRIBUTED":
            continue
        dataset = datasets.get(record["destination"].get("dataset_id"))
        if (record["classification"] != "DETERMINISTIC" or record["existing_dataset_id"] is not None
                or not dataset or dataset["status"] != "PREPARING"):
            raise ValidationError("Every unassigned root needs an independently prepared destination.")
        evidence_ids = []
        if record["model"] == CONNECTION:
            history = histories[record["id"]]
            guid = dataset["verified_tally_company_guid"]
            if history["classification"] != "DETERMINISTIC" or not guid or history["verified_guid"] != guid:
                raise ValidationError("The complete connection history must corroborate the destination.")
            evidence_ids = history["trusted_evidence_ids"]
        scope.append({
            "model": record["model"], "id": record["id"], "dataset_id": dataset["pk"],
            "mode": dataset["mode"], "guid": dataset["verified_tally_company_guid"],
            "component": record["component_id"], "evidence_ids": evidence_ids,
        })
    if not scope and cutover_plan is None:
        raise ValidationError("The manifest has no eligible ownership changes.")
    return scope


def review_synthetic_attribution(*, approval_id, execution_id, brand_id, executor, expires_at, cutover=None):
    """Generate one independent reviewer vote on a protected disposable database."""
    with transaction.atomic(durable=True):
        with connection.cursor() as cursor:
            cursor.execute("SELECT phase2b_api.checkpoint()")
            checkpoint = cursor.fetchone()[0]
            manifest = _manifest_in_snapshot(brand_id)
            cutover_plan = None
            if cutover is not None:
                from .initial_cutover import plan_initial_cutover

                cutover_plan = plan_initial_cutover(manifest, **cutover)
            contract = {
                "purpose": "DISPOSABLE_SYNTHETIC_ATTRIBUTION",
                "approval_id": str(approval_id), "execution_id": str(execution_id),
                "brand_id": brand_id, "executor": executor, "expires_at": expires_at,
                "manifest_schema_version": manifest["manifest_schema_version"],
                "analyzer_version": manifest["analyzer_version"],
                "manifest_digest": manifest["manifest_digest"],
                "preservation_digest": manifest["preservation"]["checkpoint_digest"],
                "workspace_revision": manifest["workspace_revision"],
                "database_checkpoint": checkpoint, "roots": _approved_roots(manifest, cutover_plan=cutover_plan),
            }
            if cutover_plan is not None:
                contract["purpose"] = "DISPOSABLE_SYNTHETIC_INITIAL_CUTOVER"
                contract["cutover"] = cutover_plan
            cursor.execute("SELECT phase2b_api.vote(%s::jsonb)", [_canonical_json(contract)])
            return cursor.fetchone()[0]


def execute_synthetic_attribution(*, approval_id, execution_id):
    """Execute a preapproved operation. The database supplies all mutation scope."""
    with transaction.atomic(durable=True):
        with connection.cursor() as cursor:
            cursor.execute("SELECT phase2b_api.execute(%s::uuid, %s::uuid)::text", [approval_id, execution_id])
            return json.loads(cursor.fetchone()[0])
