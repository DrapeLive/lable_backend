import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from unittest.mock import patch

from django.http import HttpResponse
from django.test import RequestFactory, SimpleTestCase, override_settings

from .report_admission import AsyncReportAdmission, ReportAdmission, financial_report_admission


@override_settings(TALLY_REPORT_CONCURRENCY=1)
class ReportAdmissionTests(SimpleTestCase):
    def test_busy_report_does_not_block_order_creation(self):
        factory = RequestFactory()
        gate = ReportAdmission(1, max_waiters=0)
        entered, finish = Event(), Event()

        def respond(request):
            if request.path_info.endswith("/summary/"):
                entered.set()
                if not finish.wait(5):
                    raise TimeoutError("The test did not release its synthetic report")
            return HttpResponse(status=200)

        middleware = financial_report_admission(respond)
        report = "/api/tally/outstanding/summary/?report=financial"
        with patch("apps.tally.report_admission._gate", return_value=gate), ThreadPoolExecutor(1) as pool:
            holding = pool.submit(middleware, factory.get(report))
            try:
                self.assertTrue(entered.wait(5))
                response = middleware(factory.get(report))
                self.assertEqual(response.status_code, 503)
                self.assertEqual(response["Retry-After"], "2")
                self.assertEqual(response["Cache-Control"], "private, no-store")
                self.assertEqual(middleware(factory.head(report)).status_code, 503)
                self.assertEqual(middleware(factory.post("/api/orders/")).status_code, 200)
            finally:
                finish.set()
            self.assertEqual(holding.result(timeout=5).status_code, 200)
            self.assertEqual(middleware(factory.get(report)).status_code, 200)

    def test_error_releases_admission_and_legacy_outstanding_bypasses_it(self):
        gate = ReportAdmission(1, timeout=0)
        factory = RequestFactory()
        report = "/api/tally/outstanding/summary/"

        def respond(request):
            raise ValueError("isolated test")

        with patch("apps.tally.report_admission._gate", return_value=gate) as admitted:
            with self.assertRaises(ValueError):
                financial_report_admission(respond)(factory.get(report, {"report": "financial"}))
            self.assertTrue(gate.acquire())
            with self.assertRaises(ValueError):
                financial_report_admission(respond)(factory.get(report))
            admitted.assert_called_once()
            gate.release()

    async def test_async_reports_wait_without_entering_the_application(self):
        factory = RequestFactory()
        gate = AsyncReportAdmission(1, max_waiters=1)
        entered, finish = asyncio.Event(), asyncio.Event()
        report = "/api/tally/supplier-payables/"

        async def respond(request):
            if request.path_info == report:
                entered.set()
                await finish.wait()
            return HttpResponse(status=200)

        middleware = financial_report_admission(respond)
        with patch("apps.tally.report_admission.AsyncReportAdmission", return_value=gate):
            first = asyncio.create_task(middleware(factory.get(report)))
            await asyncio.wait_for(entered.wait(), timeout=5)
            waiting = asyncio.create_task(middleware(factory.get(report)))
            try:
                await asyncio.sleep(0)
                self.assertEqual(gate.waiters, 1)
                self.assertEqual((await middleware(factory.get(report))).status_code, 503)
                self.assertEqual((await middleware(factory.post("/api/orders/"))).status_code, 200)
                waiting.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await waiting
                self.assertEqual(gate.waiters, 0)
            finally:
                finish.set()
            self.assertEqual((await asyncio.wait_for(first, timeout=5)).status_code, 200)
            self.assertEqual((await middleware(factory.get(report))).status_code, 200)

    async def test_django_asgi_stack_uses_async_admission(self):
        with patch("apps.tally.report_admission.AsyncReportAdmission", return_value=AsyncReportAdmission(1)) as gate:
            response = await self.async_client.get("/api/tally/supplier-payables/")
            self.assertEqual(response.status_code, 401)
            gate.assert_called_once_with(1)

    @override_settings(TALLY_REPORT_SHARE_INFLIGHT=True)
    async def test_sharing_is_sealed_before_the_leader_reads_and_fenced_by_scope(self):
        factory = RequestFactory()
        gate = AsyncReportAdmission(1)
        entered, finish = asyncio.Event(), asyncio.Event()
        calls = []

        def request(workspace="1:dataset:7@8", token="first", part="overview"):
            return factory.get(
                "/api/tally/outstanding/summary/", {"report": "financial", "part": part},
                HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_X_STOCKFLOW_WORKSPACE=workspace,
                HTTP_X_STOCKFLOW_COMMERCIAL_PROTOCOL="2",
            )

        async def respond(incoming):
            calls.append(incoming)
            sequence = len(calls)
            if sequence == 1:
                entered.set()
                await finish.wait()
            return HttpResponse(str(sequence), headers={"Cache-Control": "private, no-store"})

        middleware = financial_report_admission(respond)
        await gate.acquire()
        with patch("apps.tally.report_admission.AsyncReportAdmission", return_value=gate):
            leader = asyncio.create_task(middleware(request()))
            await asyncio.sleep(0)
            shared = asyncio.create_task(middleware(request()))
            cancelled = asyncio.create_task(middleware(request()))
            others = [
                asyncio.create_task(middleware(request(workspace="1:dataset:9@1"))),
                asyncio.create_task(middleware(request(token="second"))),
                asyncio.create_task(middleware(request(part="customers"))),
            ]
            await asyncio.sleep(0)
            self.assertEqual(gate.reports.followers, 2)
            self.assertEqual(gate.waiters, 4)
            cancelled.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await cancelled
            gate.release()
            await asyncio.wait_for(entered.wait(), 5)
            late = asyncio.create_task(middleware(request()))
            await asyncio.sleep(0)
            finish.set()
            first, duplicate, *independent = await asyncio.wait_for(
                asyncio.gather(leader, shared, *others, late), 5,
            )
            self.assertEqual(first.content, b"1")
            self.assertEqual(duplicate.content, b"1")
            self.assertIsNot(first, duplicate)
            self.assertEqual({row.content for row in independent}, {b"2", b"3", b"4", b"5"})
            self.assertEqual((gate.reports.followers, gate.reports.pending), (0, {}))
