import asyncio
import logging
import uuid
from itertools import batched
from contextlib import contextmanager
from contextvars import ContextVar

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from django.conf import settings
from django.db import connection, transaction

from .models import PendingPublicationChanges, SyncChange, SyncSequence

logger = logging.getLogger(__name__)

SCHEMA_VERSION = 1
COMMERCIAL_ENTITIES = ("customer", "order", "order_customer_label", "invoice", "financial", "tally_status", "supplier", "ledger_group", "ledger_master",
                       "voucher_summary", "tally_configuration", "order_read")
TRANSACTIONAL_ENTITIES = (*COMMERCIAL_ENTITIES, "agent", "agent_label", "item", "item_variant", "inventory", "catalogue_access", "workspace",
                          "item_category", "transport")
_publication_changes = ContextVar("published_customer_changes", default=None)
_deferred_changes = ContextVar("deferred_publication_changes", default=None)


def company_key(value):
    return int(value or 0)


def group_name(company_id):
    return f"sync.company.{company_key(company_id)}"


def agent_group_name(agent_id):
    return f"sync.agent.{int(agent_id)}"


def audience_groups(company_id, scope):
    groups = [group_name(company_id)]
    if scope and scope.startswith("agent:"):
        groups.append(agent_group_name(scope.split(":", 1)[1]))
    return groups


def cursor_bounds(company_id):
    row = SyncSequence.objects.filter(company_id=company_key(company_id)).values_list(
        "pruned_through_seq", "next_seq"
    ).first()
    return (row[0], row[1] - 1) if row else (0, 0)


def tail_cursor(company_id):
    return cursor_bounds(company_id)[1]


def pruned_through(company_id):
    return cursor_bounds(company_id)[0]


def event_payload(change):
    return {
        "schema": SCHEMA_VERSION,
        "event_id": str(change.event_id),
        "company_id": change.company_id,
        "sequence": change.seq,
        "cursor": change.seq,
        "entity": change.entity,
        "entity_id": change.entity_id,
        "action": change.action,
        "version": change.version,
        "scope": change.scope,
        "occurred_at": change.occurred_at.isoformat(),
    }


def publish_change(change):
    layer = get_channel_layer()
    if layer is None:
        return
    message = {"type": "sync.event", "payload": event_payload(change), "commercial_scope": change.commercial_scope}
    groups = audience_groups(change.company_id, change.scope)

    async def _send():
        await asyncio.gather(*(layer.group_send(group, message) for group in groups))

    try:
        async_to_sync(_send)()
    except Exception:
        # Realtime is an optimization; the durable change log is the source of truth.
        logger.exception("Failed to publish sync change %s", change.pk)


def publish_changes(changes):
    if len(changes) == 1:
        publish_change(changes[0])
        return
    layer = get_channel_layer()
    if layer is None or not changes:
        return

    async def send():
        for batch in batched(changes, 100):
            await layer.group_send(group_name(batch[0].company_id), {
                "type": "sync.batch",
                "events": [{"payload": event_payload(change), "commercial_scope": change.commercial_scope}
                           for change in batch],
            })

    try:
        async_to_sync(send)()
    except Exception:
        logger.exception("Failed to notify clients of committed sync changes through %s", changes[-1].seq)


