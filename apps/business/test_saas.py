from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.agents.models import Agent
from apps.business.models import Brand, CompanySubscription, SubscriptionOrderUsage, SubscriptionPlan
from apps.customers.models import Customer
from apps.items.models import Item, ItemCategory, ItemType, ItemVariantSize, SizeRange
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
        self.assertEqual(item["category"], "")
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

    def test_sub_admin_cannot_access_admin_only_surfaces(self):
        sub_admin = User.objects.create_user(
            username="staff", email="staff@example.com", role="SUB_ADMIN", brand=self.company,
        )
        self.client.force_authenticate(sub_admin)
        self.assertEqual(self.client.get("/api/subscription/").status_code, 403)
        self.assertEqual(self.client.get("/api/items/types/?configure=1").status_code, 403)
        self.assertEqual(self.client.get("/api/platform/companies/").status_code, 403)
        self.assertEqual(self.client.get("/api/notification/order-notifications/").status_code, 403)
        self.assertEqual(self.client.get("/api/sub-admins/").status_code, 403)

    def test_delete_size_chart_preserves_history_and_hides_it_from_catalogue(self):
        chart = self.create_chart()
        product = self.create_item(chart)
        endpoint = f"/api/items/types/{chart['id']}/"
        blocked = self.client.delete(endpoint)
        self.assertEqual(blocked.status_code, 409, blocked.data)
        self.assertEqual(blocked.data["code"], "size_chart_in_use")

        range_id = chart["order_creation_sizes"][0]["id"]
        order = Order.objects.create(customer=self.customer, agent=self.agent, created_by=self.admin)
        line = self.client.post(f"/api/orders/{order.pk}/add-item/", {
            "qr_code": product["variants"][0]["qr_code"], "quantity": 1, "size_range_id": range_id,
        }, format="json")
        self.assertEqual(line.status_code, 201, line.data)
        self.admin.set_pin("123456")
        self.admin.save()
        product_url = f"/api/items/{product['id']}/"
        rejected = self.client.delete(product_url, {"pin": "654321"}, format="json")
        self.assertEqual(rejected.status_code, 403, rejected.data)
        deleted = self.client.delete(product_url, {"pin": "123456"}, format="json")
        self.assertEqual(deleted.status_code, 204, deleted.data)
        self.assertTrue(Item.objects.get(pk=product["id"]).is_deleted)

        response = self.client.delete(endpoint)
        self.assertEqual(response.status_code, 204, response.data)
        self.assertEqual(self.client.get(endpoint).status_code, 404)
        self.assertEqual(self.client.get("/api/items/types/?configure=1").data, [])
        self.assertEqual(self.client.get("/api/items/types/").data, [])
        self.assertEqual(self.client.delete(endpoint).status_code, 404)
        self.assertFalse(ItemType.objects.get(pk=chart["id"]).is_active)
        self.assertTrue(SizeRange.objects.filter(pk=range_id).exists())
        self.assertTrue(OrderItem.objects.filter(order=order, size_range_id=range_id).exists())
        duplicate = self.client.post("/api/items/types/", {
            "code": chart["code"], "name": chart["name"], "sizes": chart["sizes"],
            "ranges": [
                {"label": "20", "use": use, "members": ["20"]}
                for use in ("item", "order")
            ],
        }, format="json")
        self.assertEqual(duplicate.status_code, 400, duplicate.data)
        self.assertIn("code", duplicate.data)

    def test_delete_size_chart_is_tenant_scoped_and_blocks_category_defaults(self):
        chart = self.create_chart()
        endpoint = f"/api/items/types/{chart['id']}/"
        category = ItemCategory.objects.create(brand=self.company, name="Shoes", size_chart_id=chart["id"])
        outsider = User.objects.create_user(
            username="outside", email="outside@example.com", role="ADMIN", brand=self.other,
        )
        self.client.force_authenticate(outsider)
        self.assertEqual(self.client.delete(endpoint).status_code, 404)
        self.client.force_authenticate(self.agent_user)
        self.assertEqual(self.client.delete(endpoint).status_code, 403)
        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.delete("/api/items/types/").status_code, 405)
        blocked = self.client.delete(endpoint)
        self.assertEqual(blocked.status_code, 409, blocked.data)
        self.assertIn("Item Categories", blocked.data["detail"])
        category.refresh_from_db()
        self.assertEqual(category.size_chart_id, chart["id"])
        cleared = self.client.patch(
            f"/api/items/categories/{category.pk}/", {"size_chart_id": None}, format="json",
        )
        self.assertEqual(cleared.status_code, 200, cleared.data)
        self.assertEqual(self.client.delete(endpoint).status_code, 204)

    def test_delete_size_chart_blocks_active_tally_rules(self):
        from apps.tally.models import TallyCompanyConnection, TallyMappingRule, TallyStockMasterConfiguration

        chart = self.create_chart()
        endpoint = f"/api/items/types/{chart['id']}/"
        connection = TallyCompanyConnection.objects.create(company=self.company, external_id="catalogue")
        mapping = TallyStockMasterConfiguration.objects.create(
            company=self.company, connection=connection, category=f"size-chart:{chart['id']}",
        )
        self.assertEqual(self.client.delete(endpoint).status_code, 409)
        TallyStockMasterConfiguration.objects.filter(pk=mapping.pk).update(is_active=False)
        rule = TallyMappingRule.objects.create(
            company=self.company, connection=connection, rule_name="Chart rule",
            match_condition={"item_category": f"size-chart:0{chart['id']}"},
        )
        self.assertEqual(self.client.delete(endpoint).status_code, 409)
        TallyMappingRule.objects.filter(pk=rule.pk).update(is_active=False)
        self.assertEqual(self.client.delete(endpoint).status_code, 204)

    def test_categories_are_tenant_scoped_and_separate_from_range_inventory(self):
        chart = self.create_chart()
        other_category = ItemCategory.objects.create(brand=self.other, name="Other company's category")
        categories_url = "/api/items/categories/"
        created = self.client.post(categories_url, {"name": "Travel"}, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(self.client.get(categories_url).data, [created.data])
        self.assertEqual(self.client.get(f"{categories_url}{other_category.pk}/").status_code, 404)
        duplicate = self.client.post(categories_url, {"name": "Travel"}, format="json")
        self.assertEqual(duplicate.status_code, 400, duplicate.data)

        body = {
            "name": "Travel Shoes", "price": "200.00", "item_type_id": chart["id"],
            "variants": [{"sizes": [{"size_range_id": chart["item_creation_sizes"][0]["id"], "quantity": 10}]}],
        }
        rejected = self.client.post("/api/items/", {**body, "category": other_category.name}, format="json")
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertIn("category", rejected.data)
        result = self.client.post("/api/items/", {**body, "category": "Travel"}, format="json")
        self.assertEqual(result.status_code, 201, result.data)
        item = Item.objects.get(pk=result.data["id"])
        item_url = f"/api/items/{item.pk}/"
        chart_key = item.size_chart_key
        self.assertEqual(result.data["category"], "Travel")
        self.assertEqual(result.data["size_chart_name"], "Shoes")
        ranges = result.data["order_creation_sizes"]

        variant = result.data["variants"][0]
        order = Order.objects.create(customer=self.customer, agent=self.agent, created_by=self.admin)
        added = self.client.post(f"/api/orders/{order.pk}/add-item/", {
            "qr_code": variant["qr_code"], "quantity": 1,
            "size_range_id": chart["order_creation_sizes"][0]["id"],
        }, format="json")
        self.assertEqual(added.status_code, 201, added.data)
        placed = self.client.post(f"/api/orders/{order.pk}/place-order/", {}, format="json")
        self.assertEqual(placed.status_code, 200, placed.data)
        history = OrderItem.objects.filter(order=order).values_list("size_members", "pieces_per_set", "quantity").get()
        stock_before = dict(ItemVariantSize.objects.filter(item_variant__item=item).values_list("size", "stock"))

        category_url = f"{categories_url}{created.data['id']}/"
        renamed = self.client.patch(category_url, {"name": "Outdoor"}, format="json")
        self.assertEqual(renamed.status_code, 200, renamed.data)
        self.assertEqual(self.client.get(item_url).data["category"], "Travel")
        updated = self.client.patch(item_url, {"category": "Outdoor"}, format="json")
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(updated.data["item_type_id"], chart["id"])
        self.assertEqual([row["id"] for row in updated.data["order_creation_sizes"]], [row["id"] for row in ranges])
        item.refresh_from_db()
        self.assertEqual(item.size_chart_key, chart_key)
        self.assertEqual(dict(ItemVariantSize.objects.filter(item_variant__item=item).values_list("size", "stock")), stock_before)
        self.assertEqual(OrderItem.objects.filter(order=order).values_list("size_members", "pieces_per_set", "quantity").get(), history)

        snapshot = self.client.get("/api/items/sync/?protocol=2")
        self.assertEqual(snapshot.status_code, 200, snapshot.data)
        self.assertEqual(snapshot.data["size_options"]["category_metadata"], 1)
        self.assertEqual(snapshot.data["items"][0]["category"], "Outdoor")
        stock = self.client.get(f"/api/items/stock-list/?item={item.pk}").data[0]
        self.assertEqual(stock["category"], "Outdoor")
        self.assertEqual(stock["order_creation_sizes"], updated.data["order_creation_sizes"])
        analytics = self.client.get("/api/dashboard/analytics/").data["item_analytics"]
        self.assertEqual(analytics["categories"][0]["name"], "Outdoor")
        self.assertEqual(analytics["size_charts"][0]["name"], "Shoes")

        self.assertEqual(self.client.delete(category_url).status_code, 204)
        self.assertEqual(self.client.get(item_url).data["category"], "Outdoor")
        cleared = self.client.patch(item_url, {"category": ""}, format="json")
        self.assertEqual(cleared.data["category"], "")
        self.assertEqual(cleared.data["item_type_id"], chart["id"])

    def test_category_recovery_dry_run_is_scoped_and_idempotent(self):
        import json
        from io import StringIO
        from pathlib import Path
        from tempfile import TemporaryDirectory

        from django.core.management import call_command

        chart = self.create_chart()
        original = self.create_item(chart)
        product = Item.objects.get(pk=original["id"])
        product.category = "Travel"
        product.save(update_fields=["category"])
        ItemCategory.objects.create(brand=self.company, name="Travel")
        retained = Item.objects.create(brand=self.company, name="Updated", price=10, category="New label")
        outside = Item.objects.create(brand=self.other, name="Other product", price=10)
        output = StringIO()
        call_command("restore_item_categories", company=self.company.pk, export=True, stdout=output)
        payload = json.loads(output.getvalue())
        self.assertEqual(payload["categories"], ["Travel"])
        self.assertIn({"id": product.pk, "category": "Travel"}, payload["assignments"])
        payload["assignments"] = [
            {"id": product.pk, "category": "Travel"},
            {"id": retained.pk, "category": "Previous label"},
            {"id": outside.pk, "category": "Travel"},
        ]
        Item.objects.filter(pk=product.pk).update(category="")
        ItemCategory.objects.filter(brand=self.company).delete()
        with TemporaryDirectory() as directory:
            path = Path(directory) / "categories.json"
            path.write_text(json.dumps(payload), encoding="utf-8")
            report = StringIO()
            call_command("restore_item_categories", company=self.company.pk, input=path, stdout=report)
            self.assertIn(f"Products missing from company {self.company.pk}: {outside.pk}", report.getvalue())
            product.refresh_from_db()
            self.assertEqual(product.category, "")
            self.assertFalse(ItemCategory.objects.filter(brand=self.company).exists())
            call_command("restore_item_categories", company=self.company.pk, input=path, apply=True, stdout=StringIO())
            repeated = StringIO()
            call_command("restore_item_categories", company=self.company.pk, input=path, apply=True, stdout=repeated)
            self.assertIn("Product assignments: 0", repeated.getvalue())

        product.refresh_from_db()
        retained.refresh_from_db()
        outside.refresh_from_db()
        self.assertEqual(product.category, "Travel")
        self.assertEqual(product.item_type_id, chart["id"])
        self.assertEqual(retained.category, "New label")
        self.assertEqual(outside.category, "")
        self.assertEqual(ItemCategory.objects.filter(brand=self.company, name="Travel").count(), 1)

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
