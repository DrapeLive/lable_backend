"""End-to-end realtime-sync check against a running ASGI server.

Verifies the whole pipeline over the wire: HTTP API write -> DB commit ->
SyncChange row -> Redis channel layer -> WebSocket event -> delta endpoint,
plus tenant/agent scope isolation and reconnect recovery.

Usage (see docs/realtime-sync-e2e.md for full setup):
    python scripts/e2e_sync_check.py

Exits non-zero if any check fails. Mutates only the throwaway e2e database
configured by config.settings_e2e.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote

import aiohttp
import requests
from asgiref.sync import sync_to_async

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings_e2e")

import django  # noqa: E402

django.setup()

from django.contrib.auth import get_user_model  # noqa: E402

from apps.agents.models import Agent  # noqa: E402
from apps.business.models import Brand  # noqa: E402
from apps.items.models import Item, ItemVariant, ItemVariantSize  # noqa: E402
from apps.sync.models import SyncChange  # noqa: E402

User = get_user_model()

BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8001")
WS_URL = os.environ.get("E2E_WS", "ws://127.0.0.1:8001/ws/v1/sync/")
PASSWORD = "e2e-pass-1234"
TIMEOUT = 8.0

RESULTS: list[tuple[str, bool, str]] = []


def check(name, ok, detail=""):
    RESULTS.append((name, bool(ok), detail))
    mark = "PASS" if ok else "FAIL"
    line = f"{mark}  {name}"
    if detail and not ok:
        line += f"  [{detail}]"
    print(line)


def note(text):
    print(f"NOTE  {text}")


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def login(username):
    resp = requests.post(
        f"{BASE}/api/auth/login/",
        json={"username": username, "password": PASSWORD},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()["access"]


def get_ticket(token):
    resp = requests.post(f"{BASE}/api/sync/ws-ticket/", headers=auth(token), timeout=TIMEOUT)
    resp.raise_for_status()
    return resp.json()["ticket"]


def sync_state(token):
    resp = requests.get(f"{BASE}/api/sync/state/", headers=auth(token), timeout=TIMEOUT)
    resp.raise_for_status()
    return resp.json()


def sync_changes(token, cursor, limit=1000):
    resp = requests.get(
        f"{BASE}/api/sync/changes/?cursor={cursor}&limit={limit}",
        headers=auth(token),
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()


def seed():
    tag = uuid.uuid4().hex[:8]
    brand_a = Brand.objects.create(
        name=f"E2E A {tag}", email=f"a{tag}@e2e.test", phone="1", address_line1="x"
    )
    brand_b = Brand.objects.create(
        name=f"E2E B {tag}", email=f"b{tag}@e2e.test", phone="2", address_line1="x"
    )
    admin_a = User.objects.create_user(
        username=f"e2e_a_{tag}",
        email=f"a{tag}@e2e.test",
        password=PASSWORD,
        role="ADMIN",
        brand=brand_a,
    )
    admin_b = User.objects.create_user(
        username=f"e2e_b_{tag}",
        email=f"b{tag}@e2e.test",
        password=PASSWORD,
        role="ADMIN",
        brand=brand_b,
    )
    for admin in (admin_a, admin_b):
        admin.set_pin("1234")
        admin.save(update_fields=["pin"])
    agent1_user = User.objects.create_user(
        username=f"e2e_ag1_{tag}",
        email=f"ag1{tag}@e2e.test",
        password=PASSWORD,
        role="AGENT",
        brand=brand_a,
    )
    agent2_user = User.objects.create_user(
        username=f"e2e_ag2_{tag}",
        email=f"ag2{tag}@e2e.test",
        password=PASSWORD,
        role="AGENT",
        brand=brand_a,
    )
    agent1 = Agent.objects.create(user=agent1_user, contact="1111111111")
    agent2 = Agent.objects.create(user=agent2_user, contact="2222222222")
    return {
        "tag": tag,
        "brand_a": brand_a,
        "brand_b": brand_b,
        "admin_a": admin_a,
        "admin_b": admin_b,
        "agent1_user": agent1_user,
        "agent2_user": agent2_user,
        "agent1": agent1,
        "agent2": agent2,
    }


def _item_refs(item_id):
    item = Item.objects.get(pk=item_id)
    variant = ItemVariant.objects.filter(item_id=item_id).order_by("id").first()
    size_row = ItemVariantSize.objects.filter(item_variant_id=variant.id).order_by("id").first()
    return {
        "variant_id": variant.id,
        "size_id": size_row.id,
        "size": size_row.size,
        "display_order": variant.display_order or "",
        "qr_code": str(variant.qr_code),
    }


def _is_soft_deleted(item_id):
    return Item.objects.get(pk=item_id).is_deleted


def _durable_rows(company_id, cursor):
    return list(
        SyncChange.objects.filter(company_id=company_id, seq__gt=cursor).order_by("seq")
    )


def _item_by_name(name, brand_id):
    return Item.objects.get(name=name, brand_id=brand_id)


async def recv_msg(ws, predicate, timeout=TIMEOUT):
    """Return the first decoded JSON message matching predicate, else None."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return None
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
        except asyncio.TimeoutError:
            return None
        if msg.type != aiohttp.WSMsgType.TEXT:
            if msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                return None
            continue
        payload = json.loads(msg.data)
        if predicate(payload):
            return payload


