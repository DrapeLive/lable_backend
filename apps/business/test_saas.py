from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.agents.models import Agent
from apps.business.models import Brand, CompanySubscription, SubscriptionOrderUsage, SubscriptionPlan
from apps.customers.models import Customer
from apps.items.models import ItemVariantSize
from apps.orders.models import Order, OrderItem


class SaaSOperationsTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.free = SubscriptionPlan.objects.create(
            code="free", agents=1, customers=1, items=1, orders=1, sub_admins=0,
        )
        cls.company = Brand.objects.create(name="Warehouse", email="warehouse@example.com")
        cls.other = Brand.objects.create(name="Other", email="other@example.com")
        CompanySubscription.objects.create(brand=cls.company, plan=cls.free, starts_at=timezone.now())
        cls.admin = User.objects.create_user(
            username="owner", email="owner@example.com", role="ADMIN", brand=cls.company,
        )
        cls.agent_user = User.objects.create_user(
            username="agent", email="agent@example.com", role="AGENT", brand=cls.company,
        )
        cls.agent = Agent.objects.create(user=cls.agent_user, contact="123")
        cls.customer = Customer.objects.create(name="Buyer", company=cls.company, agent=cls.agent)

    def setUp(self):
        self.client = APIClient()
        self.client.force_authenticate(self.admin)

    def create_chart(self):
        response = self.client.post("/api/items/types/", {
            "code": "shoes", "name": "Shoes", "sizes": ["20", "22", "24"],
            "ranges": [
                {"label": "20–24", "use": "item", "members": ["20", "22", "24"]},
                {"label": "22", "use": "item", "members": ["22"]},
                {"label": "20–24", "use": "order", "members": ["20", "22", "24"]},
                {"label": "22–24", "use": "order", "members": ["22", "24"]},
            ],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def create_item(self, chart):
        response = self.client.post("/api/items/", {
            "name": "Sample", "price": "200.00", "item_type_id": chart["id"],
            "variants": [{"sizes": [{"size_range_id": chart["item_creation_sizes"][0]["id"], "quantity": 20}]}],
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return response.data

    def test_new_products_require_a_chart_but_legacy_products_remain_editable(self):
        from apps.items.models import Item, ItemVariant

        response = self.client.post("/api/items/", {
            "name": "New legacy product", "price": "200", "type": "gents", "variants": [],
        }, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        self.assertIn("item_type_id", response.data)

        product = Item.objects.create(brand=self.company, name="Existing product", price=200, type="gents")
        Brand.objects.filter(pk=self.company.pk).update(range_protocol_required=True)
        self.admin.refresh_from_db()
        updated = self.client.patch(f"/api/items/{product.pk}/", {"name": "Renamed product"}, format="json")
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(updated.data["name"], "Renamed product")
        self.assertIsNone(updated.data["item_type_id"])
        self.assertIsNone(updated.data["size_chart_name"])
        variant = ItemVariant.objects.create(item=product)
        ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=4)
        stock = self.client.get(f"/api/items/stock-list/?item={product.pk}")
        self.assertEqual(stock.status_code, 200, stock.data)
        self.assertEqual(stock.data[0]["inventory_totals"], {"stock": 4, "pieces": 12, "value": "2400.00"})
        legacy_ranges = self.client.get("/api/items/size-ranges")
        self.assertEqual(legacy_ranges.status_code, 200, legacy_ranges.data)
        self.assertIn("M,L,XL", legacy_ranges.data["order_creation_sizes_by_type"]["gents"])
        self.assertNotIn("kids", legacy_ranges.data["order_creation_sizes_by_type"])

    def test_overlapping_ranges_and_cancellation_use_original_members(self):
        chart = self.create_chart()
        item = self.create_item(chart)
        variant = item["variants"][0]
        self.assertEqual(item["size_chart_name"], "Shoes")
        self.assertNotIn("category", item)
        self.assertNotIn("sizes", variant)
        self.assertEqual(item["order_creation_sizes"][0]["quantity"], 20)
        request = {
            "variant_id": variant["id"], "size_range_id": chart["item_creation_sizes"][1]["id"],
            "quantity": -2, "operation": "f573839e-f653-4283-b333-8d3ee2f390b0",
        }
        for _ in range(2):
            result = self.client.post(f"/api/items/{item['id']}/variant-stock/", request, format="json")
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual([row["quantity"] for row in result.data["order_creation_sizes"]], [18, 18])
        order = Order.objects.create(customer=self.customer, agent=self.agent, created_by=self.admin)
        result = self.client.post(f"/api/orders/{order.pk}/add-item/", {
            "qr_code": variant["qr_code"], "quantity": 3,
            "size_range_id": chart["order_creation_sizes"][0]["id"],
        }, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        line = OrderItem.objects.get(order=order)
        self.assertEqual(line.size_members, ["20", "22", "24"])
        self.assertEqual(line.pieces_per_set, 3)
        result = self.client.put(f"/api/items/types/{chart['id']}/", {
            "code": chart["code"], "name": chart["name"], "sizes": chart["sizes"],
            "ranges": [
                {"label": "20–24", "use": "item", "members": ["20", "22", "24"]},
                {"label": "20–24", "use": "order", "members": ["20", "24"]},
            ],
        }, format="json")
        self.assertEqual(result.status_code, 200, result.data)
        result = self.client.delete(f"/api/orders/{order.pk}/delete-item/{line.pk}/")
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(dict(ItemVariantSize.objects.values_list("size", "stock")), {
            "20": 20, "22": 18, "24": 20,
        })
        stock = self.client.get(f"/api/items/stock-list/?item={item['id']}")
        self.assertEqual(stock.status_code, 200, stock.data)
        self.assertEqual(stock.data[0]["inventory_totals"], {"stock": 58, "pieces": 58, "value": "11600.00"})

    def test_item_and_order_limits_and_tenant_scope(self):
        chart = self.create_chart()
        item = self.create_item(chart)
        result = self.client.post("/api/items/", {
            "name": "Over quota", "price": "100.00", "item_type_id": chart["id"], "variants": [],
        }, format="json")
        self.assertEqual(result.status_code, 409, result.data)
        self.assertEqual(result.json()["code"], "plan_limit_reached")
        variant = item["variants"][0]
        for index in range(2):
            order = Order.objects.create(customer=self.customer, agent=self.agent, created_by=self.admin)
            result = self.client.post(f"/api/orders/{order.pk}/add-item/", {
                "qr_code": variant["qr_code"], "quantity": 1,
                "size_range_id": chart["order_creation_sizes"][0]["id"],
            }, format="json")
            self.assertEqual(result.status_code, 201, result.data)
            result = self.client.post(f"/api/orders/{order.pk}/place-order/", {}, format="json")
            self.assertEqual(result.status_code, 200 if index == 0 else 409, result.data)
        self.assertEqual(SubscriptionOrderUsage.objects.count(), 1)
        outsider = User.objects.create_user(
            username="other", email="other-user@example.com", role="ADMIN", brand=self.other,
        )
        self.client.force_authenticate(outsider)
        self.assertEqual(self.client.get(f"/api/items/types/{chart['id']}/").status_code, 404)
        self.assertEqual(self.client.get(f"/api/items/{item['id']}/").status_code, 404)

    def test_sub_admin_cannot_edit_charts_or_platform(self):
        sub_admin = User.objects.create_user(
            username="staff", email="staff@example.com", role="SUB_ADMIN", brand=self.company,
        )
        self.client.force_authenticate(sub_admin)
        self.assertEqual(self.client.get("/api/subscription/").status_code, 200)
        self.assertEqual(self.client.get("/api/items/types/?configure=1").status_code, 403)
        self.assertEqual(self.client.get("/api/platform/companies/").status_code, 403)

    def test_legacy_migration_preserves_bundled_stock_and_orders(self):
        from django.core.management import call_command
        from apps.items.models import Item, ItemVariant

        item = Item.objects.create(brand=self.company, name="Old shirt", price=10, type="gents")
        variant = ItemVariant.objects.create(item=item)
        ItemVariantSize.objects.create(item_variant=variant, size="M,L,XL", stock=8)
        order = Order.objects.create(customer=self.customer, agent=self.agent, status="PENDING")
        line = OrderItem.objects.create(
            order=order, item=item, variant=variant, item_type="gents",
            size_group="M,L,XL", quantity=2, stock_reserved=True,
        )

        call_command("migrate_size_charts", company=self.company.pk)
        item.refresh_from_db()
        self.assertIsNone(item.item_type_id)
        call_command("migrate_size_charts", company=self.company.pk, apply=True)
        call_command("migrate_size_charts", company=self.company.pk, apply=True)
        line.refresh_from_db()
        self.assertEqual(line.size_members, ["M", "L", "XL"])
        self.assertEqual(line.pieces_per_set, 3)
        self.assertEqual(dict(variant.sizes.values_list("size", "stock")), {"M": 8, "L": 8, "XL": 8})

    def test_whatsapp_outbox_checks_consent_plan_and_delivery_identity(self):
        from unittest.mock import Mock, patch

        from django.test import override_settings
        from apps.notification.models import WhatsAppConfiguration, WhatsAppDelivery
        from apps.notification.whatsapp import deliver_whatsapp_statuses, enqueue_status

        config = WhatsAppConfiguration.objects.create(
            brand=self.company, phone_number_id="123", placed_template="order_placed",
            dispatched_template="order_dispatched", enabled=True,
        )
        self.customer.contact = "+919876543210"
        self.customer.whatsapp_opt_in = True
        self.customer.save(update_fields=["contact", "whatsapp_opt_in"])
        order = Order.objects.create(customer=self.customer, agent=self.agent)
        enqueue_status(order, self.company.pk, "PLACED")
        self.assertFalse(WhatsAppDelivery.objects.exists())
        self.free.whatsapp = True
        self.free.save(update_fields=["whatsapp"])
        enqueue_status(order, self.company.pk, "PLACED")
        enqueue_status(order, self.company.pk, "PLACED")
        delivery = WhatsAppDelivery.objects.get(configuration=config)
        reply = Mock(ok=True)
        reply.json.return_value = {"messages": [{"id": "example-message"}]}
        with override_settings(WHATSAPP_SENDERS={"123": {"brand_id": self.company.pk, "token": "example-token"}}):
            with patch("apps.notification.whatsapp.requests.post", return_value=reply) as send:
                deliver_whatsapp_statuses()
                deliver_whatsapp_statuses()
        send.assert_called_once()
        delivery.refresh_from_db()
        self.assertEqual(delivery.state, "ACCEPTED")
        self.assertEqual(delivery.provider_id, "example-message")

    def test_migrated_item_media_requires_the_signed_url(self):
        from pathlib import Path
        from tempfile import TemporaryDirectory
        from urllib.parse import urlsplit

        from django.test import override_settings
        from apps.items.models import ItemVariant

        item = self.create_item(self.create_chart())
        Brand.objects.filter(pk=self.company.pk).update(range_protocol_required=True)
        filename = f"items/{item['id']}/example.jpg"
        ItemVariant.objects.filter(pk=item["variants"][0]["id"]).update(image=filename)
        with TemporaryDirectory() as directory, override_settings(MEDIA_ROOT=directory):
            path = Path(directory) / filename
            path.parent.mkdir(parents=True)
            path.write_bytes(b"example")
            response = self.client.get(f"/api/items/{item['id']}/")
            self.assertEqual(response.status_code, 200, response.data)
            link = urlsplit(response.data["variants"][0]["image"])
            self.assertEqual(self.client.get(link.path).status_code, 404)
            self.assertEqual(self.client.get(f"{link.path}?{link.query}").status_code, 200)

    def test_platform_api_creates_a_free_company_and_console_routes_are_retired(self):
        root = User.objects.create_superuser("platform", "platform@example.com", "example-password")
        self.client.force_authenticate(root)
        for path in ("/super-admin/", "/super-admin/login/", "/super-admin/logout/",
                     "/super-admin/companies/1/", "/super-admin/plans/free/"):
            self.assertEqual(self.client.get(path).status_code, 404)
        response = self.client.post("/api/platform/companies/", {
            "name": "New Company", "email": "new-company@example.com", "phone": "123",
            "address_line1": "Warehouse", "gst": "",
        }, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        company = Brand.objects.get(name="New Company")
        self.assertEqual(company.subscription.plan_id, "free")
        self.assertTrue(company.range_protocol_required)
