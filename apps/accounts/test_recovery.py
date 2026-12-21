from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from io import StringIO
from threading import Barrier
from types import SimpleNamespace
from unittest import skipUnless
from unittest.mock import AsyncMock, patch

from asgiref.sync import async_to_sync
from django.conf import settings
from django.core import mail
from django.core.management import call_command
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from redis.exceptions import RedisError
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.business.models import Brand
from apps.sync.consumers import CLOSE_STALE, SyncConsumer
from apps.sync.tickets import issue_ticket, redeem_ticket

from . import firebase_identity, recovery
from .enrollment import complete_email_change, complete_enrollment, sync_firebase_account
from .models import FirebaseEmailChange, FirebaseEnrollment, PasswordResetToken, RecoveryDelivery, User


LOGIN = "/api/auth/login/"
FORGOT = "/api/auth/forgot-password/"
RESET = "/api/auth/reset-password/"
OLD = "former-test-password-12"
NEW = "picked-pottery-salad-44"


@override_settings(
    AUTH_PUBLIC_ORIGIN="https://recovery.example.test",
    AUTH_PLATFORM_LOGIN_URL="https://console.example.test/login",
    EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend",
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    STORAGES={**settings.STORAGES, "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"}},
)
class AccountRecoveryTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name="Recovery fixture")
        self.agent = self.account("agent", "AGENT", brand=self.brand)
        self.client = APIClient()
        self.throttle = self.enterContext(patch("apps.accounts.recovery.rate_limit_ip", return_value=0))
        self.address = self.enterContext(patch("apps.accounts.recovery.address_admitted", return_value=True))

    def account(self, username, role, **fields):
        return User.objects.create_user(
            username, email=f"{username}@example.test", password=OLD, role=role, **fields,
        )

    def reset(self, code, password=NEW):
        return self.client.post(RESET, {"token": code, "password": password}, format="json")

    def test_generic_confirmation_and_delivery_eligibility(self):
        disabled = self.account("disabled", "AGENT", brand=self.brand, is_active=False)
        suspended_brand = Brand.objects.create(name="Suspended", is_active=False)
        suspended = self.account("suspended", "ADMIN", brand=suspended_brand)
        emails = [self.agent.email.upper(), disabled.email, suspended.email, "unknown@example.test"]
        for email in emails:
            response = self.client.post(FORGOT, {"email": email, "client": "agent"}, format="json")
            self.assertEqual(response.status_code, 202)
            self.assertEqual(response.data, {"success": True, "message": recovery.ACCEPTED_MESSAGE})
            self.assertEqual(response["Cache-Control"], "no-store")
        self.assertFalse(getattr(mail, "outbox", []))
        for delivery in RecoveryDelivery.objects.all():
            recovery.deliver_once(delivery.pk)
            recovery.deliver_once(delivery.pk)
            delivery.refresh_from_db()
            self.assertEqual(delivery.email, "")
        self.assertEqual(len(mail.outbox), 1)
        self.assertEqual(mail.outbox[0].to, [self.agent.email])
        body = mail.outbox[0].body
        prefix = "https://recovery.example.test/account/reset/agent/#"
        self.assertIn(prefix, body)
        raw_code = body.split(prefix)[1].split()[0]
        self.assertEqual(PasswordResetToken.objects.get().token, recovery.digest(raw_code))

    def test_invalid_email_limits_and_unavailable_delivery_queue(self):
        self.assertEqual(self.client.post(FORGOT, {"email": "wrong"}, format="json").status_code, 400)
        self.throttle.return_value = 31
        limited = self.client.post(FORGOT, {"email": self.agent.email}, format="json")
        self.assertEqual((limited.status_code, limited["Retry-After"]), (429, "31"))
        self.throttle.return_value = 0
        self.address.return_value = False
        self.assertEqual(self.client.post(FORGOT, {"email": self.agent.email}, format="json").status_code, 202)
        self.assertFalse(RecoveryDelivery.objects.exists())
        self.address.side_effect = RedisError()
        self.assertEqual(self.client.post(FORGOT, {"email": self.agent.email}, format="json").status_code, 503)
        with self.settings(AUTH_PUBLIC_ORIGIN="", DEBUG=False):
            response = self.client.post(FORGOT, {"email": self.agent.email}, format="json")
        self.assertEqual(response.status_code, 503)

    def test_reset_expires_rejects_weak_or_reused_codes_and_revokes_credentials(self):
        self.client.credentials()
        login = {"email": self.agent.email, "password": OLD}
        legacy = self.client.post(LOGIN, login, format="json").data
        rotated = self.client.post(LOGIN, {**login, "session_mode": "rotating"}, format="json").data
        ticket = issue_ticket(self.agent, AccessToken(rotated["access"]))
        expired, _ = recovery.issue_django_code(self.agent)
        PasswordResetToken.objects.filter(token=recovery.digest(expired)).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertEqual(self.reset(expired).status_code, 400)
        code, _ = recovery.issue_django_code(self.agent)
        self.assertEqual(self.reset(code, "weak").status_code, 400)
        self.assertEqual(self.reset(code).status_code, 200)
        self.assertEqual(self.reset(code).status_code, 400)
        self.assertIsNone(redeem_ticket(ticket))
        for old in (legacy, rotated):
            response = self.client.get("/api/auth/profile/", HTTP_AUTHORIZATION=f"Bearer {old['access']}")
            self.assertEqual(response.status_code, 401)
            self.assertEqual(self.client.post("/api/auth/refresh/", {"refresh": old["refresh"]}, format="json").status_code, 401)
        self.assertEqual(self.client.post(LOGIN, login, format="json").status_code, 400)
        signed_in = self.client.post(LOGIN, {**login, "password": NEW}, format="json")
        self.assertEqual((signed_in.status_code, signed_in.data["role"], signed_in.data["user_id"]), (200, "AGENT", self.agent.pk))

    def test_platform_and_django_sessions_do_not_survive_reset(self):
        admin = self.account("root", "SUPER_ADMIN", is_superuser=True, is_staff=True)
        credentials = {"identifier": admin.email, "password": OLD}
        token = self.client.post("/api/platform/token/", credentials, format="json").data["access"]
        force_session = APIClient()
        self.assertTrue(force_session.login(username=admin.username, password=OLD))
        code, _ = recovery.issue_django_code(admin)
        self.assertEqual(self.reset(code).status_code, 200)
        self.assertEqual(self.client.get("/api/platform/token/", HTTP_AUTHORIZATION=f"Bearer {token}").status_code, 401)
        self.assertIsNone(force_session.get("/api/platform/session/").data["user"])
        response = self.client.post("/api/platform/token/", {**credentials, "password": NEW}, format="json")
        self.assertEqual(response.data["user"]["id"], admin.pk)

    def test_existing_email_change_revokes_old_challenge(self):
        code, _ = recovery.issue_django_code(self.agent)
        self.agent.email = "new-agent@example.test"
        self.agent.save(update_fields=["email"])
        self.assertEqual(self.reset(code).status_code, 400)

    def test_revoked_websocket_cannot_receive_realtime_hints(self):
        socket = SyncConsumer()
        socket.company_id = self.brand.pk
        socket.hints_only = True
        socket.identity = {"user_id": self.agent.pk}
        socket.send_json = AsyncMock()
        socket.close = AsyncMock()
        event = {"payload": {"company_id": self.brand.pk, "entity": "item", "sequence": 2}}
        with patch("apps.sync.consumers._live_identity", new=AsyncMock(return_value=False)):
            async_to_sync(socket.sync_batch)({"events": [event]})
            async_to_sync(socket.sync_event)(event)
        socket.send_json.assert_not_awaited()
        self.assertEqual(socket.close.await_count, 2)
        socket.close.assert_awaited_with(code=CLOSE_STALE)

    def test_recovery_browser_form_requires_csrf_and_sets_no_store(self):
        browser = APIClient(enforce_csrf_checks=True)
        path = "/account/reset/agent/"
        response = browser.get(path)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response["Cache-Control"], "no-store")
        code, _ = recovery.issue_django_code(self.agent)
        payload = {"token": code, "password": NEW, "confirmation": NEW}
        self.assertEqual(browser.post(path, payload).status_code, 403)
        accepted = browser.post(path, payload, HTTP_X_CSRFTOKEN=browser.cookies["csrftoken"].value)
        self.assertContains(accepted, "Password updated")
        self.assertNotContains(accepted, code)

    def test_managed_password_reset_cannot_cross_tenants(self):
        actor = self.account("operator", "ADMIN", brand=self.brand)
        other_brand = Brand.objects.create(name="Other company")
        other = self.account("other", "AGENT", brand=other_brand)
        self.client.force_authenticate(actor)
        self.assertEqual(self.client.post(f"/api/auth/users/{other.pk}/password-reset/").status_code, 404)
        self.assertEqual(self.client.post(f"/api/auth/users/{self.agent.pk}/password-reset/").status_code, 202)
        self.assertEqual(RecoveryDelivery.objects.get().target_user_id, self.agent.pk)

    @override_settings(FIREBASE_AUTH_ENABLED=True, FIREBASE_ENROLLMENT_ENABLED=True)
    def test_activation_switches_authority_after_email_and_password_proof(self):
        code = recovery.new_code()
        entry = FirebaseEnrollment.objects.create(
            user=self.agent, email=self.agent.email, uid="fixture-uid", proof_digest=recovery.digest(code),
            auth_generation=0, expires_at=timezone.now() + timedelta(minutes=5),
        )
        old_access = self.client.post(LOGIN, {"email": self.agent.email, "password": OLD}, format="json").data["access"]
        with patch("apps.accounts.firebase_identity.get_user", return_value=None), patch(
            "apps.accounts.firebase_identity.create_disabled",
        ) as create:
            with self.assertRaises(recovery.InvalidRecoveryLink):
                complete_enrollment(code, "wrong-password", NEW)
            create.assert_not_called()
            self.assertEqual(complete_enrollment(code, OLD, NEW), (self.agent.pk, "agent"))
            create.assert_called_once_with(entry.uid, self.agent.email, NEW)
        self.agent.refresh_from_db()
        self.assertEqual(self.agent.firebase_uid, entry.uid)
        self.assertFalse(self.agent.has_usable_password())
        self.assertTrue(self.agent.firebase_sync_pending)
        self.assertEqual(self.client.get("/api/auth/profile/", HTTP_AUTHORIZATION=f"Bearer {old_access}").status_code, 401)

        with patch("apps.accounts.firebase_identity.get_user") as remote, patch(
            "apps.accounts.firebase_identity.update_user",
        ) as update, patch("apps.accounts.firebase_identity.revoke"):
            remote.return_value.email = self.agent.email
            sync_firebase_account(self.agent.pk)
            update.assert_called_once_with(entry.uid, disabled=False)

        with patch("apps.accounts.firebase_identity.authenticate_password", return_value=123), patch(
            "apps.accounts.firebase_identity.session_is_current", return_value=True,
        ) as current:
            auth = self.client.post(LOGIN, {"email": self.agent.email, "password": NEW}, format="json")
            self.assertEqual(auth.status_code, 200)
            firebase_access = auth.data["access"]
            self.assertEqual(self.client.get("/api/auth/profile/", HTTP_AUTHORIZATION=f"Bearer {firebase_access}").status_code, 200)
            current.return_value = False
            self.assertEqual(self.client.get("/api/auth/profile/", HTTP_AUTHORIZATION=f"Bearer {firebase_access}").status_code, 401)

    def test_firebase_delivery_uses_hosted_return_without_a_django_code(self):
        User.objects.filter(pk=self.agent.pk).update(firebase_uid="firebase-agent")
        response = self.client.post(FORGOT, {"email": self.agent.email, "client": "agent"}, format="json")
        self.assertEqual(response.status_code, 202)
        delivery = RecoveryDelivery.objects.get()
        with patch("apps.accounts.firebase_identity.send_reset", side_effect=firebase_identity.FirebaseUnavailable()) as send:
            recovery.deliver_once(delivery.pk)
            recovery.deliver_once(delivery.pk)
            send.assert_called_once_with(self.agent, "https://recovery.example.test/account/return/agent/", "127.0.0.1")
        delivery.refresh_from_db()
        self.assertEqual(delivery.result, "failed")
        self.assertFalse(PasswordResetToken.objects.exists())

    def test_verified_email_change_preserves_firebase_uid_and_revokes_old_session_generation(self):
        User.objects.filter(pk=self.agent.pk).update(firebase_uid="firebase-agent")
        code = recovery.new_code()
        FirebaseEmailChange.objects.create(
            user=self.agent, email="new@example.test", proof_digest=recovery.digest(code), auth_generation=0,
            expires_at=timezone.now() + timedelta(minutes=5),
        )
        with patch("apps.accounts.firebase_identity.authenticate_password", side_effect=firebase_identity.FirebaseRejected()):
            with self.assertRaises(recovery.InvalidRecoveryLink):
                complete_email_change(code, "wrong-password")
        self.assertEqual(User.objects.get(pk=self.agent.pk).email, self.agent.email)
        with patch("apps.accounts.firebase_identity.authenticate_password", return_value=123):
            self.assertEqual(complete_email_change(code, OLD), (self.agent.pk, "agent"))
        with patch("apps.accounts.firebase_identity.get_user", return_value=SimpleNamespace(email=self.agent.email)), patch(
            "apps.accounts.firebase_identity.update_user",
        ) as update, patch("apps.accounts.firebase_identity.revoke") as revoke:
            sync_firebase_account(self.agent.pk)
            update.assert_called_once_with("firebase-agent", disabled=False, email="new@example.test", email_verified=True)
            revoke.assert_called_once_with("firebase-agent")
        self.agent.refresh_from_db()
        self.assertEqual((self.agent.email, self.agent.firebase_uid, self.agent.auth_generation), ("new@example.test", "firebase-agent", 1))
        self.assertFalse(FirebaseEmailChange.objects.exists())

    def test_audit_is_read_only(self):
        output = StringIO()
        call_command("manage_firebase_auth", stdout=output)
        self.assertIn("Dry run accounts", output.getvalue())
        self.assertNotIn(self.agent.email, output.getvalue())
        self.assertFalse(FirebaseEnrollment.objects.exists())

    def test_unrelated_firebase_uid_and_revoked_auth_time_are_rejected(self):
        self.agent.firebase_uid = "expected-uid"
        valid_claims = {
            "uid": self.agent.firebase_uid, "email": self.agent.email, "email_verified": True,
            "firebase": {"sign_in_provider": "password"}, "auth_time": 101,
        }
        with patch("apps.accounts.firebase_identity._identity_request", return_value={"idToken": "fixture-token"}), patch(
            "apps.accounts.firebase_identity.firebase_app", return_value="fixture-app",
        ), patch("apps.accounts.firebase_identity.auth.verify_id_token", return_value={**valid_claims, "uid": "unmapped"}) as verify, patch(
            "apps.accounts.firebase_identity.get_user",
            return_value=SimpleNamespace(disabled=False, email_verified=True, email=self.agent.email, tokens_valid_after_timestamp=101000),
        ) as remote:
            with self.assertRaises(firebase_identity.FirebaseRejected):
                firebase_identity.authenticate_password(self.agent, NEW)
            verify.assert_called_once_with("fixture-token", app="fixture-app", check_revoked=True)
            verify.return_value = valid_claims
            with self.assertRaises(firebase_identity.FirebaseRejected):
                firebase_identity.authenticate_password(self.agent, NEW)
            remote.return_value.tokens_valid_after_timestamp = 100000
            self.assertEqual(firebase_identity.authenticate_password(self.agent, NEW), 101)


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL row locking")
@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class ConcurrentPasswordRecoveryTests(TransactionTestCase):
    def test_only_one_request_can_consume_a_code(self):
        account = User.objects.create_user("recovery-race", email="race@example.test", password=OLD)
        code, _ = recovery.issue_django_code(account)
        barrier = Barrier(2)

        def contender():
            close_old_connections()
            try:
                barrier.wait(timeout=5)
                recovery.reset_password(code, NEW)
                return True
            except recovery.InvalidRecoveryLink:
                return False
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual([future.result(timeout=10) for future in [pool.submit(contender) for _ in range(2)]],
                                  [True, False])
