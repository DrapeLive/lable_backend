import asyncio
import time
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from random import uniform
from urllib.parse import parse_qs

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from django.conf import settings
from apps.accounts.authentication import active_access
from apps.accounts.firebase_identity import FirebaseUnavailable
from apps.accounts.identity import credential_is_current

from .events import COMMERCIAL_ENTITIES, flush_publication_changes, group_name, tail_cursor
from .models import SyncChange
from .tickets import redeem_ticket
from .visibility import visible_changes

CLOSE_UNAUTHORIZED = 4401
CLOSE_DISABLED = 4403
CLOSE_ORIGIN = 4404
CLOSE_STALE = 4408

# Keep connection and heartbeat checks off the single shared sync executor.
_connection_lookup = partial(
    database_sync_to_async, thread_sensitive=False,
    executor=ThreadPoolExecutor(max_workers=4, thread_name_prefix="stockflow-sync"),
)


@_connection_lookup
def _identity(ticket):
    session = redeem_ticket(ticket)
    if session is None:
        return None
    user, session_until, access_session, credential = session
    if user.role == "SUB_ADMIN":
        return None
    if user.brand_id and not user.brand.is_active:
        return None
    from apps.agents.models import Agent
    from apps.business.datasets import actor_context

    agent = Agent.objects.filter(user=user, is_active=True).only("id").first()
    return {
        "user_id": user.id,
        "role": user.role,
        "company_id": user.brand_id or 0,
        "is_superuser": user.is_superuser,
        "agent_id": agent.id if agent else None,
        "is_active": user.is_active,
        "workspace": actor_context(user).event_scope or "closed",
        "session_until": session_until,
        "access_session": access_session,
        "credential": credential,
    }


@_connection_lookup
def _cursor(company_id):
    flush_publication_changes(company_id)
    return tail_cursor(company_id)


def _current(user, identity):
    try:
        return credential_is_current(user, identity.get("credential", {}))
    except FirebaseUnavailable:
        return False


@_connection_lookup
def _commercial_delivery(identity, payload, scope):
    from django.contrib.auth import get_user_model
    from apps.agents.models import Agent
    from apps.business.datasets import actor_context

    if time.time() >= identity.get("session_until", float("inf")) or not active_access(identity.get("access_session")):
        return None
    user = get_user_model().objects.filter(pk=identity["user_id"], role=identity["role"], is_active=True).first()
    if user is None or user.brand_id != identity["company_id"] or not _current(user, identity):
        return None
    context = actor_context(user)
    if (context.event_scope or "closed") != identity["workspace"]:
        return None
    if not scope or scope != context.event_scope:
        return False
    agent_id = Agent.objects.filter(user=user, is_active=True).values_list("pk", flat=True).first()
    events = SyncChange.objects.filter(
        company_id=user.brand_id, seq=payload["sequence"], commercial_scope=scope,
        entity=payload["entity"], entity_id=payload["entity_id"], event_id=payload["event_id"],
    )
    return visible_changes(events, user, agent_id, context).exists()


@_connection_lookup
def _live_identity(identity, *, check_workspace=False):
    from django.contrib.auth import get_user_model
    from apps.business.datasets import actor_context

    if time.time() >= identity.get("session_until", float("inf")) or not active_access(identity.get("access_session")):
        return False
    user = get_user_model().objects.filter(
        pk=identity["user_id"], brand_id=identity["company_id"] or None, role=identity["role"], is_active=True,
    ).first()
    if user is None or not _current(user, identity):
        return False
    if user.role == "AGENT" and not (
        getattr(user, "agent", None) and user.agent.is_active and user.agent.pk == identity["agent_id"]
    ):
        return False
    return not check_workspace or (actor_context(user).event_scope or "closed") == identity["workspace"]


def _origin_allowed(origin):
    if not origin:
        return True
    allowed = getattr(settings, "SYNC_ALLOWED_ORIGINS", None)
    if not allowed:
        return True
    return origin in allowed


