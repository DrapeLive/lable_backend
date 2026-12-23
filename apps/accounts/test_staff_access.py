from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from rest_framework.exceptions import PermissionDenied
from rest_framework.test import APIClient

from apps.accounts.staff_access import (
    can,
    empty_permissions,
    full_permissions,
    normalize_permissions,
    permissions_for,
)
from apps.agents.models import Agent
from apps.business.models import Brand, PlatformAudit
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import Order
from apps.sync.tickets import issue_ticket, redeem_ticket

User = get_user_model()


def grant(*requirements):
    permissions = empty_permissions()
    for requirement in requirements:
        module, action = requirement.split(".", 1)
        permissions[module][action] = True
    return normalize_permissions(permissions)


class StaffAccessTestCase(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.brand = Brand.objects.create(name="Staff Company", email="staff-company@example.com")
        cls.other_brand = Brand.objects.create(name="Other Company", email="other-company@example.com")
        cls.admin = User.objects.create_user(
            username="company-owner", email="company-owner@example.com",
            password="owner-password-123", role="ADMIN", brand=cls.brand,
        )
        cls.other_admin = User.objects.create_user(
            username="other-owner", email="other-owner@example.com",
            password="owner-password-123", role="ADMIN", brand=cls.other_brand,
        )
        cls.agent_user = User.objects.create_user(
            username="company-agent", email="company-agent@example.com",
            password="agent-password-123", role="AGENT", brand=cls.brand,
        )
        cls.agent = Agent.objects.create(user=cls.agent_user, contact="1111111111")
        cls.customer = Customer.objects.create(
            name="Staff Customer", contact="2222222222", company=cls.brand, agent=cls.agent,
        )
        cls.other_customer = Customer.objects.create(
            name="Other Customer", contact="3333333333", company=cls.other_brand,
        )
        cls.item = Item.objects.create(
            name="Staff Shirt", price="250.00", type="gents", brand=cls.brand,
        )
        cls.variant = ItemVariant.objects.create(item=cls.item, qr_code=uuid4())
        cls.size = ItemVariantSize.objects.create(
            item_variant=cls.variant, size="M,L,XL", stock=10,
        )
        cls.order = Order.objects.create(
            customer=cls.customer, agent=cls.agent, created_by=cls.admin,
            status="PENDING",
        )

    def setUp(self):
        self.client = APIClient()
        self.counter = 0

    def make_sub(self, *requirements, pin="123456", active=True):
        self.counter += 1
        user = User.objects.create_user(
            username=f"sub-admin-{self.counter}",
            email=f"sub-admin-{self.counter}@example.com",
            password="sub-admin-password-123",
            role="SUB_ADMIN",
            brand=self.brand,
            is_active=active,
            subadmin_permissions=grant(*requirements),
        )
        if pin:
            user.set_pin(pin)
            user.save(update_fields=["pin"])
        return user

    def activate(self, user):
        self.client.force_authenticate(user)
        return self.client


class PermissionPolicyTests(StaffAccessTestCase):
    def test_admin_has_full_access_and_sub_admin_defaults_to_empty(self):
        self.assertEqual(permissions_for(self.admin), full_permissions())
        self.assertEqual(permissions_for(self.agent_user), empty_permissions())
        sub = self.make_sub()
        self.assertEqual(permissions_for(sub), empty_permissions())
        self.assertFalse(can(sub, "orders", "view"))

    def test_write_permission_implies_view_and_invalid_payloads_are_rejected(self):
        permissions = normalize_permissions({"customers": {"create": True}})
        self.assertTrue(permissions["customers"]["view"])
        self.assertFalse(permissions["customers"]["edit"])
        self.assertEqual(normalize_permissions({"unknown": {"view": True}}), empty_permissions())

        with self.assertRaises(ValueError):
            normalize_permissions({"customers": {"view": "yes"}}, strict=True)
        with self.assertRaises(ValueError):
            normalize_permissions({"customers": {"publish": True}}, strict=True)
        with self.assertRaises(ValueError):
            normalize_permissions({"reports": {"edit": True}}, strict=True)
        with self.assertRaises(ValueError):
            normalize_permissions(["customers"], strict=True)

    def test_permission_changes_apply_immediately(self):
        sub = self.make_sub("customers.view")
        self.activate(sub)
        self.assertEqual(self.client.get("/api/customers/").status_code, 200)
        sub.subadmin_permissions = grant("customers.view")
        sub.save(update_fields=["subadmin_permissions"])
        self.assertEqual(self.client.get("/api/customers/").status_code, 200)
        sub.subadmin_permissions = empty_permissions()
        sub.save(update_fields=["subadmin_permissions"])
        self.assertEqual(self.client.get("/api/customers/").status_code, 403)


class LoginAndManagementTests(StaffAccessTestCase):
    def test_sub_admin_login_and_profile_return_permissions(self):
        sub = self.make_sub("customers.view", "orders.view")
        sub.display_name = "Counter Staff"
        sub.save(update_fields=["display_name"])
        response = self.client.post("/api/auth/login/", {
            "email": sub.email, "username": sub.username, "password": "sub-admin-password-123",
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["role"], "SUB_ADMIN")
        self.assertEqual(response.data["display_name"], "Counter Staff")
        self.assertEqual(
            response.data["permissions"],
            grant("customers.view", "orders.view"),
        )

        profile = APIClient()
        profile.credentials(HTTP_AUTHORIZATION=f"Bearer {response.data['access']}")
        result = profile.get("/api/auth/profile/")
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data["permissions"], grant("customers.view", "orders.view"))

    def test_admin_manages_sub_admins_with_permissions_and_audit(self):
        self.client.force_authenticate(self.admin)
        created = self.client.post("/api/sub-admins/", {
            "username": "counter-one",
            "email": "counter-one@example.com",
            "display_name": "Counter One",
            "password": "counter-password-123",
            "permissions": {"customers": {"view": True, "edit": True}},
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        sub_id = created.data["id"]
        self.assertEqual(created.data["permissions"], grant("customers.view", "customers.edit"))
        self.assertEqual(created.data["display_name"], "Counter One")
        self.assertNotIn("password", created.data)

        listing = self.client.get("/api/sub-admins/")
        self.assertEqual(listing.status_code, 200)
        self.assertIn(sub_id, [row["id"] for row in listing.data])
        detail = self.client.get(f"/api/sub-admins/{sub_id}/")
        self.assertEqual(detail.status_code, 200)
        self.assertEqual(detail.data["permissions"]["customers"]["edit"], True)

        updated = self.client.patch(f"/api/sub-admins/{sub_id}/", {
            "display_name": "Counter Lead",
            "permissions": {"orders": {"view": True}, "reports": {"view": True}},
        }, format="json")
        self.assertEqual(updated.status_code, 200, updated.data)
        self.assertEqual(updated.data["display_name"], "Counter Lead")
        self.assertEqual(
            updated.data["permissions"],
            grant("orders.view", "reports.view"),
        )

        deactivated = self.client.patch(f"/api/sub-admins/{sub_id}/", {"active": False}, format="json")
        self.assertEqual(deactivated.status_code, 200, deactivated.data)
        self.assertFalse(deactivated.data["is_active"])
        login = APIClient().post("/api/auth/login/", {
            "email": "counter-one@example.com", "username": "counter-one",
            "password": "counter-password-123",
        }, format="json")
        self.assertNotEqual(login.status_code, 200)

        reactivated = self.client.patch(f"/api/sub-admins/{sub_id}/", {"active": True}, format="json")
        self.assertEqual(reactivated.status_code, 200, reactivated.data)
        self.assertTrue(reactivated.data["is_active"])

        actions = list(PlatformAudit.objects.filter(
            brand=self.brand, action__startswith="sub_admin_",
        ).values_list("action", flat=True))
        self.assertIn("sub_admin_created", actions)
        self.assertIn("sub_admin_permissions_updated", actions)
        self.assertIn("sub_admin_profile_updated", actions)
        self.assertIn("sub_admin_activation", actions)

    def test_sub_admin_management_validates_permissions_and_is_admin_only(self):
        self.client.force_authenticate(self.admin)
        invalid = self.client.post("/api/sub-admins/", {
            "username": "bad-perms",
            "email": "bad-perms@example.com",
            "password": "counter-password-123",
            "permissions": {"customers": {"delete": "yes"}},
        }, format="json")
        self.assertEqual(invalid.status_code, 400, invalid.data)
        unknown = self.client.post("/api/sub-admins/", {
            "username": "unknown-area",
            "email": "unknown-area@example.com",
            "password": "counter-password-123",
            "permissions": {"warehouses": {"view": True}},
        }, format="json")
        self.assertEqual(unknown.status_code, 400, unknown.data)

        created = self.client.post("/api/sub-admins/", {
            "username": "minimal-staff",
            "email": "minimal-staff@example.com",
            "password": "counter-password-123",
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        self.assertEqual(created.data["permissions"], empty_permissions())
        sub_id = created.data["id"]

        attempt = self.client.patch(f"/api/sub-admins/{sub_id}/", {"role": "ADMIN"}, format="json")
        self.assertEqual(attempt.status_code, 400, attempt.data)
        sub = User.objects.get(pk=sub_id)
        self.assertEqual(sub.role, "SUB_ADMIN")

        sub_actor = self.make_sub("customers.view", "orders.view", "agents.view", "stock.view")
        self.client.force_authenticate(sub_actor)
        self.assertEqual(self.client.get("/api/sub-admins/").status_code, 403)
        self.assertEqual(self.client.post("/api/sub-admins/", {}, format="json").status_code, 403)
        self.assertEqual(self.client.patch(f"/api/sub-admins/{sub_id}/", {"active": False}, format="json").status_code, 403)
        other = self.client.post("/api/sub-admins/", {
            "username": "sneaky", "email": "sneaky@example.com",
            "password": "counter-password-123",
        }, format="json")
        self.assertEqual(other.status_code, 403)


class CustomerAccessTests(StaffAccessTestCase):
    def test_customer_permissions_gate_every_action(self):
        sub = self.make_sub()
        self.activate(sub)
        for method, path, payload in (
            ("get", "/api/customers/", None),
            ("get", "/api/customers/lookup/", None),
            ("post", "/api/customers/", {"name": "Denied"}),
            ("patch", f"/api/customers/{self.customer.pk}/", {"name": "Denied"}),
            ("delete", f"/api/customers/{self.customer.pk}/", {"pin": "123456"}),
            ("get", f"/api/customers/{self.customer.pk}/delete_info/", None),
        ):
            with self.subTest(method=method, path=path):
                response = getattr(self.client, method)(
                    path, payload, format="json",
                ) if payload is not None else getattr(self.client, method)(path)
                self.assertEqual(response.status_code, 403, response.data)

        self.activate(self.make_sub("customers.view"))
        self.assertEqual(self.client.get("/api/customers/").status_code, 200)
        self.assertEqual(self.client.get("/api/customers/lookup/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/customers/{self.customer.pk}/").status_code, 200)
        self.assertEqual(self.client.post("/api/customers/", {"name": "No"}, format="json").status_code, 403)
        self.assertEqual(self.client.patch(
            f"/api/customers/{self.customer.pk}/", {"name": "No"}, format="json",
        ).status_code, 403)
        self.assertEqual(self.client.delete(
            f"/api/customers/{self.customer.pk}/", {"pin": "123456"}, format="json",
        ).status_code, 403)

    def test_customer_create_edit_delete_use_own_permissions_and_pin(self):
        sub = self.make_sub("customers.create", "customers.edit", "customers.delete")
        self.activate(sub)
        created = self.client.post("/api/customers/", {
            "name": "Created By Staff", "contact": "5555555555",
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        customer_id = created.data["id"]

        edited = self.client.patch(f"/api/customers/{customer_id}/", {
            "name": "Edited By Staff",
        }, format="json")
        self.assertEqual(edited.status_code, 200, edited.data)

        wrong_pin = self.client.delete(
            f"/api/customers/{customer_id}/", {"pin": "999999"}, format="json",
        )
        self.assertEqual(wrong_pin.status_code, 403, wrong_pin.data)
        deleted = self.client.delete(
            f"/api/customers/{customer_id}/", {"pin": "123456"}, format="json",
        )
        self.assertEqual(deleted.status_code, 204, deleted.data)
        self.assertFalse(Customer.objects.get(pk=customer_id).is_active)

    def test_customer_access_is_pinned_to_own_company(self):
        sub = self.make_sub("customers.view", "customers.edit")
        self.activate(sub)
        self.assertEqual(self.client.get(
            "/api/customers/", {"company": self.other_brand.pk},
        ).status_code, 403)
        self.assertEqual(self.client.get(
            f"/api/customers/{self.other_customer.pk}/",
        ).status_code, 404)
        self.assertEqual(self.client.get(
            "/api/customers/", {"company": self.brand.pk},
        ).status_code, 200)


class AgentAccessTests(StaffAccessTestCase):
    def test_agent_permissions_gate_actions_and_profile(self):
        sub = self.make_sub()
        self.activate(sub)
        for method, path, payload in (
            ("get", "/api/agents/", None),
            ("get", "/api/agents/lookup/", None),
            ("get", f"/api/agents/profile/{self.agent_user.pk}/", None),
            ("get", f"/api/agents/{self.agent.pk}/items/", None),
            ("patch", f"/api/agents/{self.agent.pk}/", {"contact": "0000000000"}),
            ("post", f"/api/agents/{self.agent.pk}/activation/", {"active": False, "pin": "123456"}),
        ):
            with self.subTest(method=method, path=path):
                response = getattr(self.client, method)(
                    path, payload, format="json",
                ) if payload is not None else getattr(self.client, method)(path)
                self.assertEqual(response.status_code, 403, response.data)

        customer_viewer = self.make_sub("customers.view")
        self.activate(customer_viewer)
        self.assertEqual(self.client.get("/api/agents/").status_code, 403)
        self.assertEqual(self.client.get("/api/agents/lookup/").status_code, 200)

    def test_agent_edit_deactivation_and_assignment_checks(self):
        sub = self.make_sub("agents.view", "agents.edit", "agents.delete")
        self.activate(sub)
        self.assertEqual(self.client.get("/api/agents/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/agents/profile/{self.agent_user.pk}/").status_code, 200)
        # Item assignment also needs Stock access.
        self.assertEqual(self.client.get(f"/api/agents/{self.agent.pk}/items/").status_code, 403)

        edited = self.client.patch(
            f"/api/agents/{self.agent.pk}/", {"contact": "4444444444"}, format="json",
        )
        self.assertEqual(edited.status_code, 200, edited.data)

        denied_pin = self.client.post(
            f"/api/agents/{self.agent.pk}/activation/",
            {"active": False, "pin": "999999"}, format="json",
        )
        self.assertEqual(denied_pin.status_code, 403, denied_pin.data)
        deactivated = self.client.post(
            f"/api/agents/{self.agent.pk}/activation/",
            {"active": False, "pin": "123456"}, format="json",
        )
        self.assertEqual(deactivated.status_code, 204, deactivated.data)
        self.agent.refresh_from_db()
        self.agent_user.refresh_from_db()
        self.assertFalse(self.agent.is_active)
        self.assertFalse(self.agent_user.is_active)

        with_stock = self.make_sub("agents.view", "agents.edit", "agents.delete", "stock.view")
        self.activate(with_stock)
        assigned = self.client.get(f"/api/agents/{self.agent.pk}/items/")
        # The agent is inactive now, so catalog lookup treats it as absent.
        self.assertEqual(assigned.status_code, 404)
        self.agent.set_active(True)
        self.assertEqual(self.client.get(f"/api/agents/{self.agent.pk}/items/").status_code, 200)


class StockAccessTests(StaffAccessTestCase):
    def test_stock_permissions_and_order_options(self):
        sub = self.make_sub()
        self.activate(sub)
        self.assertEqual(self.client.get("/api/items/").status_code, 403)
        self.assertEqual(self.client.get("/api/items/stock-list/").status_code, 403)
        self.assertEqual(self.client.get("/api/items/order-options/").status_code, 403)
        self.assertEqual(self.client.get("/api/items/size-ranges").status_code, 403)

        order_viewer = self.make_sub("orders.view")
        self.activate(order_viewer)
        self.assertEqual(self.client.get("/api/items/").status_code, 403)
        self.assertEqual(self.client.get("/api/items/order-options/").status_code, 200)
        self.assertEqual(self.client.get("/api/items/stock-list/").status_code, 403)
        self.assertEqual(self.client.get("/api/items/size-ranges").status_code, 200)
        self.assertEqual(self.client.get(
            "/api/items/by-qr/", {"qr_code": str(self.variant.qr_code)},
        ).status_code, 200)

        stock_viewer = self.make_sub("stock.view")
        self.activate(stock_viewer)
        self.assertEqual(self.client.get("/api/items/").status_code, 200)
        self.assertEqual(self.client.get("/api/items/stock-list/").status_code, 200)
        self.assertEqual(self.client.get("/api/items/types/").status_code, 200)
        self.assertEqual(self.client.get("/api/items/types/?configure=1").status_code, 403)
        self.assertEqual(self.client.get("/api/items/sync/").status_code, 403)
        self.assertEqual(self.client.post("/api/items/", {
            "name": "Denied item", "price": "10.00", "type": "gents", "variants": [],
        }, format="json").status_code, 403)

    def test_stock_create_edit_and_pin_protected_delete(self):
        self.client.force_authenticate(self.admin)
        chart = self.client.post("/api/items/types/", {
            "code": "staff-shirt", "name": "Staff Shirt",
            "sizes": ["20", "22", "24"],
            "ranges": [
                {"label": "20-24", "use": "item", "members": ["20", "22", "24"]},
                {"label": "22", "use": "item", "members": ["22"]},
                {"label": "20-24", "use": "order", "members": ["20", "22", "24"]},
                {"label": "22-24", "use": "order", "members": ["22", "24"]},
            ],
        }, format="json")
        self.assertEqual(chart.status_code, 201, chart.data)

        sub = self.make_sub("stock.create", "stock.edit", "stock.delete")
        self.activate(sub)
        created = self.client.post("/api/items/", {
            "name": "Staff Item", "price": "300.00", "type": "gents",
            "item_type_id": chart.data["id"], "variants": [],
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        item_id = created.data["id"]
        edited = self.client.patch(
            f"/api/items/{item_id}/", {"name": "Staff Item Edited"}, format="json",
        )
        self.assertEqual(edited.status_code, 200, edited.data)

        denied = self.client.delete(f"/api/items/{item_id}/", {"pin": "999999"}, format="json")
        self.assertEqual(denied.status_code, 403, denied.data)
        deleted = self.client.delete(f"/api/items/{item_id}/", {"pin": "123456"}, format="json")
        self.assertEqual(deleted.status_code, 204, deleted.data)
        self.assertTrue(Item.objects.get(pk=item_id).is_deleted)

    def test_variant_and_category_actions_follow_stock_permissions(self):
        from apps.items.models import ItemCategory

        category = ItemCategory.objects.create(brand=self.brand, name="Staff Category")
        sub = self.make_sub("stock.view", "stock.edit")
        self.activate(sub)
        self.assertEqual(self.client.get("/api/items/categories/").status_code, 200)
        self.assertEqual(self.client.patch(
            f"/api/items/categories/{category.pk}/", {"name": "Renamed Category"}, format="json",
        ).status_code, 200)
        self.assertEqual(self.client.delete(
            f"/api/items/categories/{category.pk}/",
        ).status_code, 403)
        self.assertEqual(self.client.delete(
            f"/api/items/variants/{self.variant.pk}/",
        ).status_code, 403)


class OrderAccessTests(StaffAccessTestCase):
    def test_order_permissions_gate_list_retrieve_and_admin_only_actions(self):
        sub = self.make_sub()
        self.activate(sub)
        for method, path, payload in (
            ("get", "/api/orders/", None),
            ("get", f"/api/orders/{self.order.pk}/", None),
            ("get", f"/api/orders/{self.order.pk}/logs/", None),
            ("get", f"/api/orders/{self.order.pk}/invoice/", None),
            ("post", f"/api/orders/{self.order.pk}/dispatch/", {}),
            ("post", f"/api/orders/{self.order.pk}/prepare-dispatch-invoice/", {}),
            ("get", f"/api/orders/{self.order.pk}/dispatch-sales-ledgers/", None),
            ("get", f"/api/orders/{self.order.pk}/verify-tally-invoice-setup/", None),
        ):
            with self.subTest(method=method, path=path):
                response = getattr(self.client, method)(
                    path, payload, format="json",
                ) if payload is not None else getattr(self.client, method)(path)
                self.assertEqual(response.status_code, 403, response.data)

        viewer = self.make_sub("orders.view")
        self.activate(viewer)
        self.assertEqual(self.client.get("/api/orders/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/orders/{self.order.pk}/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/orders/{self.order.pk}/logs/").status_code, 200)
        self.assertEqual(self.client.get(f"/api/orders/{self.order.pk}/invoice/").status_code, 200)
        self.assertEqual(self.client.post(f"/api/orders/{self.order.pk}/dispatch/", {}, format="json").status_code, 403)
        self.assertEqual(self.client.post("/api/orders/", {
            "customer": self.customer.pk, "agent": self.agent.pk,
        }, format="json").status_code, 403)

        # Admin-only accounting actions stay forbidden even with full access.
        full = self.make_sub(
            "customers.view", "customers.create", "customers.edit", "customers.delete",
            "agents.view", "agents.create", "agents.edit", "agents.delete",
            "stock.view", "stock.create", "stock.edit", "stock.delete",
            "orders.view", "orders.create", "orders.edit", "orders.delete",
            "reports.view",
        )
        self.activate(full)
        self.assertEqual(self.client.get(f"/api/orders/{self.order.pk}/prepare-dispatch-invoice/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/orders/{self.order.pk}/dispatch-sales-ledgers/").status_code, 403)
        self.assertEqual(self.client.get(f"/api/orders/{self.order.pk}/verify-tally-invoice-setup/").status_code, 403)
        self.assertEqual(self.client.get("/api/subscription/").status_code, 403)
        self.assertEqual(self.client.get("/api/notification/order-notifications/").status_code, 403)
        self.assertEqual(self.client.get("/api/items/types/?configure=1").status_code, 403)

    def test_order_create_edit_and_delete_permissions(self):
        from apps.orders.models import OrderItem

        sub = self.make_sub("orders.create", "orders.edit", "orders.delete")
        self.activate(sub)
        created = self.client.post("/api/orders/", {
            "customer": self.customer.pk, "agent": self.agent.pk,
        }, format="json")
        self.assertEqual(created.status_code, 201, created.data)
        order_id = created.data["id"]
        self.assertEqual(Order.objects.get(pk=order_id).created_by_id, sub.pk)

        edited = self.client.patch(f"/api/orders/{order_id}/", {
            "notes": "Staff note",
        }, format="json")
        self.assertEqual(edited.status_code, 200, edited.data)

        # Add a line to the draft and remove it: both are order edit actions.
        added = self.client.post(f"/api/orders/{order_id}/add-item/", {
            "qr_code": str(self.variant.qr_code), "quantity": 1, "size_group": "M,L,XL",
        }, format="json")
        self.assertEqual(added.status_code, 201, added.data)
        line = OrderItem.objects.get(order_id=order_id)
        removed = self.client.delete(f"/api/orders/{order_id}/delete-item/{line.pk}/")
        self.assertEqual(removed.status_code, 200, removed.data)

        # Placing requires the same create/edit permission and own draft.
        placed = self.client.post(f"/api/orders/{order_id}/place-order/", {}, format="json")
        # It can fail validation for an empty order, but not permission.
        self.assertNotEqual(placed.status_code, 403, placed.data)

        wrong_pin = self.client.delete(f"/api/orders/{order_id}/", {"pin": "999999"}, format="json")
        self.assertEqual(wrong_pin.status_code, 403, wrong_pin.data)
        deleted = self.client.delete(f"/api/orders/{order_id}/", {"pin": "123456"}, format="json")
        self.assertEqual(deleted.status_code, 204, deleted.data)

    def test_order_items_and_packing_follow_order_permissions(self):
        from apps.orders.models import OrderItem

        line = OrderItem.objects.create(
            order=self.order, item=self.item, variant=self.variant,
            item_name=self.item.name, item_price=self.item.price,
            item_type=self.item.type, size_group="M,L,XL", quantity=2,
        )
        viewer = self.make_sub("orders.view")
        self.activate(viewer)
        self.assertEqual(self.client.get(f"/api/orders/order-items/{line.pk}/").status_code, 200)
        self.assertEqual(self.client.patch(
            f"/api/orders/order-items/{line.pk}/", {"packed_quantity": 1}, format="json",
        ).status_code, 403)
        self.assertEqual(self.client.delete(
            f"/api/orders/order-items/{line.pk}/",
        ).status_code, 403)

        editor = self.make_sub("orders.edit")
        self.activate(editor)
        packed = self.client.patch(
            f"/api/orders/order-items/{line.pk}/",
            {"packed_quantity": line.quantity * 3}, format="json",
        )
        self.assertEqual(packed.status_code, 200, packed.data)


class DashboardSyncAndTenantTests(StaffAccessTestCase):
    def test_dashboard_and_analytics_follow_module_and_report_access(self):
        sub = self.make_sub()
        self.activate(sub)
        self.assertEqual(self.client.get("/api/dashboard/").status_code, 403)
        self.assertEqual(self.client.get("/api/dashboard/analytics/").status_code, 403)

        order_viewer = self.make_sub("orders.view")
        self.activate(order_viewer)
        dashboard = self.client.get("/api/dashboard/")
        self.assertEqual(dashboard.status_code, 200, dashboard.data)
        self.assertIn("order_summary", dashboard.data)
        self.assertEqual(dashboard.data["agents"], [])
        self.assertEqual(self.client.get("/api/dashboard/analytics/").status_code, 403)

        reporter = self.make_sub("reports.view")
        self.activate(reporter)
        analytics = self.client.get("/api/dashboard/analytics/")
        self.assertEqual(analytics.status_code, 200, analytics.data)
        self.assertEqual(self.client.get("/api/dashboard/").status_code, 200)

    def test_sync_and_realtime_access_is_denied_for_sub_admins(self):
        sub = self.make_sub(
            "customers.view", "agents.view", "stock.view", "orders.view", "reports.view",
        )
        self.activate(sub)
        for method, path in (
            ("get", "/api/sync/state/"),
            ("get", "/api/sync/changes/?cursor=0"),
            ("get", "/api/sync/snapshot/?entity=customers"),
            ("get", "/api/sync/snapshot/?entity=orders"),
            ("post", "/api/sync/ws-ticket/"),
            ("get", "/api/items/sync/"),
        ):
            with self.subTest(path=path):
                response = getattr(self.client, method)(path)
                self.assertEqual(response.status_code, 403, response.data)

        with self.assertRaises(PermissionDenied):
            issue_ticket(sub, None)

        self.client.force_authenticate(self.admin)
        self.assertEqual(self.client.get("/api/sync/state/").status_code, 200)

    def test_tenant_pinning_and_cross_company_isolation(self):
        sub = self.make_sub(
            "customers.view", "agents.view", "stock.view", "orders.view",
        )
        self.activate(sub)
        self.assertEqual(self.client.get(
            "/api/customers/", {"company": self.other_brand.pk},
        ).status_code, 403)
        self.assertEqual(self.client.get(
            "/api/agents/", {"company": self.other_brand.pk},
        ).status_code, 403)
        # Orders are always scoped by the authenticated brand; a foreign
        # company selector cannot switch tenants.
        self.assertEqual(self.client.get(
            "/api/orders/", {"company": self.other_brand.pk},
        ).status_code, 200)
        # Cross-company objects are not readable even if the query is omitted.
        self.assertEqual(self.client.get(
            f"/api/customers/{self.other_customer.pk}/",
        ).status_code, 404)
        self.assertEqual(self.client.get(
            "/api/orders/", {"company": self.brand.pk},
        ).status_code, 200)
