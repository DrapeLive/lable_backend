"""Bound concurrent report work before requests open database transactions."""

import asyncio
import re
from collections import deque
from concurrent.futures import Future
from functools import lru_cache
from hashlib import sha256
from threading import Condition, Lock, local
from time import monotonic

from asgiref.sync import iscoroutinefunction
from django.conf import settings
from django.http import HttpResponse, JsonResponse
from django.utils.decorators import sync_and_async_middleware


_OUTSTANDING = re.compile(r"/api/tally/(?:outstanding/(?:summary|agents?)|customers/[0-9]+/outstanding)/")
_SUPPLIERS = re.compile(r"/api/tally/supplier-payables(?:/[0-9]+)?/")
_SHAREABLE = {"/api/tally/outstanding/summary/", "/api/tally/outstanding/agent/"}


def _report_key(request):
    if (not settings.TALLY_REPORT_SHARE_INFLIGHT or request.method != "GET"
            or request.path_info not in _SHAREABLE or request.GET.get("report") != "financial"
            or request.headers.get("X-StockFlow-Commercial-Protocol") != "2"
            or not request.headers.get("X-StockFlow-Workspace")):
        return None
    authorization = request.headers.get("Authorization", "")
    if not (authorization.startswith("Bearer ") or (
        not authorization and request.is_secure()
        and request.COOKIES.get("__Host-sf-access") and request.headers.get("X-StockFlow-Browser-Session")
    )):
        return None
    # The leader runs normal authentication and the current workspace checks.
    # Match the entire request envelope, including proxy/CSRF and renderer headers.
    envelope = (request.scheme, request.path, request.META.get("QUERY_STRING"),
                request.META.get("REMOTE_ADDR"), sorted(request.headers.items()))
    return sha256(repr(envelope).encode()).digest()


class QueuedReports:
    def __init__(self, max_followers):
        self.pending = {}
        self.followers = 0
        self.max_followers = max_followers
        self.lock = Lock()

    def join(self, key):
        with self.lock:
            if key not in self.pending:
                future = self.pending[key] = Future()
                return future, True
            if self.followers < self.max_followers:
                self.followers += 1
                return self.pending[key], False
        return None, False

    def leave(self):
        with self.lock:
            self.followers -= 1

    def seal(self, key, future):
        # Stop taking followers before the leader starts authentication or
        # reads data. Every sharing request must overlap the authorized read.
        if future is not None:
            with self.lock:
                if self.pending.get(key) is future:
                    self.pending.pop(key)


def _shareable_result(response, admitted_at):
    if (response.status_code == 200 and not response.streaming and not response.cookies
            and "no-store" in response.get("Cache-Control", "")):
        return admitted_at, response.content, dict(response.items())
    return None


def _shared_response(request, result, started):
    admitted_at, content, headers = result
    request.financial_admission_wait = max(0, admitted_at - started)
    request.financial_report_shared = True
    return HttpResponse(content, headers=headers)


class ReportAdmission:
    def __init__(self, concurrency, *, max_waiters=64, timeout=30):
        self.concurrency = concurrency
        self.max_waiters = max_waiters
        self.timeout = timeout
        self.active = 0
        self.waiters = deque()
        self.condition = Condition()
        self.reports = QueuedReports(min(max_waiters, 32))

    def acquire(self):
        with self.condition:
            if self.active < self.concurrency and not self.waiters:
                self.active += 1
                return True
            if len(self.waiters) >= self.max_waiters:
                return False
            turn = object()
            self.waiters.append(turn)
            try:
                admitted = self.condition.wait_for(
                    lambda: self.waiters[0] is turn and self.active < self.concurrency, timeout=self.timeout,
                )
                if admitted:
                    self.active += 1
                return admitted
            finally:
                self.waiters.remove(turn)
                self.condition.notify_all()

    def release(self):
        with self.condition:
            self.active -= 1
            self.condition.notify_all()


@lru_cache(maxsize=2)
def _gate(concurrency):
    return ReportAdmission(concurrency)


