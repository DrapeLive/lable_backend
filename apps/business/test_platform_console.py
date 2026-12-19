from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

from django.contrib.auth.tokens import default_token_generator
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.urls import reverse
from django.utils import timezone
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.business.models import Brand, CompanySubscription, PaymentEntry, PlatformAudit, SubscriptionPlan
from apps.business.payments import BUSINESS_TZ, PaymentConflict, post_payment, today


def create_platform_user():
    return User.objects.create_superuser(username="platform", email="platform@example.com", password="platform-password")


class PlatformSessionTests(TestCase):
    def test_session_login_and_logout_require_csrf(self):
        root = create_platform_user()
        client = APIClient(enforce_csrf_checks=True)
        path = "/api/platform/session/"
        initial = client.get(path)
        self.assertIsNone(initial.data["user"])
        self.assertIn("no-store", initial.headers["Cache-Control"])
        credentials = {"identifier": root.email, "password": "platform-password"}
        self.assertEqual(client.post(path, credentials, format="json").status_code, 403)
        signed_in = client.post(path, credentials, format="json", HTTP_X_CSRFTOKEN=initial.data["csrf_token"])
        self.assertEqual(signed_in.status_code, 200, signed_in.data)
        self.assertEqual(signed_in.data["user"]["id"], root.pk)
        self.assertEqual(client.get("/api/platform/overview/").status_code, 200)
        self.assertEqual(client.delete(path).status_code, 403)
        self.assertEqual(client.delete(path, HTTP_X_CSRFTOKEN=signed_in.data["csrf_token"]).status_code, 204)
        self.assertEqual(client.get("/api/platform/overview/").status_code, 403)

    def test_tenant_admin_cannot_start_platform_session(self):
        user = User.objects.create_user(
            username="tenant", email="tenant@example.com", role="ADMIN", password="tenant-password",
        )
        client = APIClient(enforce_csrf_checks=True)
        csrf = client.get("/api/platform/session/").data["csrf_token"]
        response = client.post("/api/platform/session/", {"identifier": user.username, "password": "tenant-password"},
                               format="json", HTTP_X_CSRFTOKEN=csrf)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(client.get("/api/platform/payments/").status_code, 403)

    def test_company_invitation_template_and_password_setup_remain_available(self):
        user = User.objects.create_user(username="invited", email="invited@example.com", role="ADMIN")
        uid = urlsafe_base64_encode(force_bytes(user.pk))
        url = reverse("platform-invitation", kwargs={"uidb64": uid, "token": default_token_generator.make_token(user)})
        first = self.client.get(url)
        self.assertEqual(first.status_code, 302)
        self.assertContains(self.client.get(first.url), "Set your password")
        result = self.client.post(first.url, {"new_password1": "new-company-passphrase", "new_password2": "new-company-passphrase"})
        self.assertRedirects(result, "/invite/complete/")
        user.refresh_from_db()
        self.assertTrue(user.check_password("new-company-passphrase"))


class PaymentLedgerTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.root = create_platform_user()
        cls.free = SubscriptionPlan.objects.create(code="free")
        cls.gold = SubscriptionPlan.objects.create(code="gold")
        cls.brand = Brand.objects.create(name="Company A")
        cls.other = Brand.objects.create(name="Company B")
        cls.subscription = CompanySubscription.objects.create(
            brand=cls.brand, plan=cls.free, starts_at=timezone.now(),
        )

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.root)
        self.url = "/api/platform/payments/"

    def draft(self, **fields):
        return {
            "request_id": str(uuid4()), "brand": self.brand.id, "amount_paise": 50000,
            "received_on": today().isoformat(), "method": "upi", "reference": str(uuid4()),
            **fields,
        }

    def post(self, **fields):
        return self.client.post(self.url, self.draft(**fields), format="json")

    def test_renewal_is_idempotent_and_paid_through_is_inclusive(self):
        through = today() + timedelta(days=30)
        data = self.draft(plan="gold", paid_through=through.isoformat())
        initial = self.client.post(self.url, data, format="json")
        second = self.client.post(self.url, data, format="json")
        self.assertEqual(initial.status_code, 201, initial.data)
        self.assertEqual(second.status_code, 200, second.data)
        self.assertEqual(initial.data["id"], second.data["id"])
        self.assertEqual(PlatformAudit.objects.filter(action="subscription_renewed_from_payment").count(), 1)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.plan_id, "gold")
        self.assertEqual(self.subscription.ends_at.astimezone(BUSINESS_TZ).date(), through + timedelta(days=1))
        self.assertEqual(self.subscription.ends_at.astimezone(BUSINESS_TZ).hour, 0)
        conflict = self.client.post(self.url, {**data, "amount_paise": 123}, format="json")
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(PaymentEntry.objects.count(), 1)

    def test_no_expiry_paid_plan_rejects_combined_renewal_but_accepts_payment(self):
        self.subscription.plan = self.gold
        self.subscription.save(update_fields=["plan"])
        result = self.post(plan="gold", paid_through=(today() + timedelta(days=30)).isoformat())
        self.assertEqual(result.status_code, 409, result.data)
        self.assertFalse(PaymentEntry.objects.exists())
        self.assertFalse(PlatformAudit.objects.exists())
        self.assertEqual(self.post().status_code, 201)
        self.subscription.refresh_from_db()
        self.assertIsNone(self.subscription.ends_at)

    def test_duplicate_reference_and_cumulative_refund_limits(self):
        first = self.post(reference="transfer-1", plan="gold", paid_through=(today() + timedelta(days=30)).isoformat())
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(self.post(reference="TRANSFER-1").status_code, 409)
        refund = self.post(kind="refund", original=first.data["id"], amount_paise=20000, notes="Partial refund")
        self.assertEqual(refund.status_code, 201, refund.data)
        over = self.post(kind="refund", original=first.data["id"], amount_paise=30001, notes="Excess refund")
        self.assertEqual(over.status_code, 409, over.data)
        self.assertEqual(self.post(kind="refund", original=first.data["id"], brand=self.other.pk, notes="Wrong tenant").status_code, 404)
        self.assertEqual(self.client.patch(f"{self.url}{first.data['id']}/", {"notes": "Changed"}, format="json").status_code, 405)
        self.subscription.refresh_from_db()
        self.assertEqual(self.subscription.plan, self.gold)

    def test_correction_filter_export_and_stats(self):
        row = self.post(reference="incorrect-record", notes="=1+1")
        self.assertEqual(row.status_code, 201, row.data)
        correction = self.post(kind="correction", original=row.data["id"], notes="Posted in error")
        self.assertEqual(correction.status_code, 201, correction.data)
        self.assertEqual(self.post(reference="incorrect-record").status_code, 201)
        ledger = self.client.get(self.url, {"company": self.brand.pk})
        self.assertEqual(ledger.data["count"], 3)
        self.assertEqual(ledger.data["totals"], {
            "received_paise": 100000, "refunded_paise": 0, "corrected_paise": 50000, "net_paise": 50000,
        })
        export = self.client.get(f"{self.url}export/", {"company": self.brand.pk})
        self.assertEqual(export.status_code, 200)
        self.assertIn(b"'=1+1", export.content)
        overview = self.client.get("/api/platform/overview/")
        self.assertEqual(overview.data["companies"], {"active": 2, "suspended": 0})
        self.assertEqual(overview.data["payments"]["net_paise"], 50000)

    def test_plan_reference_price_requires_a_term_and_preserves_entitlements(self):
        url = "/api/platform/plans/gold/"
        invalid = self.client.patch(url, {"reference_price_paise": 99000}, format="json")
        self.assertEqual(invalid.status_code, 400)
        saved = self.client.patch(url, {"reference_price_paise": 99000, "reference_term_days": 30}, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(saved.data["reference_price_paise"], 99000)
        self.assertFalse(saved.data["whatsapp"])


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentRefundTests(TransactionTestCase):
    def test_simultaneous_refunds_cannot_exceed_original_amount(self):
        actor = create_platform_user()
        brand = Brand.objects.create(name="Concurrent test")
        original = PaymentEntry.objects.create(
            brand=brand, actor=actor, kind="payment", method="cash",
            amount_paise=1000, received_on=today(), request_id=uuid4(),
        )
        barrier = Barrier(2)

        def refund():
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                post_payment(actor, {
                    "brand": brand, "request_id": uuid4(), "kind": "refund",
                    "method": "cash", "amount_paise": 750, "received_on": today(),
                    "notes": "Partial refund", "reference": "",
                    "original": original.pk, "plan": None, "paid_through": None,
                })
                return "posted"
            except PaymentConflict:
                return "rejected"
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as workers:
            results = list(workers.map(lambda _: refund(), range(2)))
        self.assertCountEqual(results, ["posted", "rejected"])
        self.assertEqual(original.adjustments.count(), 1)
