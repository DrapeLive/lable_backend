import sys
import types
from unittest import mock
from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.agents.models import Agent
from apps.business.models import Brand
from apps.customers.models import Customer
from apps.orders.models import Order
from apps.notification.models import DeviceToken
from apps.notification.order_notifications import AGENT_ORDER_PLACED, AGENT_ORDER_TITLE
from apps.notification.utils import admin_user_ids, notify_user_safely

User = get_user_model()

REGISTER_URL = "/api/notification/register-token/"
UNREGISTER_URL = "/api/notification/unregister-token/"


class RetiredNotificationRoutesTests(TestCase):
    def test_whatsapp_routes_are_gone(self):
        self.assertEqual(self.client.get("/api/notification/whatsapp/").status_code, 404)
        self.assertEqual(self.client.post("/api/notification/whatsapp/webhook/").status_code, 404)


def get_auth_header(user):
    refresh = RefreshToken.for_user(user)
    return {"HTTP_AUTHORIZATION": f"Bearer {refresh.access_token}"}


class DeviceTokenEndpointTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="admin1",
            email="admin1@test.com",
            password="pass1234",
            role="ADMIN",
        )
        self.other = User.objects.create_user(
            username="admin2",
            email="admin2@test.com",
            password="pass1234",
            role="ADMIN",
        )

    def test_register_requires_auth(self):
        response = self.client.post(REGISTER_URL, {"token": "abc"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_register_creates_token(self):
        self.client.credentials(**get_auth_header(self.user))
        response = self.client.post(
            REGISTER_URL, {"token": "tok-1", "platform": "android"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(DeviceToken.objects.filter(user=self.user, token="tok-1").exists())

    def test_register_reassigns_token_to_new_user(self):
        DeviceToken.objects.create(user=self.other, token="tok-1", platform="android")
        self.client.credentials(**get_auth_header(self.user))
        response = self.client.post(
            REGISTER_URL, {"token": "tok-1", "platform": "ios"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        token = DeviceToken.objects.get(token="tok-1")
        self.assertEqual(token.user, self.user)
        self.assertEqual(token.platform, "ios")

    def test_register_rejects_unsupported_platform(self):
        self.client.credentials(**get_auth_header(self.user))
        response = self.client.post(
            REGISTER_URL, {"token": "tok-1", "platform": "windows"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_register_requires_token(self):
        self.client.credentials(**get_auth_header(self.user))
        response = self.client.post(REGISTER_URL, {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_unregister_removes_token(self):
        DeviceToken.objects.create(user=self.user, token="tok-1", platform="android")
        self.client.credentials(**get_auth_header(self.user))
        response = self.client.post(UNREGISTER_URL, {"token": "tok-1"}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(DeviceToken.objects.filter(token="tok-1").exists())

    def test_unregister_does_not_delete_other_users_token(self):
        DeviceToken.objects.create(user=self.other, token="tok-1", platform="android")
        self.client.credentials(**get_auth_header(self.user))
        self.client.post(UNREGISTER_URL, {"token": "tok-1"}, format="json")
        self.assertTrue(DeviceToken.objects.filter(token="tok-1", user=self.other).exists())

    def test_rotating_tokens_only_replaces_the_users_previous_device_token(self):
        DeviceToken.objects.create(user=self.user, token="old")
        DeviceToken.objects.create(user=self.user, token="second-device")
        DeviceToken.objects.create(user=self.other, token="other")
        self.client.credentials(**get_auth_header(self.user))
        response = self.client.post(REGISTER_URL, {"token": "new", "previous_token": "old"}, format="json")
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(DeviceToken.objects.filter(user=self.user).values_list("token", flat=True), ["new", "second-device"])
        self.client.post(REGISTER_URL, {"token": "new", "previous_token": "other"}, format="json")
        self.assertTrue(DeviceToken.objects.filter(user=self.other, token="other").exists())


class OrderNotificationSettingsTests(TestCase):
    url = "/api/notification/order-notifications/"

    def setUp(self):
        self.brand = Brand.objects.create(name="Company")
        other_brand = Brand.objects.create(name="Other company")
        self.requester = User.objects.create_user("requester", email="requester@example.test", brand=self.brand, role="ADMIN")
        self.admin = User.objects.create_user("eligible", email="eligible@example.test", brand=self.brand, role="ADMIN")
        self.active_agent = User.objects.create_user("agent", email="agent@example.test", brand=self.brand, role="AGENT")
        self.scoped = User.objects.create_user("scoped", email="scoped@example.test", brand=self.brand, role="ADMIN", business="kids")
        self.inactive = User.objects.create_user("inactive", email="inactive@example.test", brand=self.brand, role="ADMIN", is_active=False)
        self.foreign = User.objects.create_user("outside", email="outside@example.test", brand=other_brand, role="ADMIN")
        self.client = APIClient()
        self.client.force_authenticate(self.requester)

    def test_company_admin_can_select_or_clear_one_recipient(self):
        available = self.client.get(self.url)
        self.assertEqual(available.status_code, 200)
        self.assertCountEqual([row["id"] for row in available.data["admins"]], [self.requester.pk, self.admin.pk])
        chosen = self.client.put(self.url, {"admin_id": self.admin.pk}, format="json")
        self.assertEqual(chosen.status_code, 200)
        self.assertEqual(chosen.data["admin_id"], self.admin.pk)
        self.brand.refresh_from_db()
        self.assertEqual(self.brand.order_notification_admin_id, self.admin.pk)
        cleared = self.client.put(self.url, {"admin_id": None}, format="json")
        self.assertEqual(cleared.status_code, 200)
        self.assertIsNone(cleared.data["admin_id"])

    def test_rejects_ineligible_candidates_and_agent_changes(self):
        for user in (self.active_agent, self.scoped, self.inactive, self.foreign):
            with self.subTest(role=user.role, user_id=user.pk):
                self.assertEqual(self.client.put(self.url, {"admin_id": user.pk}, format="json").status_code, 400)
        self.client.force_authenticate(self.active_agent)
        self.assertEqual(self.client.put(self.url, {"admin_id": self.admin.pk}, format="json").status_code, 403)


class QueuedOrderNotificationTests(TestCase):
    def setUp(self):
        self.company = Brand.objects.create(name="Company")
        self.recipient = User.objects.create_user("selected", email="selected@example.test", brand=self.company, role="ADMIN")
        self.other = User.objects.create_user("other", email="other@example.test", brand=self.company, role="ADMIN")
        agent_user = User.objects.create_user("agent", email="agent@example.test", brand=self.company, role="AGENT")
        agent = Agent.objects.create(user=agent_user)
        customer = Customer.objects.create(name="Customer", company=self.company, agent=agent)
        self.order = Order.objects.create(customer=customer, agent=agent, created_by=agent_user, status="PENDING")
        self.company.order_notification_admin = self.recipient
        self.company.save(update_fields=["order_notification_admin"])
        self.data = {
            "event": AGENT_ORDER_PLACED, "order_id": str(self.order.pk),
            "brand_id": str(self.company.pk), "recipient_user_id": str(self.recipient.pk),
        }
        self.notice = {
            "brand_id": self.company.pk, "dataset_id": None, "workspace_revision": None,
            "order_id": self.order.pk,
        }

    def eligible(self):
        from apps.notification.tasks import _eligible_recipient

        return _eligible_recipient(self.recipient.pk, self.notice, AGENT_ORDER_TITLE, self.data)

    def test_discards_queued_order_after_recipient_changes(self):
        self.assertTrue(self.eligible())
        self.company.order_notification_admin = self.other
        self.company.save(update_fields=["order_notification_admin"])
        self.assertFalse(self.eligible())

    def test_discards_queued_order_after_recipient_loses_access(self):
        self.assertTrue(self.eligible())
        self.recipient.business = "kids"
        self.recipient.save(update_fields=["business"])
        self.assertFalse(self.eligible())

    def test_fcm_sends_to_designated_admin_devices_only(self):
        from apps.notification.tasks import send_fcm_to_user

        DeviceToken.objects.create(user=self.recipient, token="phone")
        DeviceToken.objects.create(user=self.recipient, token="tablet")
        DeviceToken.objects.create(user=self.other, token="other")
        with mock.patch("apps.notification.tasks._get_fcm_app", return_value=object()), mock.patch(
            "apps.notification.tasks.submit_fcm",
        ) as send:
            send_fcm_to_user.run(self.recipient.pk, AGENT_ORDER_TITLE, "Message", data=self.data, commercial_notice=self.notice)
        self.assertCountEqual([call.args[1] for call in send.call_args_list], ["phone", "tablet"])


class NotifyDispatchTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="admin1",
            email="admin1@test.com",
            password="pass1234",
            role="ADMIN",
        )
        self.super = User.objects.create_superuser(
            username="super1", email="super1@test.com", password="pass1234"
        )
        self.agent = User.objects.create_user(
            username="agent1",
            email="agent1@test.com",
            password="pass1234",
            role="AGENT",
        )

    def test_admin_user_ids_excludes_agents(self):
        ids = admin_user_ids()
        self.assertIn(self.user.id, ids)
        self.assertIn(self.super.id, ids)
        self.assertNotIn(self.agent.id, ids)

    @mock.patch("apps.notification.utils.send_fcm_to_user")
    @mock.patch("apps.notification.utils.send_push_to_user")
    def test_notify_queues_web_and_fcm(self, web, fcm):
        notify_user_safely(self.user.id, "Title", "Body")
        web.apply_async.assert_called_once()
        fcm.apply_async.assert_called_once()

    @mock.patch("apps.notification.utils.send_fcm_to_user")
    @mock.patch("apps.notification.utils.send_push_to_user")
    def test_broker_web_failure_still_queues_fcm(self, web, fcm):
        web.apply_async.side_effect = RuntimeError("broker down")
        notify_user_safely(self.user.id, "Title", "Body")
        fcm.apply_async.assert_called_once()


class SendFcmTaskTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="admin1",
            email="admin1@test.com",
            password="pass1234",
            role="ADMIN",
        )

    @override_settings(FIREBASE_CREDENTIALS=None)
    def test_skips_when_not_configured(self):
        from apps.notification.tasks import send_fcm_to_user
        result = send_fcm_to_user.run(self.user.id, "T", "B")
        self.assertIsNone(result)

    def _fake_firebase(self, send_impl):
        class Message:
            def __init__(self, **kw):
                self.notification = kw.get("notification")
                self.token = None

        messaging = types.ModuleType("firebase_admin.messaging")
        messaging.Message = Message
        messaging.Notification = lambda title=None, body=None: {"title": title, "body": body}
        messaging.send = send_impl
        firebase_admin = types.ModuleType("firebase_admin")
        firebase_admin.messaging = messaging
        return firebase_admin

    def test_sends_to_each_device_and_deletes_stale(self):
        DeviceToken.objects.create(user=self.user, token="valid", platform="android")
        DeviceToken.objects.create(
            user=self.user, token="stale", platform="android"
        )

        sent = []

        def send_impl(message, app=None):
            sent.append(message.token)
            if message.token == "stale":
                err = Exception("not registered")
                err.code = "messaging/registration-token-not-registered"
                raise err
            return "1"

        firebase_admin = self._fake_firebase(send_impl)

        with mock.patch.dict(sys.modules, {"firebase_admin": firebase_admin}), mock.patch(
            "apps.notification.tasks._get_fcm_app", return_value=object()
        ):
            from apps.notification.tasks import send_fcm_to_user
            send_fcm_to_user.run(self.user.id, "Title", "Body")

        self.assertEqual(sorted(sent), ["stale", "valid"])
        self.assertEqual(
            list(DeviceToken.objects.values_list("token", flat=True)), ["valid"]
        )