def _report_limit(request):
    limit = settings.TALLY_REPORT_CONCURRENCY
    if not limit or request.method not in ("GET", "HEAD"):
        return 0
    path = request.path_info
    if _SUPPLIERS.fullmatch(path) or (
        _OUTSTANDING.fullmatch(path) and request.GET.get("report") in ("financial", "archive")
    ):
        return limit
    return 0


def _busy():
    return JsonResponse(
        {"code": "financial_report_busy", "detail": "Financial reports are busy. Try again shortly."},
        status=503, headers={"Retry-After": "2", "Cache-Control": "private, no-store"},
    )


class AsyncReportAdmission:
    def __init__(self, concurrency, *, max_waiters=64, timeout=30):
        self.slots = asyncio.Semaphore(concurrency)
        self.max_waiters = max_waiters
        self.timeout = timeout
        self.waiters = 0
        self.reports = QueuedReports(min(max_waiters, 32))

    async def acquire(self):
        if not self.slots.locked():
            return await self.slots.acquire()
        if self.waiters >= self.max_waiters:
            return False
        self.waiters += 1
        try:
            async with asyncio.timeout(self.timeout):
                return await self.slots.acquire()
        except TimeoutError:
            return False
        finally:
            self.waiters -= 1

    def release(self):
        self.slots.release()


@sync_and_async_middleware
def financial_report_admission(get_response):
    if iscoroutinefunction(get_response):
        loop_state = local()

        async def async_middleware(request):
            limit = _report_limit(request)
            if not limit:
                return await get_response(request)
            loop = asyncio.get_running_loop()
            registered = getattr(loop_state, "gate", None)
            if registered is None or registered[:2] != (loop, limit):
                registered = loop, limit, AsyncReportAdmission(limit)
                loop_state.gate = registered
            gate = registered[2]
            request.financial_admission_queue_depth = gate.waiters
            start = monotonic()
            key = _report_key(request)
            future, leader = gate.reports.join(key) if key else (None, False)
            if future is not None and not leader:
                try:
                    async with asyncio.timeout(gate.timeout):
                        shared = await asyncio.shield(asyncio.wrap_future(future))
                except TimeoutError:
                    request.financial_admission_wait = monotonic() - start
                    return _busy()
                finally:
                    gate.reports.leave()
                if shared is not None:
                    return _shared_response(request, shared, start)
            result = None
            admitted = False
            try:
                admitted = await gate.acquire()
                admitted_at = monotonic()
                request.financial_admission_wait = admitted_at - start
                if leader:
                    gate.reports.seal(key, future)
                if not admitted:
                    return _busy()
                response = await get_response(request)
                if leader:
                    result = _shareable_result(response, admitted_at)
                return response
            finally:
                if leader:
                    gate.reports.seal(key, future)
                    future.set_result(result)
                if admitted:
                    gate.release()

        return async_middleware

    def middleware(request):
        limit = _report_limit(request)
        if not limit:
            return get_response(request)
        gate = _gate(limit)
        request.financial_admission_queue_depth = len(gate.waiters)
        start = monotonic()
        key = _report_key(request)
        future, leader = gate.reports.join(key) if key else (None, False)
        if future is not None and not leader:
            try:
                shared = future.result(timeout=gate.timeout)
            except TimeoutError:
                request.financial_admission_wait = monotonic() - start
                return _busy()
            finally:
                gate.reports.leave()
            if shared is not None:
                return _shared_response(request, shared, start)
        result = None
        admitted = False
        try:
            admitted = gate.acquire()
            admitted_at = monotonic()
            request.financial_admission_wait = admitted_at - start
            if leader:
                gate.reports.seal(key, future)
            if not admitted:
                return _busy()
            response = get_response(request)
            if leader:
                result = _shareable_result(response, admitted_at)
            return response
        finally:
            if leader:
                gate.reports.seal(key, future)
                future.set_result(result)
            if admitted:
                gate.release()

    return middleware
