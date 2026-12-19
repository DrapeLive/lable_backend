"""Internal, read-only historical ownership analysis. No mutation entry point."""

import hashlib
import json
from collections import Counter, defaultdict
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from uuid import UUID

from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, transaction
from django.db.models import Q

from .historical_sources import (
    CHALLENGE, CONNECTION, CUSTOMER, EVIDENCE, INVOICE, INVOICE_JOB, LEDGER,
    INVOICE_BUSINESS_FIELDS, LEDGER_JOB, ORDER, ROOTS, RUN, read_permanent, read_sources,
)
from .models import Brand, CommercialDataset


SCHEMA_VERSION = 1
ANALYZER_VERSION = "2A.2"
DATASET = "business.CommercialDataset"
BRAND = "business.Brand"
USER = "accounts.User"
CONNECTOR = "tally.TallyAgent"
ORDER_ITEM = "orders.OrderItem"
ORDER_LOG = "orders.OrderLog"
GROUP = "tally.TallyLedgerGroup"
VOUCHER = "tally.TallyVoucher"
OUTSTANDING = "tally.TallyOutstandingSnapshot"
ALL_HISTORY = {RUN, INVOICE_JOB, LEDGER_JOB, VOUCHER, OUTSTANDING, "tally.TallySyncRequest"}
NONFINANCIAL = {CHALLENGE, EVIDENCE, CONNECTOR}
STANDALONE_LIFECYCLE_AUDITS = {
    "LIFECYCLE_ACTIVATED", "LIFECYCLE_PREPARED", "LIFECYCLE_PREP_ENROLLED",
    "LIFECYCLE_RETIRED", "LIFECYCLE_CANCELLED", "LIFECYCLE_RECOVERY_PAUSED", "SETUP_PAIRING_ISSUED",
    "MOBILE_WORKSPACE_SWITCHED",
}
ACTOR_FIELDS = {"actor_id", "requested_by_id", "approved_by_id", "authorized_by_id",
                "created_by_id", "performed_by_id", "linked_by_id", "last_reviewed_by_id"}


class _ManifestEncoder(DjangoJSONEncoder):
    def default(self, value):
        if isinstance(value, datetime):
            return value.isoformat()
        return super().default(value)


def _canonical_json(value):
    return json.dumps(value, cls=_ManifestEncoder, ensure_ascii=False,
                      sort_keys=True, separators=(",", ":"), allow_nan=False)


ORDER_SWITCH_REASONS = {
    "DRAFT": "DRAFT_ORDER", "PENDING": "PENDING_ORDER",
    "EDITING": "ORDER_EDIT_IN_PROGRESS", "PACKED": "PACKED_UNDISPATCHED_ORDER",
}
ARCHIVABLE_ORDER_FINDINGS = frozenset(ORDER_SWITCH_REASONS.values()) | {
    "PARTIALLY_PACKED_ORDER", "PARTIALLY_DISPATCHED_ORDER",
}
SETTLED_LEDGER_JOB_STATES = ("SYNCED_VERIFIED", "VALIDATION_ONLY")


def unfinished_invoice_job(status, snapshot):
    return status != "SYNCED" and (status != "VALIDATION_ONLY" or (snapshot or {}).get("operation") == "OPTIONAL_SALES")


def canonical_digest(value):
    return hashlib.sha256(_canonical_json(value).encode("utf-8")).hexdigest()


def _guid(value):
    try:
        result = UUID(str(value))
    except (ValueError, AttributeError):
        return None
    return str(result) if result.int else None


def _record_id(value):
    return value if type(value) is int and value > 0 else None


@dataclass
class Record:
    key: tuple
    values: dict
    parents: dict
    conflicts: set = field(default_factory=set)
    review: set = field(default_factory=set)
    commercial: set = field(default_factory=set)
    connection_id: int | None = None
    snapshot_guid: str | None = None
    snapshot_connection: int | None = None
    verified: bool = False
    has_explicit_tenant: bool = False


def analyze_historical_ownership(*, actor_id, brand_id):
    """Authorize a persisted Brand administrator and take one consistent snapshot.

    Callers must separately authorize the environment. This service is deliberately
    absent from HTTP, jobs, admin actions and management commands.
    """
    with _authorized_historical_snapshot(actor_id=actor_id, brand_id=brand_id):
        return _manifest_in_snapshot(brand_id)


@contextmanager
def _authorized_historical_snapshot(*, actor_id, brand_id):
    if not _record_id(actor_id) or not _record_id(brand_id):
        raise PermissionDenied("Historical analysis requires an explicit Brand administrator.")
    if connection.in_atomic_block or not connection.get_autocommit():
        raise RuntimeError("Historical analysis requires its own database transaction.")
    with transaction.atomic():
        if connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        if not historical_administrators(brand_id).filter(pk=actor_id).exists():
            raise PermissionDenied("Historical analysis requires an explicit Brand administrator.")
        yield


def historical_administrators(brand_id, *, explicit_platform=False):
    audience = get_user_model().objects.filter(role="ADMIN", is_active=True)
    return audience.filter(Q(brand_id=brand_id) | Q(is_superuser=True)) if explicit_platform else audience.filter(brand_id=brand_id)


