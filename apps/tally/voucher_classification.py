"""Reporting categories from the independently verified Tally voucher-type hierarchy."""

from re import fullmatch
from uuid import NAMESPACE_OID, uuid5

from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.sync.events import record_change

from .company_onboarding import active_scope, requesting_admin
from .financial_baseline_review import ACTION, _binding, record_reviews
from .models import TallyManagementAudit, TallyMasterCheckpoint, TallyVoucherType
from .services import canonical_hash


COMPONENT = "VOUCHER_TYPE_PARENTS"
CATEGORIES = {
    "sales": "sales", "sale": "sales", "sales invoice": "sales", "purchase": "purchases",
    "purchase invoice": "purchases", "receipt": "receipts", "payment": "payments", "contra": "contra",
    "credit note": "credit_notes", "debit note": "debit_notes", "journal": "journals",
}


def _checkpoint(connection, scope):
    return TallyMasterCheckpoint.objects.filter(connection=connection, workspace_revision=scope["workspace_revision"],
        component="voucher_types", source__epoch=scope["epoch"], source__company_guid=scope["company_guid"]).first()


def _resolve(rows):
    parents = {row["name"].casefold(): row["parent"].casefold() for row in rows}
    if len(parents) != len(rows) or any(parent not in parents for parent in parents.values()):
        raise ValidationError("Voucher-type names and parents must match the complete native catalog.")
    categories = {}
    for name in parents:
        seen = {name}
        root = name
        while parents[root] != root:
            root = parents[root]
            if root in seen:
                raise ValidationError("The native voucher-type hierarchy contains a cycle.")
            seen.add(root)
        categories[name] = CATEGORIES.get(root, "other")
    return categories


def review(connection, actor, evidence):
    scope = active_scope(connection)
    if not scope or not actor.is_staff or not actor.is_superuser or actor.pk == requesting_admin(scope):
        raise PermissionDenied("Use the independent reviewer of the current company.")
    if (not isinstance(evidence, dict) or set(evidence) != {"provider", "reference", "provider_sha256", "reference_sha256"}
        or any(not fullmatch(r"[0-9a-f]{64}", str(evidence[key])) for key in ("provider_sha256", "reference_sha256"))):
        raise ValidationError("Provide the matching provider and independent voucher-type catalogs.")
    checkpoint = _checkpoint(connection, scope)
    catalog = dict(TallyVoucherType.objects.filter(company_id=connection.company_id, connection=connection)
                   .values_list("external_id", "name"))
    if not checkpoint or not 1 <= len(catalog) <= 500 or checkpoint.evidence.get("records", {}).keys() != catalog.keys():
        raise ValidationError("The current voucher-type catalog is unavailable or incomplete.")
    normalized = []
    for observed in (evidence["provider"], evidence["reference"]):
        if not isinstance(observed, list) or len(observed) != len(catalog):
            raise ValidationError("Voucher-type evidence must cover the complete catalog.")
        rows = {}
        for row in observed:
            if (not isinstance(row, dict) or set(row) != {"identity", "name", "parent"}
                or any(not isinstance(v, str) or not v.strip() or len(v) > 255 for v in row.values())):
                raise ValidationError("Voucher-type evidence requires an exact identity, name and native parent.")
            key = row["identity"].lower()
            if key in rows or (catalog.get(key) or "").casefold() != row["name"].casefold():
                raise ValidationError("A voucher-type identity or name differs from the imported catalog.")
            rows[key] = {"name": catalog[key], "parent": row["parent"].strip().casefold()}
        normalized.append(rows)
    if normalized[0] != normalized[1]:
        raise ValidationError("The native voucher-type parents differ from the independent export.")
    categories = _resolve(normalized[0].values())
    decision = {"binding": _binding(scope), "component": COMPONENT, "catalog": checkpoint.digest,
                "parents": normalized[0], "categories": categories,
                "provider_sha256": evidence["provider_sha256"], "reference_sha256": evidence["reference_sha256"]}
    decision["run"] = str(uuid5(NAMESPACE_OID, canonical_hash(decision)))
    record_reviews(connection, actor, (decision,))
    record_change(connection.company_id, "financial", 0, "invalidated", dataset_id=connection.dataset_id)


def qualified_catalog(connection):
    scope = active_scope(connection)
    checkpoint = _checkpoint(connection, scope) if scope else None
    if not checkpoint:
        return {}
    return TallyManagementAudit.objects.filter(connection=connection, company_id=connection.company_id,
        action=ACTION, details__component=COMPONENT, details__binding=_binding(scope), details__catalog=checkpoint.digest,
    ).order_by("-pk").values_list("details", flat=True).first() or {}


def category(name, categories):
    key = (name or "").strip().casefold()
    return categories.get(key, CATEGORIES.get(key, "other"))