class SyncConsumer(AsyncJsonWebsocketConsumer):
    async def connect(self):
        if not settings.SYNC_REALTIME_ENABLED:
            await self.close(code=CLOSE_DISABLED)
            return

        headers = dict(self.scope.get("headers") or [])
        origin = headers.get(b"origin", b"").decode() if headers else ""
        if not _origin_allowed(origin):
            await self.close(code=CLOSE_ORIGIN)
            return

        raw_query = self.scope.get("query_string", b"").decode()
        query = parse_qs(raw_query)
        ticket = (query.get("ticket") or [None])[0]
        self.hints_only = query.get("mode") == ["hint"]
        identity = await _identity(ticket)
        if identity is None:
            await self.close(code=CLOSE_UNAUTHORIZED)
            return
        if identity["role"] == "AGENT" and not identity["company_id"]:
            await self.close(code=CLOSE_UNAUTHORIZED)
            return

        self.identity = identity
        self.company_id = identity["company_id"]
        groups = [group_name(self.company_id)]
        self.joined_groups = groups
        for group in groups:
            await self.channel_layer.group_add(group, self.channel_name)

        await self.accept()
        self._last_pong = time.monotonic()
        self._heartbeat = asyncio.create_task(self._heartbeat_loop())
        await self.send_json(
            {
                "type": "sync.ready",
                "schema": 1,
                "company_id": self.company_id,
                "cursor": await _cursor(self.company_id),
                "workspace": identity.get("workspace", "closed"),
                "heartbeat_seconds": settings.SYNC_HEARTBEAT_SECONDS,
            }
        )

    async def disconnect(self, close_code):
        task = getattr(self, "_heartbeat", None)
        if task is not None:
            task.cancel()
        for group in getattr(self, "joined_groups", []):
            try:
                await self.channel_layer.group_discard(group, self.channel_name)
            except Exception:
                pass

    async def _heartbeat_loop(self):
        interval = settings.SYNC_HEARTBEAT_SECONDS
        timeout = settings.SYNC_HEARTBEAT_TIMEOUT_SECONDS
        # A batch of connections should not revalidate authorization at the same instant.
        delay = uniform(interval / 2, interval)
        try:
            while True:
                await asyncio.sleep(delay)
                delay = interval
                if time.monotonic() - self._last_pong > timeout or time.time() >= self.identity.get("session_until", float("inf")):
                    await self.close(code=CLOSE_STALE)
                    return
                if not await _live_identity(self.identity, check_workspace=True):
                    await self.close(code=CLOSE_STALE)
                    return
                await self.send_json({"type": "ping", "ts": int(time.time()), "cursor": await _cursor(self.company_id)})
        except asyncio.CancelledError:
            return

    async def receive_json(self, content, **kwargs):
        kind = content.get("type") if isinstance(content, dict) else None
        if kind == "pong":
            self._last_pong = time.monotonic()
        elif kind == "ping":
            await self.send_json({"type": "pong", "ts": int(time.time())})

    async def sync_event(self, event):
        payload = event["payload"]
        if payload["company_id"] != self.company_id:
            return
        if payload["entity"] == "workspace":
            if not await _live_identity(self.identity, check_workspace=True):
                await self.close(code=CLOSE_STALE)
            return
        if self.hints_only:
            if not await _live_identity(self.identity, check_workspace=True):
                await self.close(code=CLOSE_STALE)
                return
            await self.send_json({"type": "sync.hint", "cursor": payload["sequence"]})
            return
        if payload["entity"] in COMMERCIAL_ENTITIES:
            allowed = await _commercial_delivery(self.identity, payload, event.get("commercial_scope"))
            if allowed is None:
                await self.close(code=CLOSE_STALE)
            if not allowed:
                return
        else:
            if not await _live_identity(self.identity):
                await self.close(code=CLOSE_STALE)
                return
            if self.identity["role"] != "ADMIN" and payload["scope"] not in (
                "company", f"agent:{self.identity['agent_id']}",
            ):
                return
        await self.send_json({"type": "sync.event", **payload})

    async def sync_batch(self, event):
        if self.hints_only and all(item["payload"]["entity"] != "workspace" for item in event["events"]):
            if not await _live_identity(self.identity, check_workspace=True):
                await self.close(code=CLOSE_STALE)
                return
            await self.send_json({"type": "sync.hint", "cursor": event["events"][-1]["payload"]["sequence"]})
            return
        for item in event["events"]:
            await self.sync_event(item)