def _append_changes(company_id, entries):
    pending = PendingPublicationChanges.objects.filter(company_id=company_id)
    with transaction.atomic():
        row, _ = SyncSequence.objects.get_or_create(company_id=company_id)
        row = SyncSequence.objects.select_for_update().get(pk=row.pk)
        batches = list(pending.order_by("pk"))
        queued = [entry for batch in batches for entry in batch.entries]
        if not queued and not entries:
            return []
        changes = []
        for offset, entry in enumerate([*queued, *entries]):
            seq = row.next_seq + offset
            changes.append({**entry, "company_id": company_id, "seq": seq, "version": entry["version"] or seq})
        row.next_seq += len(changes)
        row.save(update_fields=["next_seq"])
        if len(changes) == 1:
            changes = [SyncChange.objects.create(**changes[0])]
        elif batches:
            try:
                with transaction.atomic():
                    changes = SyncChange.objects.bulk_create([SyncChange(**entry) for entry in changes], batch_size=300)
            except Exception:
                logger.exception("Failed to append publication changes for %s in bulk", company_id)
                changes = [SyncChange.objects.create(**entry) for entry in changes]
        else:
            changes = SyncChange.objects.bulk_create([SyncChange(**entry) for entry in changes], batch_size=300)
        if batches:
            pending.filter(pk__in=[batch.pk for batch in batches]).delete()
        transaction.on_commit(lambda: publish_changes(changes), robust=True)
    return changes[len(queued):]


def flush_publication_changes(company_id):
    if PendingPublicationChanges.objects.filter(company_id=company_id).exists():
        _append_changes(company_id, [])


@contextmanager
def defer_publication_changes(company_id):
    # Save with publication and allocate feed cursors only after the publication commits.
    entries = []
    token = _deferred_changes.set((company_id, entries))
    try:
        yield
    finally:
        _deferred_changes.reset(token)
    if entries and not (connection.in_atomic_block and transaction.get_rollback()):
        PendingPublicationChanges.objects.create(company_id=company_id, entries=entries)
        transaction.on_commit(lambda: flush_publication_changes(company_id), robust=True)


def _record_changes(company_id, entries):
    deferred = _deferred_changes.get()
    if deferred is not None and deferred[0] == company_id:
        deferred[1].extend(entries)
        return None
    return _append_changes(company_key(company_id), entries)[0]


@contextmanager
def batch_customer_publication_changes(company_id, dataset_id):
    """Append the existing customer signal events in their original order at publication."""
    entries = []
    token = _publication_changes.set((company_id, dataset_id, entries))
    try:
        yield
    finally:
        _publication_changes.reset(token)
    if not entries:
        return
    try:
        _record_changes(company_id, entries)
    except Exception:
        if connection.in_atomic_block:
            # Match record_change: publication and its durable changes must commit together.
            raise
        # Autocommit callers can only attempt the existing best-effort fallback.
        logger.exception("Failed to append batched customer changes for %s", company_id)
        for entry in entries:
            try:
                _record_changes(company_id, [entry])
            except Exception:
                logger.exception("Failed to record customer change %s/%s", company_id, entry["entity_id"])


def record_change(company_id, entity, entity_id, action, scope="company", version=None, *, dataset_id=None):
    """Append a durable change row; sequence allocation serializes commit order."""
    if settings.TALLY_SYNTHETIC_INCIDENTS_ENABLED and company_id:
        from apps.tally.incidents import note_sync_change

        note_sync_change(company_id, entity, entity_id, dataset_id)
    try:
        commercial_scope = None
        if entity in COMMERCIAL_ENTITIES:
            from apps.business.datasets import operating_context

            context = operating_context(company_id)
            commercial_scope = f"dataset:{dataset_id}" if dataset_id is not None else "legacy"
            if context.managed:
                commercial_scope += f"@{context.revision}"
        entry = {"event_id": str(uuid.uuid4()), "entity": entity, "entity_id": str(entity_id), "action": action,
                 "version": version, "scope": scope or "company", "commercial_scope": commercial_scope}
        batch = _publication_changes.get()
        if batch is not None and entity in ("customer", "order_customer_label") and batch[:2] == (company_id, dataset_id):
            batch[2].append(entry)
            return None
        return _record_changes(company_id, [entry])
    except Exception:
        if connection.in_atomic_block and entity in TRANSACTIONAL_ENTITIES:
            # The caller still owns the business transaction and can roll it back with the feed.
            raise
        logger.exception(
            "Failed to record sync change %s/%s/%s", company_id, entity, entity_id
        )
        return None