def is_event(entity=None, entity_id=None, action=None):
    def _match(m):
        if m.get("type") != "sync.event":
            return False
        if entity is not None and m.get("entity") != entity:
            return False
        if entity_id is not None and m.get("entity_id") != str(entity_id):
            return False
        if action is not None and m.get("action") != action:
            return False
        return True

    return _match


async def drain(ws, timeout=0.4):
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        remaining = deadline - loop.time()
        if remaining <= 0:
            return
        try:
            msg = await asyncio.wait_for(ws.receive(), timeout=remaining)
        except asyncio.TimeoutError:
            return
        if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED):
            return


async def connect_ws(session, token):
    ws = await session.ws_connect(f"{WS_URL}?ticket={get_ticket(token)}")
    ready = await recv_msg(ws, lambda m: m.get("type") == "sync.ready")
    return ws, ready


def create_item(token, name):
    form = {
        "name": name,
        "price": "100.00",
        "type": "gents",
        "variants[0]display_order": "1",
        "variants[0]sizes[0]size": "M,L,XL",
        "variants[0]sizes[0]stock": "5",
    }
    return requests.post(
        f"{BASE}/api/items/",
        files={k: (None, v) for k, v in form.items()},
        headers=auth(token),
        timeout=TIMEOUT,
    )


def update_item(token, item_id, name, stock, refs):
    payload = {
        "name": name,
        "description": "e2e description",
        "price": "100.00",
        "type": "gents",
        "variants": [
            {
                "id": refs["variant_id"],
                "display_order": refs["display_order"],
                "sizes": [{"size": refs["size"], "stock": stock}],
            }
        ],
    }
    return requests.put(
        f"{BASE}/api/items/{item_id}/", json=payload, headers=auth(token), timeout=TIMEOUT
    )


