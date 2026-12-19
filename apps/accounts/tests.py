from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient, APIRequestFactory
from rest_framework_simplejwt.tokens import RefreshToken

from apps.accounts.permissions import admin_business
from apps.business.models import Brand

User = get_user_model()

URL = "/api/auth/verify-pin/"


def get_auth_header(user):
    refresh = RefreshToken.for_user(user)
    return {"HTTP_AUTHORIZATION": f"Bearer {refresh.access_token}"}


def make_admin(username, business="gents", pin=None):
    admin = User.objects.create_user(
        username=username,
        email=f"{username}@test.com",
        password="pass1234",
        role="ADMIN",
        business=business,
    )
    if pin is not None:
        admin.set_pin(pin)
        admin.save()
    return admin


class RotatingSessionTests(TestCase):
    def login(self):
        self.user = make_admin("rotating-session-admin")
        response = self.client.post("/api/auth/login/", {
            "email": self.user.email, "password": "pass1234", "session_mode": "rotating",
        }, content_type="application/json")
        self.assertEqual(response.status_code, 200, response.json())
        return response.json()

    def refresh(self, token):
        return self.client.post("/api/auth/refresh/", {"refresh": token}, content_type="application/json")

    def test_replayed_refresh_revokes_the_entire_family(self):
        from rest_framework_simplejwt.tokens import AccessToken

        original = self.login()
        claims = AccessToken(original["access"])
        self.assertLessEqual(claims["exp"] - int(timezone.now().timestamp()), 600)
        rotated = self.refresh(original["refresh"])
        self.assertEqual(rotated.status_code, 200, rotated.json())
        self.assertIn("no-store", rotated["Cache-Control"])
        updated = rotated.json()
        self.assertNotEqual(original["refresh"], updated["refresh"])
        new_claims = AccessToken(updated["access"])
        self.assertEqual(claims["session"], new_claims["session"])
        self.assertEqual(claims["session_expires"], new_claims["session_expires"])
        self.assertEqual(self.refresh(original["refresh"]).status_code, 401)
        self.assertEqual(self.refresh(updated["refresh"]).status_code, 401)
        profile = self.client.get("/api/auth/profile/", HTTP_AUTHORIZATION=f"Bearer {updated['access']}")
        self.assertEqual(profile.status_code, 401)

    def test_logout_and_scope_change_revoke_refresh_and_legacy_is_unchanged(self):
        original = self.login()
        response = self.client.post("/api/auth/logout/", HTTP_AUTHORIZATION=f"Bearer {original['access']}")
        self.assertEqual(response.status_code, 204)
        self.assertEqual(self.refresh(original["refresh"]).status_code, 401)

        response = self.client.post("/api/auth/login/", {
            "email": self.user.email, "password": "pass1234", "session_mode": "rotating",
        }, content_type="application/json")
        User.objects.filter(pk=self.user.pk).update(business="kids")
        self.assertEqual(self.refresh(response.json()["refresh"]).status_code, 401)

        legacy = self.client.post("/api/auth/login/", {
            "email": self.user.email, "password": "pass1234",
        }, content_type="application/json")
        self.assertEqual(legacy.status_code, 200)
        self.assertEqual(self.refresh(legacy.json()["refresh"]).status_code, 401)
        profile = self.client.get("/api/auth/profile/", HTTP_AUTHORIZATION=f"Bearer {legacy.json()['access']}")
        self.assertEqual(profile.status_code, 200)


