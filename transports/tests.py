from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.test import APIClient

from apps.business.models import Brand
from apps.customers.models import Customer
from apps.orders.models import Order

from .models import Transport


class TransportAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.staff = users.create_user(username="staff", email="staff@example.com", role="ADMIN", is_staff=True)
        cls.company = Brand.objects.create(name="Buyer", email="buyer@example.com")
        cls.admin = users.create_user(
            username="admin", email="admin@example.com", role="ADMIN", brand=cls.company,
        )
        cls.sub_admin = users.create_user(
            username="sub-admin", email="sub-admin@example.com",
            role="SUB_ADMIN", brand=cls.company,
        )
        cls.carrier = Transport.objects.create(name="Road Freight")

    def setUp(self):
        self.client = APIClient()
        self.collection = "/api/transports/"
        self.detail = f"{self.collection}{self.carrier.pk}/"
        self.active = f"{self.collection}active/"

    def test_admins_can_create_transports_but_sub_admins_cannot(self):
        self.assertEqual(self.client.get(self.active).data[0]["id"], self.carrier.pk)
        self.assertFalse(self.client.options(self.collection).data["can_manage"])

        self.client.force_authenticate(self.admin)
        metadata = self.client.options(self.collection)
        self.assertFalse(metadata.data["can_manage"])
        self.assertTrue(metadata.data["can_create"])
        self.assertIn("POST", metadata.data["actions"])
        self.assertNotIn("PUT", metadata.data["actions"])
        self.assertNotIn("DELETE", metadata.data["actions"])
        created = self.client.post(
            self.collection, {"name": "Another company"}, format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        created_detail = f'{self.collection}{created.data["id"]}/'
        self.assertEqual(
            self.client.put(
                created_detail,
                {"name": "Changed"},
                format="json",
            ).status_code,
            403,
        )
        self.assertEqual(
            self.client.delete(created_detail).status_code,
            403,
        )

        self.client.force_authenticate(self.sub_admin)
        metadata = self.client.options(self.collection)
        self.assertFalse(metadata.data["can_manage"])
        self.assertFalse(metadata.data["can_create"])
        self.assertNotIn("POST", metadata.data.get("actions", {}))
        denied = self.client.post(
            self.collection, {"name": "Sub-admin company"}, format="json",
        )
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(self.client.get(self.detail).data["name"], "Road Freight")

    def test_staff_can_create_edit_activate_and_delete_transports(self):
        self.client.force_authenticate(self.staff)
        metadata = self.client.options(self.collection)
        self.assertTrue(metadata.data["can_manage"])
        self.assertTrue(metadata.data["can_create"])
        self.assertIn("POST", metadata.data["actions"])
        invalid = self.client.post(self.collection, {"name": " "}, format="json")
        self.assertEqual(invalid.status_code, 400)

        created = self.client.post(
            self.collection, {"name": "New Logistics", "is_active": False}, format="json",
        )
        self.assertEqual(created.status_code, 201, created.data)
        carrier_id = created.data["id"]
        detail = f"{self.collection}{carrier_id}/"
        self.assertIn(carrier_id, [row["id"] for row in self.client.get(self.collection).data])
        self.assertNotIn(carrier_id, [row["id"] for row in self.client.get(self.active).data])

        saved = self.client.put(detail, {"name": "New Road Logistics", "is_active": False}, format="json")
        self.assertEqual(saved.status_code, 200, saved.data)
        activated = self.client.patch(detail, {"is_active": True}, format="json")
        self.assertEqual(activated.status_code, 200, activated.data)
        self.assertIn(carrier_id, [row["id"] for row in self.client.get(self.active).data])

        customer = Customer.objects.create(
            company=self.company, name="Example Customer", preferred_transport_id=carrier_id,
        )
        order = Order.objects.create(
            customer=customer, preferred_transport_id=carrier_id, transport_company_id=carrier_id,
        )
        deactivated = self.client.patch(detail, {"is_active": False}, format="json")
        self.assertEqual(deactivated.status_code, 200, deactivated.data)
        self.assertNotIn(carrier_id, [row["id"] for row in self.client.get(self.active).data])
        order.refresh_from_db()
        self.assertEqual(order.transport_company_id, carrier_id)

        self.assertEqual(self.client.delete(detail).status_code, 204)
        self.assertEqual(self.client.get(detail).status_code, 404)
        customer.refresh_from_db()
        order.refresh_from_db()
        self.assertIsNone(customer.preferred_transport_id)
        self.assertIsNone(order.preferred_transport_id)
        self.assertIsNone(order.transport_company_id)