def _manifest_in_snapshot(brand_id):
    """Read using the caller's authorized and stabilized transaction."""
    if not connection.in_atomic_block:
        raise RuntimeError("Historical evidence requires a stabilized transaction.")
    brand = Brand.objects.values("pk", "first_managed_at", "workspace_revision", "is_active").get(pk=brand_id)
    datasets = {row["pk"]: row for row in CommercialDataset.objects.filter(brand_id=brand_id)
                .order_by("pk").values("pk", "mode", "status", "verified_tally_company_guid",
                                       "tally_identity_verified_at", "tally_successor_review_id")}
    rows, relations = read_sources(brand_id)
    return _Analysis(brand, datasets, rows, relations, read_permanent(brand_id)).manifest()


class _Analysis:
    def __init__(self, brand, datasets, rows, relations, permanent):
        self.brand = brand
        self.datasets = datasets
        self.permanent = permanent
        self.permanent_ids = {label: {row["pk"] for row in data} for label, data in permanent.items()}
        self.variant_items = {row["pk"]: row["item_id"] for row in permanent["items.ItemVariant"]}
        self.records = {}
        self.redacted = set()
        self.by_connection = defaultdict(list)
        self.readiness = defaultdict(set)
        self.invoices_by_order = defaultdict(set)
        self.reverse_ledgers = defaultdict(set)
        for label, data in rows.items():
            for pk, values in data.items():
                key = (label, pk)
                owner = values.get("company_id") or values.get("brand_id")
                if owner is not None and owner != brand["pk"]:
                    self.redacted.add(key)
                self.records[key] = Record(key, values, {
                    name: (target, values[name]) for name, target in relations[label].items()
                    if values[name] is not None
                }, has_explicit_tenant=owner == brand["pk"])

    def _validate_edges(self):
        # A foreign owning parent makes a tenant-derived child unsafe to export.
        # Explicitly Brand-owned rows can still be reported with redacted edges.
        changed = True
        while changed:
            changed = False
            for key, record in self.records.items():
                owner = record.parents.get("customer_id") if key[0] in (ORDER, INVOICE) else None
                if not record.has_explicit_tenant and key[0] not in ROOTS:
                    owner = next((parent for parent in record.parents.values()
                                  if parent[0] in (ORDER, INVOICE, CHALLENGE, OUTSTANDING, VOUCHER, RUN,
                                                   INVOICE_JOB, LEDGER_JOB, "tally.TallyVoucherEntry", CONNECTION)), None)
                if owner and (owner in self.redacted or owner not in self.records) and key not in self.redacted:
                    if key[0] in (ORDER, INVOICE) and record.values["dataset_id"] in self.datasets:
                        continue
                    self.redacted.add(key)
                    changed = True
        for key in self.redacted:
            for parent in self.records[key].parents.values():
                if parent in self.records and parent not in self.redacted:
                    self.records[parent].conflicts.add("FOREIGN_RELATED_RECORD")
        for key in self.redacted:
            del self.records[key]

        for record in self.records.values():
            label, pk = record.key
            if label == CONNECTION:
                record.connection_id = pk
            else:
                record.connection_id = record.values.get("connection_id")
            for name, parent in list(record.parents.items()):
                model, pk = parent
                known_scope = (model in self.permanent_ids or model in (DATASET, BRAND)
                               or model.startswith(("orders.", "tally.", "customers.")))
                if not known_scope:
                    continue  # Global lookup, e.g. Transport.
                in_scope = (parent in self.records or pk in self.permanent_ids.get(model, ())
                            or (model == DATASET and pk in self.datasets)
                            or (model == BRAND and pk == self.brand["pk"]))
                if not in_scope:
                    record.parents[name] = (model, None)
                    if name not in ACTOR_FIELDS:
                        record.conflicts.add("FOREIGN_OR_MISSING_PARENT")
            if label == CUSTOMER and not record.has_explicit_tenant and not record.values["dataset_id"]:
                record.review.add("UNRESOLVED_TENANT_OWNERSHIP")
            if label == LEDGER and record.parents.get("customer_id") in self.records:
                self.reverse_ledgers[record.parents["customer_id"]].add(record.key)

        # Children inherit an accounting connection through bounded model
        # ancestry. This pass never follows a customer or an order to a ledger.
        inherited = {
            EVIDENCE: "challenge_id", "tally.TallyAgentGroupAssignment": "group_id",
            "tally.TallyCustomerOutstanding": "snapshot_id", "tally.TallyBillOutstanding": "snapshot_id",
            "tally.TallyVoucherEntry": "voucher_id", "tally.TallyVoucherBillAllocation": "entry_id",
            "tally.TallySyncBatch": "run_id", "tally.TallyVoucherBatch": "run_id",
        }
        for label, field_name in inherited.items():
            for record in self.records.values():
                if record.key[0] == label and (parent := self.records.get(record.parents.get(field_name))):
                    record.connection_id = parent.connection_id
        for record in self.records.values():
            if record.connection_id is not None:
                if (CONNECTION, record.connection_id) in self.records:
                    self.by_connection[record.connection_id].append(record)
                else:
                    record.connection_id = None
            for parent in record.parents.values():
                other = self.records.get(parent)
                if (label_connection := record.connection_id) and other and other.connection_id:
                    if label_connection != other.connection_id:
                        record.conflicts.add("CROSS_CONNECTION_PARENT")
            self._validate_record(record)

        self._cycles(ORDER, "split_from_id", "SPLIT_CYCLE")
        self._cycles(GROUP, "parent_id", "GROUP_CYCLE")
        self._validate_invoice_ancestry()
        self._duplicate_evidence()

    def _cycles(self, label, parent_field, reason):
        done = set()
        for key in self.records:
            if key[0] != label or key in done:
                continue
            path = {}
            while key in self.records and key not in done and key not in path:
                path[key] = len(path)
                key = self.records[key].parents.get(parent_field)
            if key in path:
                for node in list(path)[path[key]:]:
                    self.records[node].conflicts.add(reason)
            done.update(path)

    def _validate_invoice_ancestry(self):
        ancestors = {}
        for key in self.records:
            if key[0] != ORDER or key in ancestors:
                continue
            path = []
            cursor = key
            root = None
            while cursor in self.records:
                if cursor in ancestors:
                    root = ancestors[cursor]
                    break
                order = self.records[cursor]
                if "SPLIT_CYCLE" in order.conflicts:
                    break
                path.append(cursor)
                if "split_from_id" not in order.parents:
                    root = cursor
                    break
                cursor = order.parents["split_from_id"]
            ancestors.update(dict.fromkeys(path, root))
        for record in self.records.values():
            if record.key[0] != INVOICE:
                continue
            original = record.parents.get("original_order_id")
            dispatch = record.parents.get("dispatch_order_id")
            if not original or not dispatch or ancestors.get(dispatch) != original:
                record.conflicts.add("INVOICE_SPLIT_ANCESTRY_MISMATCH")

    def _validate_record(self, record):
        label, _ = record.key
        values = record.values
        if label == CUSTOMER:
            ledger = self.records.get(record.parents.get("tally_ledger_id"))
            if ledger and ledger.parents.get("customer_id") not in (None, record.key):
                record.conflicts.add("LEDGER_CUSTOMER_MISMATCH")
        elif label in (ORDER, INVOICE, INVOICE_JOB):
            customer = record.parents.get("customer_id")
            for name in ("split_from_id", "original_order_id", "dispatch_order_id", "order_id", "invoice_id"):
                other = self.records.get(record.parents.get(name))
                if other and other.parents.get("customer_id") != customer:
                    record.conflicts.add("COMMERCIAL_CUSTOMER_MISMATCH")
            if label == INVOICE:
                self._invoice_snapshot(record)
            if label == INVOICE_JOB:
                invoice = self.records.get(record.parents.get("invoice_id"))
                if invoice and record.parents.get("order_id") not in (
                    invoice.parents.get("original_order_id"), invoice.parents.get("dispatch_order_id"),
                ):
                    record.conflicts.add("INVOICE_JOB_ORDER_MISMATCH")
        elif label == ORDER_ITEM:
            variant = record.parents.get("variant_id")
            item = record.parents.get("item_id")
            if variant and variant[1] and item and item[1] and self.variant_items.get(variant[1]) != item[1]:
                record.conflicts.add("INVENTORY_VARIANT_MISMATCH")
        elif label == ORDER_LOG and isinstance(values["details"], dict):
            if "remaining_order_id" in values["details"]:
                parent = (ORDER, _record_id(values["details"]["remaining_order_id"]))
                other = self.records.get(parent)
                if not other or other.parents.get("split_from_id") != record.parents.get("order_id"):
                    record.conflicts.add("INVALID_PARTIAL_DISPATCH_REFERENCE")
                record.parents["remaining_order_id"] = parent if other else (ORDER, None)
        elif label == "tally.TallyMappingRule" and isinstance(values["action"], dict):
            for name, target in (("ledger_id", LEDGER), ("inventory_group_id", "tally.TallyStockGroup"),
                                 ("stock_master_id", "tally.TallyStockMaster")):
                if values["action"].get(name) is None:
                    continue
                reference = self.records.get((target, _record_id(values["action"][name])))
                if not reference or reference.connection_id != record.connection_id:
                    record.conflicts.add("INVALID_MAPPING_REFERENCE")
                if name in record.parents and record.parents[name] != (reference.key if reference else (target, None)):
                    record.conflicts.add("MAPPING_REFERENCE_MISMATCH")
        elif label == EVIDENCE:
            challenge = self.records.get(record.parents.get("challenge_id"))
            connector = self.records.get(challenge.parents.get("connector_id")) if challenge else None
            if not challenge or not connector:
                record.conflicts.add("INVALID_COMPANY_EVIDENCE_SCOPE")
                return
            proof = challenge.values
            guid = _guid(values["observed_guid"])
            digest = values["payload_sha256"]
            consistent = (
                guid and connector.values["identifier"] == proof["connector_identifier"]
                and values["source"] == "COMPANY_XML_EXPORT"
                and len(digest) == 64 and all(char in "0123456789abcdef" for char in digest)
                and proof["created_at"] <= values["observed_at"] <= proof["expires_at"]
                and proof["consumed_at"] == values["observed_at"]
                and connector.connection_id == challenge.connection_id
            )
            if consistent and values["decision"] == "VERIFIED" and guid == _guid(proof["expected_guid"]):
                record.verified = True
            elif values["decision"] == "VERIFIED":
                record.conflicts.add("INVALID_COMPANY_EVIDENCE")

    def _invoice_snapshot(self, record):
        values = record.values
        snapshot = values["approved_tally_snapshot"]
        if not snapshot:
            return
        if not isinstance(snapshot, dict) or values["review_status"] != "APPROVED" or not values["approved_at"]:
            record.review.add("UNINTERPRETABLE_APPROVED_SNAPSHOT")
            return
        guid = _guid(snapshot.get("tally_company_guid"))
        connection_id = _record_id(snapshot.get("connection_id"))
        ledger_id = _record_id(snapshot.get("ledger_id"))
        bindings = {"invoice_id": record.key, "customer_id": record.parents.get("customer_id"),
                    "original_order_id": record.parents.get("original_order_id"),
                    "dispatch_order_id": record.parents.get("dispatch_order_id")}
        if any(name in snapshot and (not parent or snapshot[name] != parent[1]) for name, parent in bindings.items()):
            record.conflicts.add("FROZEN_INVOICE_PARENT_MISMATCH")
        if not guid or not connection_id or not ledger_id or any(name not in snapshot for name in bindings):
            record.review.add("UNINTERPRETABLE_APPROVED_SNAPSHOT")
        if connection_id:
            record.snapshot_connection = connection_id if (CONNECTION, connection_id) in self.records else None
            record.parents["snapshot_connection_id"] = (CONNECTION, record.snapshot_connection)
            if not record.snapshot_connection:
                record.conflicts.add("FROZEN_INVOICE_FOREIGN_CONNECTION")
        if ledger_id:
            ledger = self.records.get((LEDGER, ledger_id))
            record.parents["snapshot_ledger_id"] = (LEDGER, ledger_id if ledger else None)
            if not ledger or ledger.values["connection_id"] != connection_id:
                record.conflicts.add("FROZEN_INVOICE_LEDGER_MISMATCH")
            elif ledger.parents.get("customer_id") not in (None, record.parents.get("customer_id")):
                record.conflicts.add("FROZEN_INVOICE_LEDGER_CUSTOMER_MISMATCH")
        if not record.review and not record.conflicts:
            record.snapshot_guid = guid
            for field_name in ("original_order_id", "dispatch_order_id"):
                self.invoices_by_order[record.parents[field_name]].add(record.key)

    def _duplicate_evidence(self):
        assignments = defaultdict(list)
        vouchers = defaultdict(list)
        for record in self.records.values():
            label = record.key[0]
            if label == "tally.TallyAgentGroupAssignment":
                assignments[record.parents.get("group_id")].append(record)
            if label == INVOICE_JOB and (identifier := record.values["tally_voucher_identifier"].strip().casefold()):
                vouchers[(record.connection_id, identifier)].append(record)
        for group in assignments.values():
            if len({record.parents.get("agent_id") for record in group}) > 1:
                for record in group:
                    record.conflicts.add("CONFLICTING_GROUP_ASSIGNMENT")
        for group in vouchers.values():
            if len({record.parents.get("invoice_id") or record.parents.get("order_id") for record in group}) > 1:
                for record in group:
                    record.conflicts.add("DUPLICATE_EXTERNAL_VOUCHER")

    def _connection_history(self):
        invoices = defaultdict(list)
        for record in self.records.values():
            if record.snapshot_connection:
                invoices[record.snapshot_connection].append(record)
        histories = {}
        for connection_id, records in sorted(self.by_connection.items()):
            root = self.records[(CONNECTION, connection_id)]
            values = root.values
            observations = [record for record in records if record.key[0] == EVIDENCE]
            trusted_guids = {_guid(record.values["observed_guid"]) for record in observations if record.verified}
            bound_guid = _guid(values["dataset_observed_guid"])
            dataset = self.datasets.get(values["dataset_id"])
            if values["dataset_id"] and (
                not dataset or dataset["mode"] != "TALLY" or not bound_guid
                or bound_guid != _guid(dataset["verified_tally_company_guid"])
                or values.get("successor_review_id") != dataset.get("tally_successor_review_id")
                or not values["dataset_verified_at"] or not values["dataset_verification_source"]
            ):
                root.conflicts.add("INCONSISTENT_BOUND_CONNECTION")
            elif dataset:
                trusted_guids.add(bound_guid)
            observed = {_guid(record.values["observed_guid"]) for record in observations
                        if record.values["decision"] in ("VERIFIED", "MISMATCH")}
            approved = invoices[connection_id]
            historical_guids = {record.snapshot_guid for record in approved if record.snapshot_guid}
            reasons = set(root.conflicts)
            candidates = trusted_guids | historical_guids | (observed - {None})
            if len(candidates) > 1:
                reasons.add("POTENTIALLY_REUSED_CONNECTION" if historical_guids else "CONFLICTING_COMPANY_OBSERVATIONS")
            if any(record.conflicts for record in records if record.key != root.key):
                reasons.add("INCONSISTENT_ACCOUNTING_RELATIONSHIP")
            if any(record.conflicts for record in approved):
                reasons.add("INCONSISTENT_FROZEN_INVOICE_EVIDENCE")
            verified_ledgers = {record.parents.get("snapshot_ledger_id") for record in approved if record.snapshot_guid}
            covered = True
            for record in records:
                label = record.key[0]
                if label in NONFINANCIAL or label == CONNECTION or record.key in verified_ledgers:
                    continue
                if label != INVOICE_JOB or not self._job_agrees(record):
                    covered = False
            if reasons:
                state = "CONFLICT"
            elif dataset:
                state = "ALREADY_ATTRIBUTED"
            elif not trusted_guids:
                state = "INSUFFICIENT_EVIDENCE"
                reasons.add("MISSING_GUID_EVIDENCE" if _guid(values["external_id"]) else "UNVERIFIED_LEGACY_ALIAS")
            elif not covered or not historical_guids:
                state = "INSUFFICIENT_EVIDENCE"
                reasons.add("HISTORICAL_COMPANY_COVERAGE_MISSING")
            else:
                state = "DETERMINISTIC"
                reasons.add("VERIFIED_SINGLE_COMPANY_HISTORY")
            histories[connection_id] = {
                "connection_id": connection_id, "dataset_id": values["dataset_id"] if dataset else None,
                "retired": values["retired_at"] is not None,
                "classification": state, "reasons": sorted(reasons),
                "verified_guid": next(iter(trusted_guids)) if len(trusted_guids) == 1 else None,
                "external_identity_fingerprint": canonical_digest(values["external_id"]),
                "display_name_fingerprint": canonical_digest(values["name"]),
                "evidence_ids": sorted(record.key[1] for record in observations),
                "trusted_evidence_ids": sorted(record.key[1] for record in observations if record.verified),
                "historical_invoice_ids": sorted(record.key[1] for record in approved if record.snapshot_guid),
                "counts_by_model": dict(Counter(record.key[0] for record in records)),
            }
            if len(candidates) > 1:
                root.conflicts.update(reasons & {"POTENTIALLY_REUSED_CONNECTION", "CONFLICTING_COMPANY_OBSERVATIONS"})
        return histories

    def _job_agrees(self, record):
        invoice = self.records.get(record.parents.get("invoice_id"))
        snapshot = record.values["invoice_snapshot"]
        if not isinstance(snapshot, dict):
            record.review.add("UNINTERPRETABLE_JOB_SNAPSHOT")
            return False
        keys = ("invoice_id", "customer_id", "original_order_id", "dispatch_order_id",
                "connection_id", "ledger_id", "tally_company_guid")
        if invoice and invoice.snapshot_guid:
            frozen = invoice.values["approved_tally_snapshot"]
            if any(key in snapshot and snapshot[key] != frozen[key] for key in keys):
                record.conflicts.add("INVOICE_JOB_SNAPSHOT_CONFLICT")
                return False
            return (invoice.snapshot_connection == record.connection_id and all(key in snapshot for key in keys)
                    and record.parents.get("ledger_id") == invoice.parents.get("snapshot_ledger_id")
                    and not record.conflicts)
        if snapshot.get("connection_id") not in (None, record.connection_id):
            record.conflicts.add("INVOICE_JOB_SNAPSHOT_CONFLICT")
        return False

    def _components(self):
        """Document components share commercial roots, never a common connection or agent."""
        adjacency = defaultdict(set)
        for record in self.records.values():
            label, _ = record.key
            if label not in (CUSTOMER, ORDER, INVOICE, LEDGER, INVOICE_JOB, LEDGER_JOB,
                            ORDER_ITEM, ORDER_LOG, "orders.UserViewedOrder", "orders.DispatchInvoiceAudit",
                            "tally.TallyInvoiceSyncAction", "tally.TallyLedgerSyncAction"):
                continue
            for parent in record.parents.values():
                if parent in self.records and parent[0] in (CUSTOMER, ORDER, INVOICE, INVOICE_JOB, LEDGER_JOB):
                    adjacency[record.key].add(parent)
                    adjacency[parent].add(record.key)
        for record in self.records.values():
            if record.key[0] == CUSTOMER and (ledger := record.parents.get("tally_ledger_id")) in self.records:
                adjacency[record.key].add(ledger)
                adjacency[ledger].add(record.key)
        remaining = set(self.records)
        for key in sorted(self.records):
            if key not in remaining:
                continue
            members = []
            stack = [key]
            remaining.remove(key)
            while stack:
                current = stack.pop()
                members.append(current)
                for adjacent in adjacency[current]:
                    if adjacent in remaining:
                        remaining.remove(adjacent)
                        stack.append(adjacent)
            yield [self.records[member] for member in sorted(members)]

    def _classify(self, members, histories):
        conflicts = set().union(*(member.conflicts for member in members))
        review = set().union(*(member.review for member in members))
        roots = [member for member in members if member.key[0] in ROOTS]
        dataset_ids = {member.values["dataset_id"] for member in roots if member.values["dataset_id"]}
        connection_ids = {cid for member in members for cid in (member.connection_id, member.snapshot_connection) if cid}
        guid_values = {member.snapshot_guid for member in members if member.snapshot_guid}
        for member in members:
            if member.key[0] == CUSTOMER:
                ledger_keys = self.reverse_ledgers[member.key] | {member.parents.get("tally_ledger_id")}
                connection_ids.update(self.records[key].connection_id for key in ledger_keys
                                      if key in self.records and self.records[key].connection_id)
                if len(ledger_keys - {None}) > 1:
                    ledgers = [self.records[key] for key in ledger_keys if key in self.records]
                    ledger_guids = {_guid(ledger.values["external_id"]) for ledger in ledgers}
                    if (len(ledgers) != len(ledger_keys - {None}) or len(ledger_guids) != 1
                            or None in ledger_guids or len({ledger.connection_id for ledger in ledgers}) != len(ledgers)):
                        conflicts.add("INCONSISTENT_CUSTOMER_LEDGER_LINKS")
            if member.key[0] == INVOICE_JOB:
                self._job_agrees(member)
                conflicts.update(member.conflicts)
                review.update(member.review)
        linked_histories = [histories[cid] for cid in sorted(connection_ids) if cid in histories]
        successive_connections = (len(linked_histories) == len(connection_ids)
                                  and all(h["classification"] == "ALREADY_ATTRIBUTED" for h in linked_histories)
                                  and len({(h["dataset_id"], h["verified_guid"]) for h in linked_histories}) == 1
                                  and sum(not h["retired"] for h in linked_histories) <= 1)
        if (len(connection_ids) > 1 and not successive_connections) or len(guid_values) > 1:
            conflicts.add("CONFLICTING_ACCOUNTING_IDENTITY")
        history = linked_histories[0] if linked_histories and (len(connection_ids) == 1 or successive_connections) else None
        if history and guid_values and history["verified_guid"] and history["verified_guid"] not in guid_values:
            conflicts.add("FROZEN_COMPANY_GUID_CONFLICT")
        if history and set(history["reasons"]) & {"POTENTIALLY_REUSED_CONNECTION", "CONFLICTING_COMPANY_OBSERVATIONS"}:
            conflicts.add("UNSAFE_CONNECTION_IDENTITY")
        if history and history["dataset_id"]:
            dataset_ids.add(history["dataset_id"])
        if len(dataset_ids) > 1:
            conflicts.add("CONFLICTING_EXISTING_DATASETS")
        dataset_id = next(iter(dataset_ids)) if len(dataset_ids) == 1 else None
        dataset = self.datasets.get(dataset_id)
        if dataset and dataset["mode"] == "STANDALONE" and connection_ids:
            conflicts.add("STANDALONE_ACCOUNTING_CONFLICT")
        if dataset and dataset["mode"] == "TALLY" and (
            (guid_values and _guid(dataset["verified_tally_company_guid"]) not in guid_values)
            or (history and history["verified_guid"] and history["verified_guid"] != _guid(dataset["verified_tally_company_guid"]))
        ):
            conflicts.add("DATASET_GUID_CONFLICT")
        if conflicts:
            return "CONFLICT", conflicts | review, {"kind": "MANUAL_REVIEW"}
        if roots and dataset and all(member.values["dataset_id"] == dataset_id for member in roots) and not review:
            return "ALREADY_ATTRIBUTED", {"EXISTING_OWNERSHIP"}, {"kind": "EXISTING_DATASET", "dataset_id": dataset_id}
        if len(members) == 1 and not review and not connection_ids:
            audit = members[0]
            if (audit.key[0] == "tally.TallyManagementAudit" and audit.has_explicit_tenant
                    and audit.values["action"] in STANDALONE_LIFECYCLE_AUDITS
                    and set(audit.parents) <= {"company_id", "actor_id"}):
                return "INSUFFICIENT_EVIDENCE", {"LIFECYCLE_AUDIT_ONLY"}, {"kind": "INHERITED_ONLY"}
        if len(members) == 1 and members[0].key[0] in NONFINANCIAL:
            return "INSUFFICIENT_EVIDENCE", {"TECHNICAL_EVIDENCE_ONLY"}, {"kind": "INHERITED_ONLY"}
        if not roots and dataset and history and history["classification"] == "ALREADY_ATTRIBUTED" and not review:
            return "ALREADY_ATTRIBUTED", {"INHERITED_CONNECTION_OWNERSHIP"}, {"kind": "EXISTING_DATASET", "dataset_id": dataset_id}
        if dataset and dataset["mode"] == "STANDALONE" and not review and not connection_ids:
            return "DETERMINISTIC", {"EXISTING_STANDALONE_ROOT"}, {"kind": "EXISTING_DATASET", "dataset_id": dataset_id}
        if history:
            orders = [member for member in members if member.key[0] == ORDER]
            if any(not self.invoices_by_order[member.key] for member in orders):
                review.add("ORDER_WITHOUT_HISTORICAL_ACCOUNTING_EVIDENCE")
            if any(member.key[0] == CUSTOMER and not (
                member.values["source"] == "TALLY" and member.values["tally_synced_at"]
                and member.parents.get("tally_ledger_id") in self.records and guid_values
            ) for member in members):
                review.add("CUSTOMER_IMPORT_NOT_CORROBORATED")
            if any(member.key[0] == INVOICE and not member.snapshot_guid and not member.values["dataset_id"] for member in members):
                review.add("INVOICE_WITHOUT_HISTORICAL_ACCOUNTING_EVIDENCE")
            if history["classification"] in ("DETERMINISTIC", "ALREADY_ATTRIBUTED") and not review:
                guid = history["verified_guid"]
                destinations = ([history["dataset_id"]] if history["dataset_id"] else
                                [pk for pk, row in self.datasets.items() if _guid(row["verified_tally_company_guid"]) == guid])
                if len(destinations) == 1:
                    return "DETERMINISTIC", {"CORROBORATED_TALLY_HISTORY"}, {
                        "kind": "EXISTING_DATASET", "dataset_id": destinations[0]}
                if not destinations:
                    return "DETERMINISTIC", {"CORROBORATED_TALLY_HISTORY"}, {"kind": "PROPOSED_TALLY_DATASET", "company_guid": guid}
                review.add("UNRESOLVED_TALLY_SOURCE_GENERATION")
            review.update(history["reasons"])
        review.add("NO_SAFE_HISTORICAL_DESTINATION")
        return "INSUFFICIENT_EVIDENCE", review, {"kind": "MANUAL_REVIEW"}

    def _cutover_findings(self, record):
        label, _ = record.key
        values = record.values
        status = values.get("status")
        cases = {
            ORDER: ORDER_SWITCH_REASONS.get(status),
            INVOICE: "UNAPPROVED_INVOICE" if values.get("review_status") not in (None, "APPROVED") else None,
            RUN: "ACTIVE_MASTER_SYNC" if status == "RUNNING" else None,
            "tally.TallySyncRequest": "OPEN_MASTER_SYNC_REQUEST" if status in ("QUEUED", "CLAIMED") else None,
            LEDGER_JOB: "UNRESOLVED_LEDGER_JOB" if status not in SETTLED_LEDGER_JOB_STATES else None,
            INVOICE_JOB: "UNRESOLVED_INVOICE_JOB" if unfinished_invoice_job(status, values.get("invoice_snapshot")) else None,
            ORDER_LOG: "PARTIAL_DISPATCH_HISTORY" if values.get("action") == "PARTIAL_DISPATCH" else None,
        }
        if cases.get(label):
            category = "informational" if label == ORDER_LOG else "company_switch"
            self.readiness[category].add((cases[label], record.key))
        if label == ORDER_ITEM and 0 < values["packed_quantity"] < values["quantity"]:
            parent = self.records.get(record.parents.get("order_id"))
            if parent and parent.values["status"] in ("PENDING", "PACKED", "EDITING"):
                self.readiness["company_switch"].add(("PARTIALLY_PACKED_ORDER", parent.key))
        if label == ORDER and (parent := self.records.get(record.parents.get("split_from_id"))):
            if status in ("PENDING", "PACKED", "EDITING", "DRAFT"):
                if parent.values["status"] == "DISPATCHED":
                    self.readiness["company_switch"].add(("PARTIALLY_DISPATCHED_ORDER", parent.key))
        if ((label == INVOICE_JOB and (values["voucher_state"] == "OPTIONAL_PENDING" or status == "OPTIONAL_PENDING"))
                or (label == VOUCHER and values["is_optional"] and not values["is_cancelled"])):
            self.readiness["company_switch"].add(("OPTIONAL_VOUCHER_REVIEW", record.key))
        observation_review = label == INVOICE_JOB and (values["reconciliation_details"] or {}).get("review_observation")
        if observation_review:
            self.readiness["company_switch"].add(("VOUCHER_OBSERVATION_REVIEW", record.key))
        if label == INVOICE_JOB and not observation_review and (
            status == "NEEDS_REVIEW" or values["error_code"] == "OUTCOME_UNKNOWN"
            or values["reconciliation_status"] == "REQUIRED"
            or (status in ("SYNCED", "OPTIONAL_PENDING") and values["voucher_state"] == "UNKNOWN")
        ):
            self.readiness["company_switch"].add(("UNKNOWN_VOUCHER_OUTCOME", record.key))
        if label == "tally.TallyCustomerOutstanding":
            self.readiness["informational"].add(("OUTSTANDING_BALANCE_RECORD", record.key))

    def _preservation(self, records):
        roots = {label: [] for label in sorted(ROOTS)}
        snapshots = []
        job_states = []
        for record in records:
            if record.key[0] in ROOTS:
                roots[record.key[0]].append(record.key[1])
            if record.key[0] == INVOICE:
                snapshots.append({
                    "invoice_id": record.key[1],
                    "approved_snapshot_sha256": canonical_digest(record.values["approved_tally_snapshot"]),
                    "item_snapshot_sha256": canonical_digest(record.values["item_snapshot"]),
                    "invoice_business_sha256": canonical_digest({
                        name: record.values[name] for name in INVOICE_BUSINESS_FIELDS
                    }),
                })
            if record.key[0] in ALL_HISTORY - {VOUCHER, OUTSTANDING}:
                job_states.append({"record": list(record.key), "status": record.values["status"]})
        summary = {
            "root_ids": roots, "invoice_snapshots": snapshots, "job_states": job_states,
            "relationship_sha256": canonical_digest([(record.key, record.parents) for record in records]),
            "permanent_counts": {label: len(rows) for label, rows in self.permanent.items()},
            "permanent_inventory_and_assignments_sha256": canonical_digest(self.permanent),
            "commercial_counts": dict(Counter(record.key[0] for record in records)),
        }
        return {**summary, "checkpoint_digest": canonical_digest(summary)}

    def manifest(self):
        self._validate_edges()
        histories = self._connection_history()
        components = []
        entries = []
        for members in self._components():
            keys = [member.key for member in members]
            component_id = canonical_digest(keys)
            classification, reasons, destination = self._classify(members, histories)
            components.append({
                "id": component_id, "classification": classification, "reason_codes": sorted(reasons),
                "destination": destination, "member_count": len(members),
            })
            for record in members:
                label, pk = record.key
                current_dataset = record.values.get("dataset_id")
                if label not in ROOTS and record.connection_id:
                    current_dataset = histories[record.connection_id]["dataset_id"]
                self._cutover_findings(record)
                if classification == "CONFLICT" or (
                    classification == "INSUFFICIENT_EVIDENCE" and destination["kind"] == "MANUAL_REVIEW"
                ):
                    self.readiness["attribution"].add((
                        "OWNERSHIP_CONFLICT" if classification == "CONFLICT" else "UNREVIEWED_OWNERSHIP", record.key,
                    ))
                # The source values are allowlisted in historical_sources. Only
                # the digest and sanitized parent references leave the service.
                private_non_ownership = {
                    INVOICE: {"item_snapshot", *INVOICE_BUSINESS_FIELDS}, ORDER_LOG: {"details"},
                }.get(label, ())
                values = {name: value for name, value in record.values.items()
                          if name not in record.parents and name not in private_non_ownership}
                entries.append({
                    "model": label, "id": pk, "component_id": component_id,
                    "existing_owner": {
                        "brand_id": self.brand["pk"] if record.has_explicit_tenant else None,
                        "basis": "EXPLICIT_BRAND" if record.has_explicit_tenant else "SCOPED_RELATIONSHIPS",
                    },
                    "existing_dataset_id": current_dataset if current_dataset in self.datasets else None,
                    "related_parents": {name: list(parent) for name, parent in record.parents.items()},
                    "destination": destination,
                    "reason_codes": sorted(record.conflicts | record.review or reasons),
                    "classification": classification,
                    "evidence_level": (
                        "CONFLICTING" if classification == "CONFLICT" else
                        "VERIFIED" if record.verified or classification == "ALREADY_ATTRIBUTED" else
                        "CORROBORATED" if classification == "DETERMINISTIC" else "INSUFFICIENT"
                    ),
                    "evidence_fingerprint": canonical_digest({
                        "values": values, "parents": record.parents, "component_reasons": sorted(reasons),
                        "destination": destination,
                    }),
                })
        if self.redacted:
            self.readiness["attribution"].add(("FOREIGN_RELATIONSHIPS_REDACTED", None))
        self.readiness["production"].add(("CLIENT_COMPATIBILITY_EVIDENCE_UNAVAILABLE", None))
        self.readiness["production"].add(("LIVE_TALLY_EVIDENCE_OUTSIDE_ANALYSIS_SCOPE", None))
        readiness = {
            category: [{"code": code, "record": list(key) if key else None} for code, key in sorted(self.readiness[category], key=str)]
            for category in ("attribution", "company_switch", "production", "informational")
        }
        entries.sort(key=lambda entry: (entry["model"], entry["id"]))
        evidence = {
            "manifest_schema_version": SCHEMA_VERSION, "analyzer_version": ANALYZER_VERSION,
            "purpose": "READ_ONLY_DESCRIPTIVE_DRY_RUN", "brand_id": self.brand["pk"],
            "workspace_revision": self.brand["workspace_revision"], "first_managed_at": self.brand["first_managed_at"],
            "brand_is_active": self.brand["is_active"], "datasets": list(self.datasets.values()),
            "connection_histories": list(histories.values()), "components": components,
            "records": entries, "readiness": readiness,
            "counts": {
                "by_model": dict(Counter(entry["model"] for entry in entries)),
                "by_destination": dict(Counter(entry["destination"]["kind"] for entry in entries)),
                "by_classification": dict(Counter(entry["classification"] for entry in entries)),
                "conflicts": sum(entry["classification"] == "CONFLICT" for entry in entries),
                "ambiguous": sum(entry["destination"]["kind"] == "MANUAL_REVIEW" and
                                 entry["classification"] == "INSUFFICIENT_EVIDENCE" for entry in entries),
                "redacted_foreign_records": len(self.redacted),
                "blockers": {category: len(items) for category, items in readiness.items() if category != "informational"},
            },
        }
        preservation = self._preservation([self.records[key] for key in sorted(self.records)])
        return json.loads(_canonical_json({
            **evidence, "manifest_digest": canonical_digest(evidence), "preservation": preservation,
        }))