@override_settings(BROWSER_SESSION_ENABLED=True, CSRF_COOKIE_SECURE=True, CSRF_COOKIE_HTTPONLY=True)
class BrowserSessionTests(TestCase):
    def setUp(self):
        from .authentication import BROWSER_ACCESS_COOKIE, BROWSER_REFRESH_COOKIE, BROWSER_SESSION_COOKIE

        self.access = BROWSER_ACCESS_COOKIE
        self.refresh = BROWSER_REFRESH_COOKIE
        self.marker = BROWSER_SESSION_COOKIE
        self.user = make_admin("browser-session-admin")
        self.user.brand = Brand.objects.create(name="Browser session fixture")
        self.user.save(update_fields=["brand"])
        self.browser = APIClient(enforce_csrf_checks=True)
        self.login = {"email": self.user.email, "password": "pass1234", "session_mode": "browser"}

    def csrf(self):
        response = self.browser.get("/api/auth/browser-csrf/", secure=True)
        self.assertEqual(response.status_code, 200)
        self.assertIn("no-store", response["Cache-Control"])
        self.assertTrue(response.cookies["csrftoken"]["secure"])
        self.assertTrue(response.cookies["csrftoken"]["httponly"])
        return response.data["csrf"]

    def post(self, path, data=None, *, origin="https://testserver", **headers):
        return self.browser.post(f"/api/auth/{path}/", data or {}, format="json", secure=True,
                                 HTTP_ORIGIN=origin, HTTP_X_CSRFTOKEN=self.csrf(), **headers)

    def session_header(self):
        return {"HTTP_X_STOCKFLOW_BROWSER_SESSION": self.browser.cookies[self.marker].value.split(".")[0]}

    def test_cookie_login_and_mutations_require_same_origin_csrf_and_session(self):
        self.assertEqual(self.browser.get("/api/auth/browser-csrf/").status_code, 404)
        denied = self.browser.post("/api/auth/login/", self.login, format="json", secure=True)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.post("login", self.login, origin="https://other.test").status_code, 403)
        response = self.post("login", self.login)
        self.assertEqual(response.status_code, 200)
        self.assertNotIn("access", response.data)
        self.assertNotIn("refresh", response.data)
        for name in (self.access, self.refresh):
            cookie = response.cookies[name]
            self.assertTrue(cookie["secure"])
            self.assertTrue(cookie["httponly"])
            self.assertEqual(cookie["samesite"], "Lax")
            self.assertEqual(cookie["path"], "/")
            self.assertFalse(cookie["domain"])
        headers = self.session_header()
        self.assertEqual(self.browser.get("/api/auth/profile/", secure=True).status_code, 401)
        profile = self.browser.get("/api/auth/profile/", secure=True, **headers)
        self.assertEqual(profile.status_code, 200)
        self.assertIn("no-store", profile["Cache-Control"])
        self.assertIn("Cookie", profile["Vary"])
        self.assertEqual(self.browser.get("/api/auth/profile/", secure=True, HTTP_AUTHORIZATION=
                         f"Bearer {response.cookies[self.access].value}").status_code, 401)
        self.assertEqual(self.browser.post("/api/sync/ws-ticket/", secure=True, **headers).status_code, 403)
        ticket = self.browser.post("/api/sync/ws-ticket/", secure=True, HTTP_ORIGIN="https://testserver",
                                   HTTP_X_CSRFTOKEN=self.csrf(), **headers)
        self.assertEqual(ticket.status_code, 200, ticket.data)

    def test_rotation_wrong_channel_and_replayed_refresh_end_the_family(self):
        self.assertEqual(self.post("login", self.login).status_code, 200)
        old = self.browser.cookies[self.refresh].value
        native = APIClient().post("/api/auth/refresh/", {"refresh": old}, format="json")
        self.assertEqual(native.status_code, 401)
        del self.browser.cookies[self.access]
        response = self.post("refresh", {"session_mode": "browser"})
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data)
        new = self.browser.cookies[self.refresh].value
        self.assertNotEqual(old, new)
        headers = self.session_header()
        self.assertEqual(self.browser.get("/api/auth/profile/", secure=True, **headers).status_code, 200)
        self.browser.cookies[self.refresh] = old
        replay = self.post("refresh", {"session_mode": "browser"})
        self.assertEqual(replay.status_code, 401)
        self.assertEqual(replay.cookies[self.refresh]["max-age"], 0)
        self.browser.cookies[self.refresh] = new
        self.assertEqual(self.post("refresh", {"session_mode": "browser"}).status_code, 401)

    def test_logout_after_access_expiry_and_stale_tab_after_account_switch(self):
        self.assertEqual(self.post("login", self.login).status_code, 200)
        old_headers = self.session_header()
        old_refresh = self.browser.cookies[self.refresh].value
        second = make_admin("browser-session-other")
        self.assertEqual(self.post("login", {**self.login, "email": second.email}).status_code, 200)
        self.assertEqual(self.browser.get("/api/auth/profile/", secure=True, **old_headers).status_code, 401)
        response = self.browser.get("/api/auth/profile/", secure=True, **self.session_header())
        self.assertEqual(response.data["id"], second.pk)
        new_refresh = self.browser.cookies[self.refresh].value
        self.browser.cookies[self.refresh] = old_refresh
        self.assertEqual(self.post("refresh", {"session_mode": "browser"}).status_code, 401)
        self.browser.cookies[self.refresh] = new_refresh
        absent_csrf = self.browser.post("/api/auth/browser-logout/", secure=True)
        self.assertEqual(absent_csrf.status_code, 403)
        self.assertEqual(self.post("browser-logout").status_code, 204)
        self.browser.cookies[self.refresh] = new_refresh
        self.assertEqual(self.post("refresh", {"session_mode": "browser"}).status_code, 401)