async def run(fx):
    token_a = login(fx["admin_a"].username)
    token_b = login(fx["admin_b"].username)
    token_ag1 = login(fx["agent1_user"].username)
    token_ag2 = login(fx["agent2_user"].username)
    check("http_login", bool(token_a and token_b and token_ag1 and token_ag2), "login failed")

    brand_a_id = fx["brand_a"].id
    state = sync_state(token_a)
    check(
        "sync_state_company_scoped",
        state["company_id"] == brand_a_id,
        f"got {state['company_id']} want {brand_a_id}",
    )
    start_cursor = state["cursor"]

    session = aiohttp.ClientSession()
    expected: list[tuple[str, str, str]] = []
    try:
        ws_a, ready = await connect_ws(session, token_a)
        check(
            "ws_connect_with_ticket",
            ready is not None and ready.get("company_id") == brand_a_id,
            f"ready={ready}",
        )
        await drain(ws_a)

        try:
            bad = await session.ws_connect(f"{WS_URL}?ticket=garbage")
            await bad.close()
            check("ws_rejects_bad_ticket", False, "handshake unexpectedly succeeded")
        except aiohttp.WSServerHandshakeError as exc:
            check("ws_rejects_bad_ticket", exc.status in (403, 401, 400), f"status={exc.status}")

        # --- item create ----------------------------------------------------
        item_name = f"E2E Item {fx['tag']}"
        resp = create_item(token_a, item_name)
        check("api_item_create", resp.status_code == 201, f"{resp.status_code} {resp.text[:200]}")
        item_id = resp.json().get("id") if resp.ok else None
        if not item_id:
            item_id = (await sync_to_async(_item_by_name)(item_name, brand_a_id)).id
        ev = await recv_msg(ws_a, is_event("item", item_id, "created"))
        check("ws_event_item_created", ev is not None, "no item/created event")
        expected.append(("item", str(item_id), "created"))

        refs = await sync_to_async(_item_refs)(item_id)
        items_sync_before = requests.get(
            f"{BASE}/api/items/sync/", headers=auth(token_a), timeout=TIMEOUT
        ).json()["cursor"]

        # --- item update (name) ---------------------------------------------
        new_name = item_name + " Renamed"
        resp = update_item(token_a, item_id, new_name, 5, refs)
        check("api_item_update", resp.status_code == 200, f"{resp.status_code} {resp.text[:200]}")
        ev = await recv_msg(ws_a, is_event("item", item_id, "updated"))
        check("ws_event_item_updated", ev is not None, "no item/updated event")
        expected.append(("item", str(item_id), "updated"))

        # --- stock quantity change ------------------------------------------
        await drain(ws_a)
        resp = update_item(token_a, item_id, new_name, 42, refs)
        check("api_stock_change", resp.status_code == 200, f"{resp.status_code} {resp.text[:200]}")
        ev = await recv_msg(ws_a, is_event("inventory"))
        check("ws_event_stock_changed", ev is not None, "no inventory event")
        expected.append(
            ("inventory", ev["entity_id"] if ev else str(refs["size_id"]), ev["action"] if ev else "updated")
        )

        # --- item-sync delta carries the updated record ----------------------
        delta = requests.get(
            f"{BASE}/api/items/sync/?since={quote(items_sync_before)}",
            headers=auth(token_a),
            timeout=TIMEOUT,
        ).json()
        names = {row["name"] for row in delta.get("items", [])}
        check("items_delta_carries_update", new_name in names, f"names={names}")
        check(
            "items_delta_carries_stock",
            any(int(row.get("stock", -1)) == 42 for row in delta.get("stock", [])),
            f"stock={delta.get('stock')}",
        )

        # --- customer create + update ---------------------------------------
        cust_name = f"E2E Customer {fx['tag']}"
        resp = requests.post(
            f"{BASE}/api/customers/",
            json={"name": cust_name, "contact": "9000000001"},
            headers=auth(token_a),
            timeout=TIMEOUT,
        )
        cust_id = resp.json().get("id") if resp.ok else None
        check("api_customer_create", resp.status_code == 201, f"{resp.status_code} {resp.text[:200]}")
        ev = await recv_msg(ws_a, is_event("customer", cust_id))
        check("ws_event_customer_created", ev is not None and ev.get("action") == "created", f"ev={ev}")
        expected.append(("customer", str(cust_id), "created"))

        cust_name2 = cust_name + " Updated"
        resp = requests.patch(
            f"{BASE}/api/customers/{cust_id}/",
            json={"name": cust_name2},
            headers=auth(token_a),
            timeout=TIMEOUT,
        )
        check("api_customer_update", resp.status_code == 200, f"{resp.status_code} {resp.text[:200]}")
        ev = await recv_msg(ws_a, is_event("customer", cust_id, "updated"))
        check("ws_event_customer_updated", ev is not None, "no customer/updated event")
        expected.append(("customer", str(cust_id), "updated"))

        snap = requests.get(
            f"{BASE}/api/sync/snapshot/?entity=customers&limit=1000",
            headers=auth(token_a),
            timeout=TIMEOUT,
        ).json()
        check(
            "snapshot_reflects_customer_update",
            cust_name2 in {row["name"] for row in snap.get("results", [])},
            "snapshot stale",
        )

        # --- order create + status change -----------------------------------
        resp = requests.post(
            f"{BASE}/api/orders/",
            json={"customer": cust_id, "agent": fx["agent1"].id},
            headers=auth(token_a),
            timeout=TIMEOUT,
        )
        order_id = resp.json().get("id") if resp.ok else None
        check("api_order_create", resp.status_code == 201, f"{resp.status_code} {resp.text[:200]}")
        ev = await recv_msg(ws_a, is_event("order", order_id))
        check("ws_event_order_created", ev is not None and ev.get("action") == "created", f"ev={ev}")
        expected.append(("order", str(order_id), "created"))

        resp = requests.post(
            f"{BASE}/api/orders/{order_id}/add-item/",
            json={"qr_code": refs["qr_code"], "quantity": 1, "size_group": "M,L,XL"},
            headers=auth(token_a),
            timeout=TIMEOUT,
        )
        check("api_order_add_item", resp.status_code in (200, 201), f"{resp.status_code} {resp.text[:200]}")
        await recv_msg(ws_a, is_event("order", order_id), timeout=2.0)

        resp = requests.post(
            f"{BASE}/api/orders/{order_id}/place-order/",
            json={},
            headers=auth(token_a),
            timeout=TIMEOUT,
        )
        check("api_order_status_change", resp.status_code == 200, f"{resp.status_code} {resp.text[:200]}")
        ev = await recv_msg(ws_a, is_event("order", order_id, "updated"))
        check("ws_event_order_status", ev is not None, "no order/updated event")
        expected.append(("order", str(order_id), "updated"))

        # --- item soft delete (emits item/updated, is_deleted=True) ----------
        resp = requests.delete(
            f"{BASE}/api/items/{item_id}/",
            json={"pin": "1234"},
            headers=auth(token_a),
            timeout=TIMEOUT,
        )
        check("api_item_delete", resp.status_code in (200, 204), f"{resp.status_code} {resp.text[:200]}")
        ev = await recv_msg(ws_a, is_event("item", item_id), timeout=3.0)
        check("ws_event_item_soft_deleted", ev is not None, "no item event on delete")
        check(
            "item_soft_deleted_flag",
            await sync_to_async(_is_soft_deleted)(item_id) is True,
            "is_deleted still False",
        )
        expected.append(("item", str(item_id), "updated"))

        # --- durable change log + ordering ----------------------------------
        rows = await sync_to_async(_durable_rows)(brand_a_id, start_cursor)
        seqs = [r.seq for r in rows]
        check("durable_rows_committed", len(rows) >= len(expected), f"{len(rows)} rows")
        check("durable_seq_strictly_increasing", seqs == sorted(set(seqs)), "seq not monotonic")
        logged = [(r.entity, r.entity_id, r.action) for r in rows]
        missing = [e for e in expected if e not in logged]
        check("durable_log_has_all_events", not missing, f"missing={missing}")

        # --- delta endpoint returns them ------------------------------------
        delta = sync_changes(token_a, start_cursor)
        got = [(c["entity"], c["entity_id"], c["action"]) for c in delta["changes"]]
        missing = [e for e in expected if e not in got]
        check("delta_endpoint_has_all_events", not missing, f"missing={missing}")
        check(
            "delta_seq_ascending",
            [c["sequence"] for c in delta["changes"]] == sorted(c["sequence"] for c in delta["changes"]),
            "delta not ordered",
        )

        page = sync_changes(token_a, start_cursor, limit=1)
        check(
            "delta_pagination",
            len(page["changes"]) <= 1 and page["has_more"] == (len(got) > 1),
            f"len={len(page['changes'])} has_more={page['has_more']}",
        )

        # --- agent scope isolation (HTTP delta is authoritative) -------------
        ws_ag1, _ = await connect_ws(session, token_ag1)
        ws_ag2, _ = await connect_ws(session, token_ag2)
        await drain(ws_ag1)
        await drain(ws_ag2)
        agent_cust_name = f"Agent1 Shop {fx['tag']}"
        resp = requests.post(
            f"{BASE}/api/customers/",
            json={"name": agent_cust_name, "contact": "9000000003"},
            headers=auth(token_ag1),
            timeout=TIMEOUT,
        )
        agent_cust_id = resp.json().get("id") if resp.ok else None
        check("api_agent_customer_create", resp.status_code == 201, f"{resp.status_code} {resp.text[:200]}")
        ev1 = await recv_msg(ws_ag1, is_event("customer", agent_cust_id))
        check("agent_owns_event_received", ev1 is not None, "agent1 missed own customer")
        ev2 = await recv_msg(ws_ag2, is_event("customer", agent_cust_id), timeout=1.5)
        note(
            "agent-scoped event reached the other agent's socket: "
            + ("yes (company-group fan-out; metadata only)" if ev2 else "no")
        )
        ag2_delta = sync_changes(token_ag2, start_cursor)
        leaked = [
            c
            for c in ag2_delta["changes"]
            if c["entity"] == "customer" and c["entity_id"] == str(agent_cust_id)
        ]
        check("agent_scope_isolated_delta", leaked == [], f"leaked={leaked}")

        # --- cross-company isolation ----------------------------------------
        ws_b, ready_b = await connect_ws(session, token_b)
        check(
            "ws_connect_second_company",
            ready_b is not None and ready_b.get("company_id") == fx["brand_b"].id,
            f"ready={ready_b}",
        )
        await drain(ws_b)
        marker_name = f"Tenant Leak Probe {fx['tag']}"
        create_item(token_a, marker_name)
        ev_b = await recv_msg(ws_b, lambda m: m.get("type") == "sync.event", timeout=1.5)
        check("company_scope_isolated_ws", ev_b is None, f"company B saw {ev_b}")
        a_item_ids = {
            c["entity_id"]
            for c in sync_changes(token_a, start_cursor)["changes"]
            if c["entity"] == "item"
        }
        b_item_ids = {
            c["entity_id"]
            for c in sync_changes(token_b, 0)["changes"]
            if c["entity"] == "item"
        }
        check("company_scope_isolated_delta", not (a_item_ids & b_item_ids), f"overlap={a_item_ids & b_item_ids}")

        # --- reconnect recovery ---------------------------------------------
        cursor_before = sync_state(token_a)["cursor"]
        await ws_a.close()
        missed_name = f"Offline Change {fx['tag']}"
        resp = create_item(token_a, missed_name)
        check("api_write_while_offline", resp.status_code == 201, f"{resp.status_code}")
        missed_item = await sync_to_async(_item_by_name)(missed_name, brand_a_id)
        ws_a2, ready_a2 = await connect_ws(session, token_a)
        check(
            "ws_reconnect_ready_cursor",
            ready_a2 is not None and ready_a2.get("cursor", -1) >= cursor_before,
            f"ready={ready_a2}",
        )
        replay = sync_changes(token_a, cursor_before)
        replayed = [
            c
            for c in replay["changes"]
            if c["entity"] == "item" and c["entity_id"] == str(missed_item.id)
        ]
        check("reconnect_replays_missed", bool(replayed), "missed change not in delta")
        await ws_a2.close()
        await ws_ag1.close()
        await ws_ag2.close()
        await ws_b.close()
    finally:
        await session.close()


def main():
    try:
        requests.get(f"{BASE}/health/", timeout=TIMEOUT).raise_for_status()
    except Exception as exc:  # noqa: BLE001
        print(f"Cannot reach {BASE}: {exc}")
        print("Start daphne with config.settings_e2e first (see docs/realtime-sync-e2e.md).")
        return 2

    # publish_change is a no-op while seeding: avoids a stray Redis call from a
    # process that never otherwise uses the channel layer.
    with patch("apps.sync.events.publish_change"):
        fx = seed()
    try:
        asyncio.run(run(fx))
    finally:
        print("\nSummary")
        passed = sum(1 for _, ok, _ in RESULTS if ok)
        for name, ok, _ in RESULTS:
            if not ok:
                print(f"  FAILED: {name}")
        print(f"  {passed}/{len(RESULTS)} checks passed")
    return 0 if all(ok for _, ok, _ in RESULTS) else 1


if __name__ == "__main__":
    sys.exit(main())