def validate_historical_manifest(*, actor_id, brand_id, previous):
    """Re-read current evidence and report drift. This result cannot authorize an execution."""
    if previous.get("brand_id") != brand_id:
        raise PermissionDenied("Historical manifest Brand does not match the authorized Brand.")
    current = analyze_historical_ownership(actor_id=actor_id, brand_id=brand_id)
    old_evidence = {key: value for key, value in previous.items() if key not in ("manifest_digest", "preservation")}
    if (previous.get("manifest_schema_version") != SCHEMA_VERSION
            or previous.get("analyzer_version") != ANALYZER_VERSION
            or set(old_evidence) != set(current) - {"manifest_digest", "preservation"}
            or canonical_digest(old_evidence) != previous.get("manifest_digest")):
        return {"stale": True, "reason_codes": ["UNRECOGNIZED_OR_INVALID_MANIFEST"]}

    def indexed(manifest):
        return {(row["model"], row["id"]): row for row in manifest["records"]}

    old, new = indexed(previous), indexed(current)
    added = sorted(new.keys() - old.keys())
    removed = sorted(old.keys() - new.keys())
    changed = sorted(key for key in old.keys() & new.keys() if old[key] != new[key])
    checkpoint = previous.get("preservation", {})
    checkpoint_data = {key: value for key, value in checkpoint.items() if key != "checkpoint_digest"}
    preservation_changed = (canonical_digest(checkpoint_data) != checkpoint.get("checkpoint_digest")
                            or checkpoint.get("checkpoint_digest") != current["preservation"]["checkpoint_digest"])
    reasons = []
    for condition, code in (
        (added, "RECORDS_ADDED"), (removed, "RECORDS_REMOVED"), (changed, "RECORD_EVIDENCE_CHANGED"),
        (any(old[key]["related_parents"] != new[key]["related_parents"] for key in changed), "PARENT_RELATIONSHIP_CHANGED"),
        (any(label in (CHALLENGE, EVIDENCE) for label, _ in added + removed + changed), "COMPANY_EVIDENCE_CHANGED"),
        (previous["workspace_revision"] != current["workspace_revision"], "WORKSPACE_REVISION_CHANGED"),
        (previous["datasets"] != current["datasets"], "DATASET_STATE_CHANGED"),
        (previous["connection_histories"] != current["connection_histories"], "CONNECTION_HISTORY_CHANGED"),
        (preservation_changed, "PRESERVATION_CHECKPOINT_CHANGED"),
    ):
        if condition:
            reasons.append(code)
    stale = previous["manifest_digest"] != current["manifest_digest"]
    return {
        "stale": stale, "preservation_changed": preservation_changed,
        "reason_codes": reasons or (["MANIFEST_EVIDENCE_CHANGED"] if stale else []),
        "added": [list(key) for key in added], "removed": [list(key) for key in removed],
        "changed": [list(key) for key in changed], "current_manifest_digest": current["manifest_digest"],
    }