@skipUnless(connection.vendor == "postgresql", "requires independent PostgreSQL sessions")
class ConcurrentRefreshTests(TransactionTestCase):
    def test_duplicate_concurrent_refresh_revokes_the_winning_pair(self):
        from .authentication import rotating_session

        user = make_admin("concurrent-refresh-admin")
        original = rotating_session(user)
        barrier = Barrier(2, timeout=5)

        def refresh():
            close_old_connections()
            try:
                barrier.wait()
                return APIClient().post("/api/auth/refresh/", {"refresh": original["refresh"]}, format="json")
            finally:
                connection.close()

        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = [workers.submit(refresh) for _ in range(2)]
            responses = [task.result(timeout=20) for task in pending]
        self.assertEqual(sorted(row.status_code for row in responses), [200, 401])
        current = next(row.data for row in responses if row.status_code == 200)
        profile = self.client.get("/api/auth/profile/", HTTP_AUTHORIZATION=f"Bearer {current['access']}")
        self.assertEqual(profile.status_code, 401)


class AdminBusinessTests(TestCase):
    def test_known_business_is_returned(self):
        self.assertEqual(admin_business(make_admin("gadmin", business="gents")), "gents")
        self.assertEqual(admin_business(make_admin("kadmin", business="kids")), "kids")

    def test_legacy_or_blank_business_is_unscoped(self):
        legacy = make_admin("ladmin", business="gents")
        User.objects.filter(pk=legacy.pk).update(business="xlapparals")
        legacy.refresh_from_db()
        self.assertIsNone(admin_business(legacy))
        self.assertIsNone(admin_business(make_admin("badmin", business="")))

    def test_agent_is_unscoped(self):
        agent = User.objects.create_user(
            username="agent", email="agent@test.com", role="AGENT", business="gents"
        )
        self.assertIsNone(admin_business(agent))


class HostedCommercialLoginTests(TestCase):
    def test_isolated_login_accepts_its_agent_and_denies_other_companies(self):
        from .views import LoginView

        approved = Brand.objects.create(name="Approved test company")
        other = Brand.objects.create(name="Other company")
        agent = User.objects.create_user(username="host-agent", email="host-agent@example.test",
                                         password="local-test-password", role="AGENT", brand=approved)
        foreign = User.objects.create_user(username="foreign-agent", email="foreign-agent@example.test",
                                           password="local-test-password", role="AGENT", brand=other)
        factory = APIRequestFactory()
        for user, expected in ((agent, 200), (foreign, 401)):
            request = factory.post("/api/auth/login/", {"email": user.email, "password": "local-test-password"}, format="json")
            request.tally_commercial_testing_brand = approved.pk
            response = LoginView.as_view()(request)
            self.assertEqual(response.status_code, expected)
            self.assertEqual("access" in response.data, expected == 200)

    def test_logout_revokes_the_http_access_and_unredeemed_socket_ticket(self):
        from apps.sync.tickets import redeem_ticket

        user = make_admin("revoke-admin")
        client = APIClient()
        session = client.post("/api/auth/login/", {"email": user.email, "password": "pass1234"}, format="json")
        self.assertEqual(session.status_code, 200)
        self.assertIn("no-store", session["Cache-Control"])
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {session.data['access']}")
        ticket = client.post("/api/sync/ws-ticket/").data["ticket"]
        self.assertEqual(client.post("/api/auth/logout/").status_code, 204)
        with self.settings(CACHES={
            "default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"},
            "realtime": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache", "LOCATION": "empty-recovery"},
        }):
            self.assertEqual(caches["realtime"].get("recovery-check"), None)
            self.assertIsNone(redeem_ticket(ticket))
            self.assertEqual(client.get("/api/auth/profile/").status_code, 401)


class VerifyPinTests(TestCase):
    def setUp(self):
        self.client = APIClient()

    def test_correct_pin_returns_ok(self):
        admin = make_admin("vadmin", pin="1234")
        self.client.credentials(**get_auth_header(admin))
        resp = self.client.post(URL, {"pin": "1234"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data.get("ok"))

    def test_wrong_pin_rejected(self):
        admin = make_admin("vadmin2", pin="1234")
        self.client.credentials(**get_auth_header(admin))
        resp = self.client.post(URL, {"pin": "9999"}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_missing_pin_rejected(self):
        admin = make_admin("vadmin3")
        self.client.credentials(**get_auth_header(admin))
        resp = self.client.post(URL, {}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_superuser_skips_pin(self):
        admin = User.objects.create_superuser(
            username="vsuper", email="vsuper@test.com", password="pass1234"
        )
        self.client.credentials(**get_auth_header(admin))
        resp = self.client.post(URL, {}, format="json")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertTrue(resp.data.get("ok"))
