"""Realtime-sync load test against a running ASGI server.

Seeds a throwaway company + customers, opens N WebSocket clients, then paces M
customer updates and measures write -> event delivery and latency across all
clients.

Usage:
    python scripts/load_sync_check.py
    set LOAD_CLIENTS=100 & set LOAD_WRITES=500 & set LOAD_RATE=50

Reads config.settings_e2e for DB/Redis and mutates only the e2e database.
Exits non-zero if connections or delivery are below 99%.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from pathlib import Path

import aiohttp
import requests
from asgiref.sync import sync_to_async

BASE_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings_e2e")

import django  # noqa: E402

django.setup()

from django.contrib.auth import get_user_model  # noqa: E402

from apps.business.models import Brand  # noqa: E402
from apps.customers.models import Customer  # noqa: E402

User = get_user_model()

BASE = os.environ.get("E2E_BASE", "http://127.0.0.1:8001")
WS_URL = os.environ.get("E2E_WS", "ws://127.0.0.1:8001/ws/v1/sync/")
PASSWORD = "load-pass-1234"
CLIENTS = int(os.environ.get("LOAD_CLIENTS", "50"))
WRITES = int(os.environ.get("LOAD_WRITES", "200"))
RATE = float(os.environ.get("LOAD_RATE", "20"))
TIMEOUT = 30.0

send_times: dict[int, float] = {}
latencies: list[list[float]] = [[] for _ in range(CLIENTS)]
http_latencies: list[float] = []
statuses: list[int] = []
ready = [False] * CLIENTS


def auth(token):
    return {"Authorization": f"Bearer {token}"}


def seed():
    tag = uuid.uuid4().hex[:8]
    brand = Brand.objects.create(
        name=f"Load {tag}", email=f"load{tag}@e2e.test", phone="1", address_line1="x"
    )
    user = User.objects.create_user(
        username=f"load_{tag}",
        email=f"load{tag}@e2e.test",
        password=PASSWORD,
        role="ADMIN",
        brand=brand,
    )
    user.set_pin("1234")
    user.save(update_fields=["pin"])
    ids = [
        Customer.objects.create(
            company=brand, name=f"Load {tag} {i}", contact="9000000001"
        ).id
        for i in range(WRITES)
    ]
    return brand.id, user.username, ids


def login(username):
    resp = requests.post(
        f"{BASE}/api/auth/login/",
        json={"username": username, "password": PASSWORD},
        timeout=TIMEOUT,
    )
    resp.raise_for_status()
    return resp.json()["access"]


def get_ticket(token):
    resp = requests.post(
        f"{BASE}/api/sync/ws-ticket/", headers=auth(token), timeout=TIMEOUT
    )
    resp.raise_for_status()
    return resp.json()["ticket"]


async def client_task(session, ticket, idx, stop, done):
    try:
        ws = await session.ws_connect(f"{WS_URL}?ticket={ticket}")
    except Exception as exc:  # noqa: BLE001
        print(f"client {idx}: connect failed: {exc}")
        done[idx] = True
        return
    try:
        while not ready[idx]:
            msg = await asyncio.wait_for(ws.receive(), timeout=TIMEOUT)
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    print(f"client {idx}: closed before sync.ready")
                    done[idx] = True
                    return
                continue
            if json.loads(msg.data).get("type") == "sync.ready":
                ready[idx] = True
        loop = asyncio.get_running_loop()
        while not stop.is_set():
            try:
                msg = await asyncio.wait_for(ws.receive(), timeout=0.5)
            except asyncio.TimeoutError:
                continue
            if msg.type != aiohttp.WSMsgType.TEXT:
                if msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSED, aiohttp.WSMsgType.ERROR):
                    break
                continue
            data = json.loads(msg.data)
            if data.get("type") != "sync.event":
                continue
            if data.get("entity") != "customer" or data.get("action") != "updated":
                continue
            cid = int(data["entity_id"])
            sent = send_times.get(cid)
            if sent is not None:
                latencies[idx].append(loop.time() - sent)
    finally:
        done[idx] = True
        await ws.close()


async def write_task(session, token, cid):
    loop = asyncio.get_running_loop()
    send_times[cid] = loop.time()
    async with session.patch(
        f"{BASE}/api/customers/{cid}/",
        json={"name": f"Load updated {cid}"},
        headers=auth(token),
    ) as resp:
        await resp.read()
        statuses.append(resp.status)
    http_latencies.append(loop.time() - send_times[cid])


def pct(values, p):
    if not values:
        return 0.0
    ordered = sorted(values)
    k = (len(ordered) - 1) * p / 100.0
    floor = int(k)
    ceil = min(floor + 1, len(ordered) - 1)
    return (ordered[floor] + (ordered[ceil] - ordered[floor]) * (k - floor)) * 1000.0


async def run(brand_id, username, customer_ids):
    token = login(username)
    tickets = await asyncio.gather(
        *(asyncio.to_thread(get_ticket, token) for _ in range(CLIENTS))
    )
    stop = asyncio.Event()
    done = [False] * CLIENTS

    async with aiohttp.ClientSession(
        connector=aiohttp.TCPConnector(limit=0),
        timeout=aiohttp.ClientTimeout(total=180),
    ) as session:
        clients = [
            asyncio.create_task(client_task(session, tickets[i], i, stop, done))
            for i in range(CLIENTS)
        ]
        deadline = asyncio.get_running_loop().time() + TIMEOUT
        while not all(ready) and asyncio.get_running_loop().time() < deadline:
            await asyncio.sleep(0.05)
        connected = sum(ready)

        loop = asyncio.get_running_loop()
        started = loop.time()
        writers = []
        for i, cid in enumerate(customer_ids):
            target = started + i / RATE
            delay = target - loop.time()
            if delay > 0:
                await asyncio.sleep(delay)
            writers.append(asyncio.create_task(write_task(session, token, cid)))
        await asyncio.gather(*writers)
        elapsed = loop.time() - started

        await asyncio.sleep(2.0)
        stop.set()
        await asyncio.gather(*clients, return_exceptions=True)

    ok_writes = sum(1 for s in statuses if 200 <= s < 300)
    flat = [ms for per in latencies for ms in per]
    counts = [len(per) for per in latencies]
    received = sum(counts)
    expected = ok_writes * CLIENTS
    delivery = received / expected * 100.0 if expected else 0.0

    print(f"company={brand_id} clients={CLIENTS} writes={WRITES} rate={RATE}/s")
    print(f"connections: {connected}/{CLIENTS} ready")
    print(
        f"writes: {ok_writes}/{len(customer_ids)} ok in {elapsed:.2f}s "
        f"({ok_writes / elapsed if elapsed else 0:.1f}/s), errors={len(statuses) - ok_writes}"
    )
    print(
        f"write latency ms: p50={pct(http_latencies, 50):.1f} "
        f"p95={pct(http_latencies, 95):.1f} p99={pct(http_latencies, 99):.1f} "
        f"max={max(http_latencies, default=0) * 1000:.1f}"
    )
    print(
        f"event latency ms: p50={pct(flat, 50):.1f} p95={pct(flat, 95):.1f} "
        f"p99={pct(flat, 99):.1f} max={max(flat, default=0) * 1000:.1f}"
    )
    print(
        f"delivery: {received}/{expected} ({delivery:.1f}%), "
        f"per-client min={min(counts) if counts else 0} "
        f"avg={sum(counts) / len(counts) if counts else 0:.1f} "
        f"max={max(counts) if counts else 0}"
    )

    ok = connected == CLIENTS and delivery >= 99.0
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


def main():
    async def _main():
        brand_id, username, customer_ids = await sync_to_async(seed, thread_sensitive=True)()
        return await run(brand_id, username, customer_ids)

    return asyncio.run(_main())


if __name__ == "__main__":
    sys.exit(main())
