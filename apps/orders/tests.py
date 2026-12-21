from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from decimal import Decimal
from threading import Barrier
from uuid import uuid4
from unittest import mock, skipUnless

from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from kombu.exceptions import OperationalError
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.agents.models import Agent, AgentItem
from apps.business.models import Brand
from apps.customers.models import Customer
from apps.items.models import Item, ItemType, ItemVariant, ItemVariantSize
from apps.orders.models import DispatchInvoice, LocalOrderSubmission, Order, OrderItem
from apps.orders.serializers import DispatchInvoiceSerializer, OrderSerializer
from apps.orders.utils import get_piece_count

User = get_user_model()


class LocalOrderSubmissionTests(TestCase):
    def setUp(self):
        brand = Brand.objects.create(name="Offline draft", email="draft@example.com")
        self.agent_user = User.objects.create_user(
            username="draft-agent", email="draft-agent@example.com", role="AGENT", brand=brand,
        )
        agent = Agent.objects.create(user=self.agent_user)
        self.customer = Customer.objects.create(name="Draft customer", company=brand, agent=agent)
        item = Item.objects.create(name="Draft shirt", price="125", type="gents", brand=brand)
        self.variant = ItemVariant.objects.create(item=item, qr_code=uuid4())
        self.size = ItemVariantSize.objects.create(item_variant=self.variant, size="M,L,XL", stock=5)
        AgentItem.objects.create(agent=agent, variant=self.variant)
        self.client = APIClient()
        self.client.force_authenticate(self.agent_user)
        self.workspace = f"{brand.pk}:legacy"
        self.body = {
            "customer": self.customer.pk, "operation": str(uuid4()),
            "items": [{"qr_code": str(self.variant.qr_code), "quantity": 3,
                       "size_group": self.size.size, "expected_price": "125.00"}],
        }

    def submit(self, workspace=None):
        return self.client.post("/api/orders/submit-local-draft/", self.body, format="json",
                                HTTP_X_STOCKFLOW_WORKSPACE=workspace or self.workspace)

    def test_lost_response_retry_reserves_stock_once(self):
        result = self.submit()
        self.assertEqual(result.status_code, 200, result.data)
        order_id = result.data["order_id"]
        self.assertEqual(self.submit().data["order_id"], order_id)
        self.assertEqual(Order.objects.get().status, "PENDING")
        self.assertEqual(OrderItem.objects.get().quantity, 3)
        self.size.refresh_from_db()
        self.assertEqual(self.size.stock, 2)
        self.body["items"][0]["quantity"] = 1
        self.assertEqual(self.submit().status_code, 409)
        self.assertEqual(LocalOrderSubmission.objects.get().order_id, order_id)

    def test_local_submission_and_retry_queue_only_one_new_order_notification(self):
        company = self.agent_user.brand
        admin = User.objects.create_user(
            username="offline-admin", email="offline-admin@example.com", role="ADMIN", brand=company,
        )
        company.order_notification_admin = admin
        company.save(update_fields=["order_notification_admin"])
        with mock.patch("apps.notification.utils.send_push_to_user"), mock.patch(
            "apps.notification.utils.send_fcm_to_user",
        ) as fcm:
            with self.captureOnCommitCallbacks(execute=True):
                placed = self.submit()
                replay = self.submit()
        self.assertEqual(placed.status_code, 200)
        self.assertEqual(replay.data["order_id"], placed.data["order_id"])
        fcm.apply_async.assert_called_once()
        self.assertEqual(fcm.apply_async.call_args.kwargs["args"][:2], (admin.pk, "New Order Received"))

    def test_price_stock_and_permission_failures_leave_no_order(self):
        line = self.body["items"][0]
        line["expected_price"] = "124.00"
        price = self.submit()
        self.assertEqual(price.status_code, 409, price.data)
        self.assertEqual(price.data["current_price"], "125.00")
        line["expected_price"] = "125.00"
        self.body["items"].append(dict(line))
        stock = self.submit()
        self.assertEqual(stock.status_code, 409, stock.data)
        self.assertEqual(stock.data["line"], 2)
        self.size.refresh_from_db()
        self.assertEqual(self.size.stock, 5)
        self.assertEqual(self.submit(workspace="42:other").status_code, 409)
        AgentItem.objects.filter(variant=self.variant).delete()
        self.assertEqual(self.submit().status_code, 400)
        self.assertFalse(Order.objects.exists())
        self.assertFalse(LocalOrderSubmission.objects.exists())

    def test_cart_delivery_fields_are_saved_and_bound_to_the_submission(self):
        self.body.update(expected_delivery_date="2027-01-02", notes="Deliver together")
        result = self.submit()
        self.assertEqual(result.status_code, 200, result.data)
        order = Order.objects.get(pk=result.data["order_id"])
        self.assertEqual(order.expected_delivery_date, date(2027, 1, 2))
        self.assertEqual(order.notes, "Deliver together")
        self.assertEqual(self.submit().data["order_id"], order.pk)
        self.body["notes"] = "Changed after submission"
        self.assertEqual(self.submit().status_code, 409)
        order.refresh_from_db()
        self.assertEqual(order.notes, "Deliver together")


class ConcurrentLocalOrderSubmissionTests(TransactionTestCase):
    setUp = LocalOrderSubmissionTests.setUp

    @skipUnless(connection.vendor == "postgresql", "requires concurrent PostgreSQL reservations")
    def test_same_operation_commits_one_order_across_two_connections(self):
        barrier = Barrier(2)

        def submit():
            client = APIClient()
            client.force_authenticate(self.agent_user)
            try:
                barrier.wait(timeout=10)
                response = client.post("/api/orders/submit-local-draft/", self.body, format="json",
                                       HTTP_X_STOCKFLOW_WORKSPACE=self.workspace)
                return response.status_code, response.data
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            pending = [workers.submit(submit) for _ in range(2)]
            results = [task.result(timeout=20) for task in pending]
        self.assertEqual(results[0][0], 200, results)
        self.assertEqual(results[1][0], 200, results)
        self.assertEqual(results[0][1]["order_id"], results[1][1]["order_id"])
        self.assertEqual(Order.objects.count(), 1)
        self.assertEqual(LocalOrderSubmission.objects.count(), 1)
        self.size.refresh_from_db()
        self.assertEqual(self.size.stock, 2)


class DispatchInvoiceGroupingTests(TestCase):
    def test_grouping_only_merges_compatible_allocations_and_preserves_totals(self):
        from apps.tally.invoicing import group_invoice_items

        shared = {
            "quantity": 2, "piece_count": 1, "item_price": "100.00", "tax": "8.00",
            "discount": "10.00", "gst_rate": "5", "gst_treatment": "TAXABLE",
            "discount_treatment": "BEFORE_TAX", "unit": "pcs", "hsn": "6205",
            "verified_tally_stock_identity": "fixture-master", "sales_ledger": "Fixture Sales",
            "accounting_allocations": [{"ledger": "Fixture Sales", "kind": "SALE"}],
        }
        lines = group_invoice_items([shared, shared, {**shared, "gst_treatment": "EXEMPT", "tax": "0"},
                                     {**shared, "discount_treatment": "AFTER_TAX"},
                                     {**shared, "accounting_allocations": [{"ledger": "Separate"}]}])
        self.assertEqual(sorted(line["quantity_pieces"] for line in lines), [2, 2, 2, 4])
        self.assertEqual({Decimal(line["rate"]) for line in lines}, {Decimal("100.00")})
        taxable = sum(Decimal(line["amount"]) - Decimal(line["discount"])
                      for line in lines if line["original_items"][0]["gst_treatment"] == "TAXABLE")
        self.assertEqual(taxable, Decimal("760.00"))
        tax = sum(Decimal(line["tax"]) for line in lines)
        self.assertEqual(tax, Decimal("32.00"))
        self.assertEqual(sum(Decimal(line["amount"]) - Decimal(line["discount"])
                             for line in lines) + tax, Decimal("982.00"))

    def test_same_rate_groups_and_preserves_original_items(self):
        brand = Brand.objects.create(
            name="Grouping Brand",
            phone="1",
            email="grouping@example.com",
            address_line1="A",
        )
        user = User.objects.create_user(
            username="grouping-agent",
            email="grouping-agent@example.com",
            password="test-password",
            role="AGENT",
            brand=brand,
        )
        agent = Agent.objects.create(user=user, contact="1")
        customer = Customer.objects.create(name="Grouping Customer", contact="1", agent=agent)
        order = Order.objects.create(customer=customer, agent=agent, status="DISPATCHED")
        invoice = DispatchInvoice.objects.create(
            original_order=order,
            dispatch_order=order,
            customer=customer,
            invoice_number="INV-GROUP-01",
            sequence=1,
            item_snapshot=[
                {"order_item_id": 1, "item_name": "Shirt A", "quantity": 12, "piece_count": 1, "item_price": "330.00", "tax": "0.00", "discount": "0.00"},
                {"order_item_id": 2, "item_name": "Shirt B", "quantity": 8, "piece_count": 1, "item_price": "330.00", "tax": "0.00", "discount": "0.00"},
                {"order_item_id": 3, "item_name": "Shirt C", "quantity": 15, "piece_count": 1, "item_price": "350.00", "tax": "0.00", "discount": "0.00"},
            ],
            subtotal="11850.00",
            total="11850.00",
            dispatched_at=timezone.now(),
        )
        data = DispatchInvoiceSerializer(invoice).data
        self.assertEqual(len(data["grouped_lines"]), 2)
        self.assertEqual(data["grouped_lines"][0]["quantity_pieces"], 20)
        self.assertEqual(data["grouped_lines"][0]["amount"], "6600.00")
        self.assertTrue(data["grouped_totals_reconcile"])

    def test_same_rate_incompatible_stock_masters_remain_separate(self):
        brand = Brand.objects.create(
            name="Stock Mapping Brand",
            phone="2",
            email="stock@example.com",
            address_line1="B",
        )
        user = User.objects.create_user(
            username="stock-agent",
            email="stock-agent@example.com",
            password="test-password",
            role="AGENT",
            brand=brand,
        )
        agent = Agent.objects.create(user=user, contact="2")
        customer = Customer.objects.create(name="Stock Customer", contact="2", agent=agent)
        order = Order.objects.create(status="DISPATCHED", customer=customer, agent=agent)
        invoice = DispatchInvoice.objects.create(
            original_order=order,
            dispatch_order=order,
            customer=customer,
            invoice_number="INV-STOCK-01",
            sequence=1,
            item_snapshot=[
                {
                    "item_name": "A", "quantity": 1, "piece_count": 1,
                    "item_price": "330.00", "tax": "0", "discount": "0",
                    "stock_item_description": "Stock A",
                    "verified_tally_stock_identity": "A-ID",
                    "hsn": "62052000", "stock_mapping_status": "VERIFIED",
                },
                {
                    "item_name": "B", "quantity": 1, "piece_count": 1,
                    "item_price": "330.00", "tax": "0", "discount": "0",
                    "stock_item_description": "Stock B",
                    "verified_tally_stock_identity": "B-ID",
                    "hsn": "62052000", "stock_mapping_status": "VERIFIED",
                },
            ],
            subtotal="660.00",
            total="660.00",
            dispatched_at=timezone.now(),
        )
        data = DispatchInvoiceSerializer(invoice).data
        lines = data["grouped_lines"]
        self.assertEqual(len(lines), 2)
        self.assertEqual({line["verified_tally_stock_identity"] for line in lines}, {"A-ID", "B-ID"})
        self.assertEqual(sum(line["quantity_pieces"] for line in lines), 2)
        self.assertEqual({Decimal(line["rate"]) for line in lines}, {Decimal("330.00")})
        self.assertEqual(sum(Decimal(line["amount"]) for line in lines), Decimal("660.00"))


def get_auth_header(user):
    refresh = RefreshToken.for_user(user)
    return {"HTTP_AUTHORIZATION": f"Bearer {refresh.access_token}"}


class AdminLegacyOrderVisibilityTests(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.brand = Brand.objects.create(
            name="Legacy Admin Brand", phone="1234567890",
            email="legacy-admin-brand@example.com", address_line1="123 St",
        )
        self.admin_user = User.objects.create_user(
            username="legacy-admin", email="legacy-admin@example.com",
            password="pass1234", role="ADMIN", brand=self.brand,
        )
        self.agent_user = User.objects.create_user(
            username="legacy-agent", email="legacy-agent@example.com",
            password="pass1234", role="AGENT",
        )
        self.agent = Agent.objects.create(user=self.agent_user, contact="1111111111")
        self.customer = Customer.objects.create(name="Legacy Shop", contact="2222222222")
        self.order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="PENDING"
        )

    def test_admin_order_list_excludes_order_without_identifiable_owner(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get("/api/orders/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertNotIn(self.order.id, [row["id"] for row in response.data["results"]])

    def test_admin_cannot_create_order_for_legacy_agent_without_brand(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            "/api/orders/",
            {"customer": self.customer.id, "agent": self.agent.id},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)


class UnpackedOrderItemsTestBase(TestCase):
    def setUp(self):
        self.client = APIClient()

        self.brand = Brand.objects.create(
            name="Test Brand",
            phone="1234567890",
            email="brand@test.com",
            address_line1="123 St",
        )

        self.admin_user = User.objects.create_user(
            username="admin1",
            email="admin1@test.com",
            password="pass1234",
            role="ADMIN",
            business="gents",
            brand=self.brand,
        )

        self.agent_user = User.objects.create_user(
            username="agent1",
            email="agent1@test.com",
            password="pass1234",
            role="AGENT",
            brand=self.brand,
        )

        self.agent = Agent.objects.create(
            user=self.agent_user, contact="1111111111"
        )

        self.customer = Customer.objects.create(
            name="ABC Fashions", contact="2222222222", agent=self.agent
        )

        self.item = Item.objects.create(
            name="Classic Shirt",
            price=500.00,
            type="gents",
            brand=self.brand,
        )

        self.variant = ItemVariant.objects.create(
            item=self.item, display_order="101"
        )

        self.order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="PENDING"
        )

        self.url = "/api/orders/order-items/unpacked/"


class UnpackedOrderItemsSuccessTests(UnpackedOrderItemsTestBase):
    def test_returns_unpacked_items_from_pending_orders(self):
        OrderItem.objects.create(
            order=self.order,
            item=self.item,
            variant=self.variant,
            quantity=20,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)

    def test_excludes_packed_items(self):
        OrderItem.objects.create(
            order=self.order,
            item=self.item,
            variant=self.variant,
            quantity=20,
            packed_quantity=20,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_excludes_items_from_non_pending_orders(self):
        dispatched_order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="DISPATCHED"
        )
        OrderItem.objects.create(
            order=dispatched_order,
            item=self.item,
            variant=self.variant,
            quantity=20,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_excludes_draft_order_items(self):
        draft_order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="DRAFT"
        )
        OrderItem.objects.create(
            order=draft_order,
            item=self.item,
            variant=self.variant,
            quantity=20,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 0)

    def test_returns_lightweight_fields(self):
        OrderItem.objects.create(
            order=self.order,
            item=self.item,
            variant=self.variant,
            quantity=20,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.url)

        item = response.data[0]
        self.assertIn("id", item)
        self.assertIn("item_name", item)
        self.assertIn("variant_display_order", item)
        self.assertIn("quantity", item)
        self.assertIn("size_group", item)
        self.assertIn("item_type", item)
        self.assertIn("piece_count", item)

        self.assertNotIn("item_price", item)
        self.assertNotIn("packed_quantity", item)
        self.assertNotIn("order", item)
        self.assertIn("variant_image", item)

    def test_correct_field_values(self):
        OrderItem.objects.create(
            order=self.order,
            item=self.item,
            variant=self.variant,
            quantity=25,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.url)

        item = response.data[0]
        self.assertEqual(item["item_name"], "Classic Shirt")
        self.assertEqual(item["variant_display_order"], "101")
        self.assertEqual(item["quantity"], 25)
        self.assertEqual(item["size_group"], "M,L,XL")
        self.assertEqual(item["item_type"], "gents")
        self.assertEqual(item["piece_count"], 3)

    def test_empty_list_when_no_unpacked_items(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data, [])

    def test_multiple_unpacked_items(self):
        customer2 = Customer.objects.create(
            name="XYZ Garments", contact="3333333333", agent=self.agent
        )
        order2 = Order.objects.create(
            customer=customer2, agent=self.agent, status="PENDING"
        )

        OrderItem.objects.create(
            order=self.order,
            item=self.item,
            variant=self.variant,
            quantity=20,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )
        OrderItem.objects.create(
            order=order2,
            item=self.item,
            variant=self.variant,
            quantity=30,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="S,M,L,XL",
            item_type="gents",
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 2)


class UnpackedOrderItemsIsolationTests(UnpackedOrderItemsTestBase):
    def test_unauthenticated_request_rejected(self):
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_agent_sees_only_own_items(self):
        OrderItem.objects.create(
            order=self.order,
            item=self.item,
            variant=self.variant,
            quantity=20,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )

        other_agent_user = User.objects.create_user(
            username="agent2",
            email="agent2@test.com",
            password="pass1234",
            role="AGENT",
        )
        other_agent = Agent.objects.create(
            user=other_agent_user, contact="4444444444"
        )
        other_customer = Customer.objects.create(
            name="Other Corp", contact="5555555555", agent=other_agent
        )
        other_order = Order.objects.create(
            customer=other_customer, agent=other_agent, status="PENDING"
        )
        OrderItem.objects.create(
            order=other_order,
            item=self.item,
            variant=self.variant,
            quantity=15,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["quantity"], 20)

    def test_admin_business_type_isolation(self):
        OrderItem.objects.create(
            order=self.order,
            item=self.item,
            variant=self.variant,
            quantity=20,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )

        kids_item = Item.objects.create(
            name="Kids Top", price=300.00, type="kids", brand=self.brand
        )
        kids_variant = ItemVariant.objects.create(
            item=kids_item, display_order="201"
        )
        kids_order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="PENDING"
        )
        OrderItem.objects.create(
            order=kids_order,
            item=kids_item,
            variant=kids_variant,
            quantity=10,
            packed_quantity=0,
            item_name="Kids Top",
            item_price=300.00,
            size_group="20-36",
            item_type="kids",
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["item_name"], "Classic Shirt")

    def test_mixed_packed_and_unpacked_across_orders(self):
        customer2 = Customer.objects.create(
            name="XYZ Garments", contact="3333333333", agent=self.agent
        )
        order2 = Order.objects.create(
            customer=customer2, agent=self.agent, status="PENDING"
        )

        OrderItem.objects.create(
            order=self.order,
            item=self.item,
            variant=self.variant,
            quantity=20,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )
        OrderItem.objects.create(
            order=order2,
            item=self.item,
            variant=self.variant,
            quantity=30,
            packed_quantity=15,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="S,M,L,XL",
            item_type="gents",
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(len(response.data), 1)
        self.assertEqual(response.data[0]["quantity"], 20)


class DraftTestBase(UnpackedOrderItemsTestBase):
    def setUp(self):
        super().setUp()
        self.orders_url = "/api/orders/"

    def make_order_item(self, order, quantity=5):
        return OrderItem.objects.create(
            order=order,
            item=self.item,
            variant=self.variant,
            quantity=quantity,
            packed_quantity=0,
            item_name="Classic Shirt",
            item_price=500.00,
            size_group="M,L,XL",
            item_type="gents",
        )

    def analytics_range(self, days_back=30):
        """Explicit from/to covering today in the configured local timezone.

        ``created_at__date`` casts rows with the ``TIME_ZONE`` (Asia/Kolkata)
        while the analytics view's default range is derived from
        ``timezone.now().date()`` (UTC). Between 00:00-05:29 IST those two
        dates differ, so orders created "now" fall outside the default window
        and analytics totals read 0. Tests that need the default 30-day window
        must pass an explicit range computed from ``timezone.localdate()`` so
        the suite does not depend on the wall-clock time it happens to run at.
        """
        end = timezone.localdate()
        start = end - timedelta(days=days_back)
        return {"from": start.isoformat(), "to": end.isoformat()}

    def make_draft(self, created_by, agent=None, age=None, with_item=False):
        draft = Order.objects.create(
            customer=self.customer,
            agent=agent if agent is not None else self.agent,
            status="DRAFT",
            created_by=created_by,
        )
        if with_item:
            self.make_order_item(draft)
        if age is not None:
            Order.objects.filter(id=draft.id).update(
                created_at=timezone.now() - age
            )
        return draft


class DraftOwnershipTests(DraftTestBase):
    def test_admin_cannot_place_agent_created_draft(self):
        draft = self.make_draft(created_by=self.agent_user, with_item=True)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(f"/api/orders/{draft.id}/place-order/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "DRAFT")

    def test_admin_cannot_add_item_to_agent_created_draft(self):
        draft = self.make_draft(created_by=self.agent_user)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            f"/api/orders/{draft.id}/add-item/",
            {
                "qr_code": str(self.variant.qr_code),
                "quantity": 1,
                "size_group": "M,L,XL",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(draft.items.count(), 0)

    def test_agent_cannot_place_admin_created_draft(self):
        draft = self.make_draft(
            created_by=self.admin_user, agent=self.agent, with_item=True
        )

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(f"/api/orders/{draft.id}/place-order/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "DRAFT")

    def test_agent_cannot_add_item_to_admin_created_draft(self):
        draft = self.make_draft(created_by=self.admin_user, agent=self.agent)

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(
            f"/api/orders/{draft.id}/add-item/",
            {
                "qr_code": str(self.variant.qr_code),
                "quantity": 1,
                "size_group": "M,L,XL",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(draft.items.count(), 0)

    def test_admin_can_add_item_to_own_draft_without_assignment(self):
        ItemVariantSize.objects.create(item_variant=self.variant, size="M,L,XL", stock=10)
        draft = self.make_draft(created_by=self.admin_user, agent=self.agent)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            f"/api/orders/{draft.id}/add-item/",
            {
                "qr_code": str(self.variant.qr_code),
                "quantity": 3,
                "size_group": "M,L,XL",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertEqual(draft.items.count(), 1)

    def test_agent_cannot_create_order_for_unassigned_customer(self):
        unassigned = Customer.objects.create(
            name="Unassigned Customer", contact="", agent=None
        )

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(
            "/api/orders/",
            {"customer": unassigned.id, "status": "DRAFT"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("customer", response.data)

    def test_legacy_draft_without_creator_still_owned_by_agent(self):
        legacy = self.make_draft(created_by=None, agent=self.agent, with_item=True)

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(f"/api/orders/{legacy.id}/place-order/")

        self.assertNotEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class DraftSweepTests(DraftTestBase):
    def test_legacy_draft_swept_after_30_minutes_for_agent(self):
        legacy = self.make_draft(
            created_by=None, agent=self.agent, age=timedelta(minutes=35)
        )

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.get(self.orders_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(Order.objects.filter(id=legacy.id).exists())

    def test_legacy_draft_visible_in_agent_list_before_expiry(self):
        legacy = self.make_draft(created_by=None, agent=self.agent)

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.get(self.orders_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [o["id"] for o in response.data["results"]]
        self.assertIn(legacy.id, ids)

    def test_admin_draft_swept_after_30_minutes(self):
        old = self.make_draft(
            created_by=self.admin_user, age=timedelta(minutes=31), with_item=True
        )
        fresh = self.make_draft(
            created_by=self.admin_user, age=timedelta(minutes=29), with_item=True
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.orders_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(Order.objects.filter(id=old.id).exists())
        self.assertTrue(Order.objects.filter(id=fresh.id).exists())

    def test_admin_sweep_does_not_delete_agent_drafts(self):
        agent_draft = self.make_draft(
            created_by=self.agent_user,
            agent=self.agent,
            age=timedelta(minutes=31),
            with_item=True,
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        self.client.get(self.orders_url)

        self.assertTrue(Order.objects.filter(id=agent_draft.id).exists())


class AdminDraftVisibilityTests(DraftTestBase):
    def test_admin_list_shows_only_own_drafts(self):
        own = self.make_draft(
            created_by=self.admin_user, with_item=True
        )
        agent_draft = self.make_draft(
            created_by=self.agent_user, agent=self.agent, with_item=True
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.orders_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [o["id"] for o in response.data["results"]]
        self.assertIn(own.id, ids)
        self.assertNotIn(agent_draft.id, ids)

    def test_admin_retrieve_own_draft_by_id(self):
        own = self.make_draft(created_by=self.admin_user, with_item=True)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(f"/api/orders/{own.id}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["id"], own.id)

    def test_admin_cannot_retrieve_other_draft_by_id(self):
        agent_draft = self.make_draft(
            created_by=self.agent_user, agent=self.agent, with_item=True
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(f"/api/orders/{agent_draft.id}/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class AdminPerformCreateTests(DraftTestBase):
    def test_admin_create_requires_agent(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.orders_url, {"customer": self.customer.id}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("agent", response.data)

    def test_admin_create_rejects_inactive_agent(self):
        self.agent.is_active = False
        self.agent.save(update_fields=["is_active"])

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.orders_url,
            {"customer": self.customer.id, "agent": self.agent.id},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("agent", response.data)

    def test_admin_create_rejects_inactive_agent_user(self):
        self.agent_user.is_active = False
        self.agent_user.save(update_fields=["is_active"])

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.orders_url,
            {"customer": self.customer.id, "agent": self.agent.id},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("agent", response.data)

    def test_admin_create_sets_agent_and_creator(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.orders_url,
            {"customer": self.customer.id, "agent": self.agent.id},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(id=response.data["id"])
        self.assertEqual(order.agent_id, self.agent.id)
        self.assertEqual(order.created_by_id, self.admin_user.id)

    def test_agent_create_sets_creator(self):
        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(
            self.orders_url, {"customer": self.customer.id}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        order = Order.objects.get(id=response.data["id"])
        self.assertEqual(order.agent_id, self.agent.id)
        self.assertEqual(order.created_by_id, self.agent_user.id)


class PatchGuardTests(DraftTestBase):
    def test_patch_dispatched_is_blocked(self):
        self.make_order_item(self.order)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.patch(
            f"/api/orders/{self.order.id}/",
            {"status": "DISPATCHED"},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "PENDING")

    def test_patch_draft_to_pending_is_blocked(self):
        draft = self.make_draft(created_by=self.agent_user)

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.patch(
            f"/api/orders/{draft.id}/", {"status": "PENDING"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "DRAFT")

    def test_agent_cannot_patch_admin_created_draft(self):
        draft = self.make_draft(created_by=self.admin_user, agent=self.agent)

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.patch(
            f"/api/orders/{draft.id}/", {"notes": "x"}, format="json"
        )

        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_patch_pending_to_packed_allowed(self):
        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.patch(
            f"/api/orders/{self.order.id}/", {"status": "PACKED"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "PACKED")


class AdminNonDraftActionTests(DraftTestBase):
    def _add_item_payload(self):
        return {
            "qr_code": str(self.variant.qr_code),
            "quantity": 1,
            "size_group": "M,L,XL",
        }

    def test_admin_add_item_to_pending_order_forbidden(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            f"/api/orders/{self.order.id}/add-item/",
            self._add_item_payload(),
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_admin_place_pending_order_forbidden(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(f"/api/orders/{self.order.id}/place-order/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "PENDING")

    def test_admin_cannot_replace_pending_order(self):
        self.order.created_by = self.admin_user
        self.order.save(update_fields=["created_by"])

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(f"/api/orders/{self.order.id}/place-order/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class OrderIdsCountTests(DraftTestBase):
    def test_admin_order_ids_exclude_drafts(self):
        self.make_order_item(self.order)
        own_draft = self.make_draft(created_by=self.admin_user, with_item=True)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get("/api/orders/order-ids/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [o["id"] for o in response.data]
        self.assertIn(self.order.id, ids)
        self.assertNotIn(own_draft.id, ids)

    def test_agent_order_ids_include_own_drafts(self):
        draft = self.make_draft(created_by=self.agent_user)

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.get("/api/orders/order-ids/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [o["id"] for o in response.data]
        self.assertIn(draft.id, ids)


class AnalyticsDraftTests(DraftTestBase):
    analytics_url = "/api/dashboard/analytics/"

    def test_kpis_draft_key_is_present(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.analytics_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertIn("draft", response.data["kpis"])

    def test_draft_excluded_from_total_trend_and_top_lists(self):
        self.make_draft(created_by=self.agent_user, with_item=True)
        self.make_order_item(self.order, quantity=7)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.analytics_url, self.analytics_range())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        kpis = response.data["kpis"]
        self.assertEqual(kpis["draft"], 1)
        self.assertEqual(kpis["total"], 1)
        self.assertEqual(kpis["pending"], 1)

        self.assertEqual(len(response.data["top_customers"]), 1)
        self.assertEqual(response.data["top_customers"][0]["count"], 1)
        self.assertEqual(response.data["top_items"][0]["qty"], 7)

        trend_total = sum(point["count"] for point in response.data["trend"])
        self.assertEqual(trend_total, 1)


class AnalyticsKPITotalsTests(DraftTestBase):
    """kpis.total_sets / total_pieces / total_value over placed orders."""

    analytics_url = "/api/dashboard/analytics/"

    def _item(self, order, quantity, price=500.00, size_group="M,L,XL",
              item_type="gents", item=None, variant=None):
        return OrderItem.objects.create(
            order=order,
            item=item or self.item,
            variant=variant or self.variant,
            quantity=quantity,
            packed_quantity=0,
            item_name=(item or self.item).name,
            item_price=price,
            size_group=size_group,
            item_type=item_type,
        )

    def _placed_order(self, status="PENDING"):
        return Order.objects.create(
            customer=self.customer, agent=self.agent, status=status
        )

    def test_totals_match_known_dataset(self):
        self._item(self.order, quantity=7)  # 500 x 7 x 3
        self._item(self.order, quantity=2, price=100.00,
                   size_group="S,M,L,XL,XXL")  # 100 x 2 x 5

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.analytics_url, self.analytics_range())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        kpis = response.data["kpis"]
        for key in ("total", "draft", "pending", "editing", "packed", "dispatched"):
            self.assertIn(key, kpis)
        self.assertEqual(kpis["total_sets"], 9)
        self.assertEqual(kpis["total_pieces"], 7 * 3 + 2 * 5)
        self.assertEqual(kpis["total_value"], 7 * 500 * 3 + 2 * 100 * 5)

    def test_draft_excluded_from_totals(self):
        self.make_draft(created_by=self.agent_user, with_item=True)
        self._item(self.order, quantity=4)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.analytics_url, self.analytics_range())

        kpis = response.data["kpis"]
        self.assertEqual(kpis["draft"], 1)
        self.assertEqual(kpis["total_sets"], 4)
        self.assertEqual(kpis["total_pieces"], 12)
        self.assertEqual(kpis["total_value"], 6000.0)

    def test_date_range_excludes_outside_orders(self):
        old_order = self._placed_order()
        self._item(old_order, quantity=3)
        Order.objects.filter(id=old_order.id).update(
            created_at=timezone.now() - timedelta(days=45)
        )
        self._item(self.order, quantity=3)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.analytics_url, self.analytics_range())

        kpis = response.data["kpis"]
        self.assertEqual(kpis["total_sets"], 3)
        self.assertEqual(kpis["total_pieces"], 9)
        self.assertEqual(kpis["total_value"], 4500.0)

    def test_business_scoping(self):
        kids_item = Item.objects.create(
            name="Kids Tee", price=300.00, type="kids", brand=self.brand
        )
        kids_variant = ItemVariant.objects.create(
            item=kids_item, display_order="201"
        )
        kids_order = self._placed_order()
        self._item(kids_order, quantity=2, price=300.00, size_group="20-24",
                   item_type="kids", item=kids_item, variant=kids_variant)
        self._item(self.order, quantity=5)

        gents_admin = self.admin_user
        kids_admin = User.objects.create_user(
            username="admin2", email="admin2@test.com", password="pass1234",
            role="ADMIN", business="kids", brand=self.brand,
        )
        super_user = User.objects.create_superuser(
            username="root1", email="root1@test.com", password="pass1234"
        )

        self.client.credentials(**get_auth_header(gents_admin))
        gents_kpis = self.client.get(
            self.analytics_url, self.analytics_range()
        ).data["kpis"]
        self.assertEqual(gents_kpis["total_sets"], 5)
        self.assertEqual(gents_kpis["total_pieces"], 15)
        self.assertEqual(gents_kpis["total_value"], 7500.0)

        self.client.credentials(**get_auth_header(kids_admin))
        kids_kpis = self.client.get(
            self.analytics_url, self.analytics_range()
        ).data["kpis"]
        self.assertEqual(kids_kpis["total_sets"], 2)
        self.assertEqual(kids_kpis["total_pieces"], 6)
        self.assertEqual(kids_kpis["total_value"], 1800.0)

        self.client.credentials(**get_auth_header(super_user))
        all_kpis = self.client.get(
            self.analytics_url, self.analytics_range()
        ).data["kpis"]
        self.assertEqual(all_kpis["total_sets"], 7)
        self.assertEqual(all_kpis["total_pieces"], 21)
        self.assertEqual(all_kpis["total_value"], 9300.0)

    def test_snapshot_fields_ignore_item_changes(self):
        self._item(self.order, quantity=7)

        self.item.price = 999.00
        self.item.is_deleted = True
        self.item.save()

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.analytics_url, self.analytics_range())

        kpis = response.data["kpis"]
        self.assertEqual(kpis["total_sets"], 7)
        self.assertEqual(kpis["total_pieces"], 21)
        self.assertEqual(kpis["total_value"], 10500.0)

    def test_empty_range_returns_zero_totals_not_null(self):
        self._item(self.order, quantity=7)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(
            self.analytics_url, {"from": "2020-01-01", "to": "2020-01-02"}
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        kpis = response.data["kpis"]
        self.assertEqual(kpis["total"], 0)
        self.assertEqual(kpis["total_sets"], 0)
        self.assertEqual(kpis["total_pieces"], 0)
        self.assertEqual(kpis["total_value"], 0.0)
        self.assertIsNotNone(kpis["total_value"])

    def test_total_value_matches_invoice_totals(self):
        self._item(self.order, quantity=7)
        self._item(self.order, quantity=3)
        other = self._placed_order(status="DISPATCHED")
        self._item(other, quantity=2, price=400.00, size_group="S,M,L,XL")

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.analytics_url, self.analytics_range())

        invoice_total = 0.0
        for order_id in (self.order.id, other.id):
            invoice_response = self.client.get(
                f"/api/orders/{order_id}/invoice/"
            )
            self.assertEqual(invoice_response.status_code, status.HTTP_200_OK)
            invoice_total += invoice_response.data["total_price"]

        self.assertEqual(response.data["kpis"]["total_value"], invoice_total)
        self.assertEqual(invoice_total, 10 * 500 * 3 + 2 * 400 * 4)


class AnalyticsAgentBreakdownTests(DraftTestBase):
    """agent_analytics groups placed orders by agent without double counting."""

    analytics_url = "/api/dashboard/analytics/"

    def _item(self, order, quantity, price=500.00, size_group="M,L,XL",
              item_type="gents", item=None, variant=None):
        return OrderItem.objects.create(
            order=order,
            item=item or self.item,
            variant=variant or self.variant,
            quantity=quantity,
            packed_quantity=0,
            item_name=(item or self.item).name,
            item_price=price,
            size_group=size_group,
            item_type=item_type,
        )

    def test_rows_and_summary_reconcile_without_double_counting(self):
        second_user = User.objects.create_user(
            username="agent2", email="agent2@test.com", password="pass1234",
            role="AGENT", brand=self.brand,
        )
        second_agent = Agent.objects.create(
            user=second_user, contact="3333333333"
        )
        idle_user = User.objects.create_user(
            username="agent_without_orders", email="idle@test.com",
            password="pass1234", role="AGENT", brand=self.brand,
        )
        Agent.objects.create(user=idle_user, contact="4444444444")

        self._item(self.order, quantity=7)  # 500 x 7 x 3 = 10,500
        self._item(self.order, quantity=2, price=100.00,
                   size_group="S,M,L,XL,XXL")  # 100 x 2 x 5 = 1,000

        second_order = Order.objects.create(
            customer=self.customer, agent=second_agent, status="PACKED"
        )
        self._item(second_order, quantity=1, price=400.00)  # 400 x 1 x 3

        unassigned_order = Order.objects.create(
            customer=self.customer, agent=None, status="PENDING"
        )
        self._item(unassigned_order, quantity=5)  # 500 x 5 x 3 = 7,500

        self.make_draft(created_by=self.agent_user, with_item=True)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.analytics_url, self.analytics_range())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        breakdown = response.data["agent_analytics"]
        self.assertEqual(breakdown["summary"], {
            "agents": 2,
            "orders": 2,
            "order_amount": 12700.0,
        })
        self.assertEqual([row["username"] for row in breakdown["agents"]],
                         ["agent1", "agent2"])
        self.assertEqual(breakdown["agents"][0], {
            "id": self.agent.id,
            "username": "agent1",
            "orders": 1,
            "order_amount": 11500.0,
        })
        self.assertEqual(breakdown["agents"][1], {
            "id": second_agent.id,
            "username": "agent2",
            "orders": 1,
            "order_amount": 1200.0,
        })

        kpis = response.data["kpis"]
        self.assertEqual(kpis["total"], 3)
        self.assertEqual(kpis["total_value"], 20200.0)
        self.assertEqual(
            breakdown["summary"]["order_amount"] + 7500.0,
            kpis["total_value"],
        )

    def test_date_range_and_business_scope_match_existing_analytics(self):
        old_order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="PENDING"
        )
        self._item(old_order, quantity=3)
        Order.objects.filter(id=old_order.id).update(
            created_at=timezone.now() - timedelta(days=45)
        )

        kids_item = Item.objects.create(
            name="Kids Tee", price=300.00, type="kids", brand=self.brand
        )
        kids_variant = ItemVariant.objects.create(
            item=kids_item, display_order="201"
        )
        kids_order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="PENDING"
        )
        self._item(kids_order, quantity=2, price=300.00, size_group="20-24",
                   item_type="kids", item=kids_item, variant=kids_variant)

        self._item(self.order, quantity=5)

        self.client.credentials(**get_auth_header(self.admin_user))
        gents = self.client.get(
            self.analytics_url, self.analytics_range()
        ).data["agent_analytics"]
        self.assertEqual(gents["summary"], {
            "agents": 1,
            "orders": 1,
            "order_amount": 7500.0,
        })

        kids_admin = User.objects.create_user(
            username="kidsadmin", email="kidsadmin@test.com",
            password="pass1234", role="ADMIN", business="kids",
            brand=self.brand,
        )
        self.client.credentials(**get_auth_header(kids_admin))
        kids = self.client.get(
            self.analytics_url, self.analytics_range()
        ).data["agent_analytics"]
        self.assertEqual(kids["summary"], {
            "agents": 1,
            "orders": 1,
            "order_amount": 1800.0,
        })

    def test_empty_range_returns_an_empty_agent_breakdown(self):
        self._item(self.order, quantity=5)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(
            self.analytics_url,
            {"from": "2099-01-01", "to": "2099-01-02"},
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["agent_analytics"], {
            "summary": {"agents": 0, "orders": 0, "order_amount": 0},
            "agents": [],
        })


class AnalyticsItemBreakdownTests(DraftTestBase):
    """item_analytics groups placed order items by size chart and fabric."""

    analytics_url = "/api/dashboard/analytics/"

    def _item(self, order, quantity, price=500.00, size_group="M,L,XL",
              item_type="gents", item=None, variant=None):
        target = item or self.item
        return OrderItem.objects.create(
            order=order,
            item=target,
            variant=variant or self.variant,
            quantity=quantity,
            packed_quantity=0,
            item_name=target.name,
            item_price=price,
            size_group=size_group,
            item_type=item_type,
        )

    def _chart(self, name):
        return ItemType.objects.get_or_create(brand=self.brand, code=name.lower(), defaults={"name": name})[0]

    def _make_item(self, name, price, category, fabric, item_type="gents"):
        item = Item.objects.create(
            name=name,
            price=price,
            type=item_type,
            brand=self.brand,
            item_type=self._chart(category),
            fabric=fabric,
        )
        variant = ItemVariant.objects.create(item=item, display_order="201")
        return item, variant

    def test_category_and_fabric_totals_reconcile_with_kpis(self):
        shirt, shirt_variant = self._make_item(
            "Formal Shirt", 200.00, "Shirts", "Cotton"
        )
        trouser, trouser_variant = self._make_item(
            "Chinos", 400.00, "Trousers", "Denim"
        )

        # Blank category/fabric on the default item must stay in the report.
        self._item(self.order, quantity=2)  # 2 x 3 pcs x 500 = 3,000
        self._item(
            self.order, quantity=3, price=200.00,
            item=shirt, variant=shirt_variant,
        )  # 3 x 3 pcs x 200 = 1,800
        self._item(
            self.order, quantity=1, price=400.00, size_group="S,M,L,XL,XXL",
            item=trouser, variant=trouser_variant,
        )  # 1 x 5 pcs x 400 = 2,000
        self._item(
            self.order, quantity=2, price=200.00, size_group="S,M,L,XL",
            item=shirt, variant=shirt_variant,
        )  # 2 x 4 pcs x 200 = 1,600

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.analytics_url, self.analytics_range())

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        kpis = response.data["kpis"]
        breakdown = response.data["item_analytics"]

        self.assertEqual(kpis["total_pieces"], 28)
        self.assertEqual(kpis["total_value"], 8400.0)
        self.assertEqual(breakdown["summary"], {
            "total_pieces": 28,
            "total_sales": 8400.0,
            "distinct_items": 3,
        })

        categories = {row["name"]: row for row in breakdown["size_charts"]}
        self.assertEqual(categories["Shirts"], {
            "name": "Shirts", "pieces": 17, "sales": 3400.0,
        })
        self.assertEqual(categories["Trousers"], {
            "name": "Trousers", "pieces": 5, "sales": 2000.0,
        })
        self.assertEqual(categories["No size chart"], {
            "name": "No size chart", "pieces": 6, "sales": 3000.0,
        })
        self.assertEqual(
            sum(row["pieces"] for row in breakdown["size_charts"]),
            breakdown["summary"]["total_pieces"],
        )
        self.assertAlmostEqual(
            sum(row["sales"] for row in breakdown["size_charts"]),
            breakdown["summary"]["total_sales"],
        )
        self.assertEqual(breakdown["size_charts"][0]["name"], "Shirts")

        fabrics = {row["name"]: row for row in breakdown["fabrics"]}
        self.assertEqual(fabrics["Cotton"], {
            "name": "Cotton", "pieces": 17, "sales": 3400.0,
        })
        self.assertEqual(fabrics["Denim"], {
            "name": "Denim", "pieces": 5, "sales": 2000.0,
        })
        self.assertEqual(fabrics["Fabric not set"], {
            "name": "Fabric not set", "pieces": 6, "sales": 3000.0,
        })
        self.assertEqual(
            sum(row["pieces"] for row in breakdown["fabrics"]),
            breakdown["summary"]["total_pieces"],
        )
        self.assertAlmostEqual(
            sum(row["sales"] for row in breakdown["fabrics"]),
            breakdown["summary"]["total_sales"],
        )

    def test_breakdown_excludes_drafts_and_out_of_range_orders(self):
        self.item.item_type = self._chart("Shirts")
        self.item.fabric = "Cotton"
        self.item.save()

        self.make_draft(created_by=self.agent_user, with_item=True)

        old_order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="PENDING"
        )
        self._item(old_order, quantity=9)
        Order.objects.filter(id=old_order.id).update(
            created_at=timezone.now() - timedelta(days=45)
        )

        self._item(self.order, quantity=2)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.analytics_url, self.analytics_range())

        breakdown = response.data["item_analytics"]
        self.assertEqual(breakdown["summary"], {
            "total_pieces": 6,
            "total_sales": 3000.0,
            "distinct_items": 1,
        })
        self.assertEqual([row["name"] for row in breakdown["size_charts"]],
                         ["Shirts"])
        self.assertEqual([row["name"] for row in breakdown["fabrics"]],
                         ["Cotton"])
        self.assertEqual(
            breakdown["summary"]["total_pieces"],
            response.data["kpis"]["total_pieces"],
        )
        self.assertEqual(
            breakdown["summary"]["total_sales"],
            response.data["kpis"]["total_value"],
        )

    def test_breakdown_scopes_to_admin_business(self):
        self.item.item_type = self._chart("Gents")
        self.item.fabric = "Cotton"
        self.item.save()

        kids_item, kids_variant = self._make_item(
            "Kids Tee", 300.00, "Kids", "Cotton Kids", item_type="kids"
        )
        kids_order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="PENDING"
        )
        self._item(
            kids_order, quantity=2, price=300.00, size_group="20-24",
            item_type="kids", item=kids_item, variant=kids_variant,
        )
        self._item(self.order, quantity=3)

        self.client.credentials(**get_auth_header(self.admin_user))
        gents = self.client.get(
            self.analytics_url, self.analytics_range()
        ).data["item_analytics"]
        self.assertEqual(gents["summary"], {
            "total_pieces": 9,
            "total_sales": 4500.0,
            "distinct_items": 1,
        })
        self.assertEqual([row["name"] for row in gents["size_charts"]],
                         ["Gents"])

        kids_admin = User.objects.create_user(
            username="kidsadmin", email="kidsadmin@test.com",
            password="pass1234", role="ADMIN", business="kids",
            brand=self.brand,
        )
        self.client.credentials(**get_auth_header(kids_admin))
        kids = self.client.get(
            self.analytics_url, self.analytics_range()
        ).data["item_analytics"]
        self.assertEqual(kids["summary"], {
            "total_pieces": 6,
            "total_sales": 1800.0,
            "distinct_items": 1,
        })
        self.assertEqual([row["name"] for row in kids["size_charts"]],
                         ["Kids"])


class AdminDraftRetrieveTests(DraftTestBase):
    """A freshly created admin draft must be immediately retrievable.

    Regression: the admin business-type filter joined ``items__item_type``,
    which excluded item-less drafts and made the retrieve 404.
    """

    def _make_admin(self, username, business="", superuser=False):
        if superuser:
            return User.objects.create_superuser(
                username=username,
                email=f"{username}@test.com",
                password="pass1234",
            )
        return User.objects.create_user(
            username=username,
            email=f"{username}@test.com",
            password="pass1234",
            role="ADMIN",
            business=business,
            brand=self.brand,
        )

    def _create_draft(self, admin):
        self.client.credentials(**get_auth_header(admin))
        response = self.client.post(
            self.orders_url,
            {
                "customer": self.customer.id,
                "status": "DRAFT",
                "agent": self.agent.id,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        return response.data["id"]

    def test_admin_can_retrieve_own_fresh_draft_for_every_admin_type(self):
        admins = {
            "superuser": self._make_admin("superadmin", superuser=True),
            "gents": self._make_admin("gentsadmin", business="gents"),
            "kids": self._make_admin("kidsadmin", business="kids"),
            "no_business": self._make_admin("plainadmin", business=""),
        }

        for label, admin in admins.items():
            with self.subTest(admin=label):
                draft_id = self._create_draft(admin)
                response = self.client.get(f"/api/orders/{draft_id}/")
                self.assertEqual(
                    response.status_code,
                    status.HTTP_200_OK,
                    msg=f"{label} retrieve failed: {response.status_code} {response.data}",
                )
                self.assertEqual(response.data["id"], draft_id)

    def test_fresh_admin_draft_survives_list_call(self):
        admin = self._make_admin("gentslistadmin", business="gents")
        draft_id = self._create_draft(admin)

        list_response = self.client.get(self.orders_url)
        self.assertEqual(list_response.status_code, status.HTTP_200_OK)

        retrieve = self.client.get(f"/api/orders/{draft_id}/")
        self.assertEqual(retrieve.status_code, status.HTTP_200_OK)
        self.assertTrue(Order.objects.filter(id=draft_id, status="DRAFT").exists())


class AdminDraftEndToEndTests(DraftTestBase):
    """Admin creates a draft, adds items, places it, stock drops, agent sees it."""

    def _stock(self, variant, size="M,L,XL"):
        return ItemVariantSize.objects.get(item_variant=variant, size=size).stock

    def test_admin_draft_full_flow(self):
        variant2 = ItemVariant.objects.create(item=self.item, display_order="102")
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=100
        )
        ItemVariantSize.objects.create(
            item_variant=variant2, size="M,L,XL", stock=100
        )

        self.client.credentials(**get_auth_header(self.admin_user))

        create = self.client.post(
            self.orders_url,
            {
                "customer": self.customer.id,
                "status": "DRAFT",
                "agent": self.agent.id,
            },
            format="json",
        )
        self.assertEqual(create.status_code, status.HTTP_201_CREATED)
        order_id = create.data["id"]

        self.assertEqual(
            self.client.get(f"/api/orders/{order_id}/").status_code,
            status.HTTP_200_OK,
        )

        for variant, qty in ((self.variant, 3), (variant2, 4)):
            add = self.client.post(
                f"/api/orders/{order_id}/add-item/",
                {
                    "qr_code": str(variant.qr_code),
                    "quantity": qty,
                    "size_group": "M,L,XL",
                },
                format="json",
            )
            self.assertEqual(add.status_code, status.HTTP_201_CREATED)

        place = self.client.post(
            f"/api/orders/{order_id}/place-order/", {}, format="json"
        )
        self.assertEqual(place.status_code, status.HTTP_200_OK)

        order = Order.objects.get(id=order_id)
        self.assertEqual(order.status, "PENDING")
        self.assertEqual(self._stock(self.variant), 97)
        self.assertEqual(self._stock(variant2), 96)

        # The order shows up in the customer's agent's history.
        self.client.credentials(**get_auth_header(self.agent_user))
        agent_list = self.client.get(self.orders_url)
        self.assertEqual(agent_list.status_code, status.HTTP_200_OK)
        payload = agent_list.data
        rows = payload["results"] if isinstance(payload, dict) else payload
        self.assertIn(order_id, [row["id"] for row in rows])


class NotifyFailureResilienceTests(DraftTestBase):
    """A broker outage must never change the HTTP response or business state."""

    def _broker_down(self):
        patcher = mock.patch("apps.notification.utils.send_push_to_user")
        task = patcher.start()
        task.apply_async.side_effect = OperationalError("Connection refused")
        self.addCleanup(patcher.stop)
        return task

    def _stock(self):
        return ItemVariantSize.objects.get(
            item_variant=self.variant, size="M,L,XL"
        ).stock

    def test_admin_place_order_succeeds_when_notify_raises(self):
        draft = self.make_draft(created_by=self.admin_user, agent=self.agent)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=10
        )
        self.make_order_item(draft, quantity=4)

        self._broker_down()
        self.client.credentials(**get_auth_header(self.admin_user))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/orders/{draft.id}/place-order/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "PENDING")
        self.assertEqual(self._stock(), 6)

    def test_agent_place_order_succeeds_when_notify_raises(self):
        draft = self.make_draft(created_by=self.agent_user)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=10
        )
        self.make_order_item(draft, quantity=4)

        self._broker_down()
        self.client.credentials(**get_auth_header(self.agent_user))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/orders/{draft.id}/place-order/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "PENDING")
        self.assertEqual(self._stock(), 6)

    def test_out_of_stock_400_preserved_when_notify_raises(self):
        draft = self.make_draft(created_by=self.agent_user)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=1
        )
        self.make_order_item(draft, quantity=4)

        self._broker_down()
        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(
            f"/api/orders/{draft.id}/place-order/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertTrue(response.data["out_of_stock_items"])
        draft.refresh_from_db()
        self.assertEqual(draft.status, "DRAFT")
        self.assertEqual(self._stock(), 1)

    def test_dispatch_succeeds_when_notify_raises(self):
        packed = self.make_order_item(self.order, quantity=2)
        packed.packed_quantity = 6
        packed.save()

        self._broker_down()
        self.client.credentials(**get_auth_header(self.admin_user))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/orders/{self.order.id}/dispatch/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, "DISPATCHED")


class PartialDispatchNotificationTests(DraftTestBase):
    def test_notification_targets_dispatched_order_and_keeps_remainder(self):
        order_item = self.make_order_item(self.order, quantity=4)
        order_item.packed_quantity = 3
        order_item.save(update_fields=["packed_quantity"])

        self.client.credentials(**get_auth_header(self.admin_user))
        with mock.patch(
            "apps.notification.utils.send_push_to_user"
        ) as web_push, mock.patch("apps.notification.utils.send_fcm_to_user"):
            with self.captureOnCommitCallbacks(execute=True):
                response = self.client.post(
                    f"/api/orders/{self.order.id}/dispatch/",
                    {"dispatch_type": "partial"},
                    format="json",
                )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        remaining_id = response.data["remaining_order_id"]
        self.assertNotEqual(remaining_id, self.order.id)

        data = web_push.apply_async.call_args.kwargs["kwargs"]["data"]
        self.assertEqual(data["order_id"], str(self.order.id))
        self.assertEqual(data["remaining_order_id"], str(remaining_id))


class StockDepletionNotifyTests(DraftTestBase):
    """Placing an order that drains a size to 0 must notify admins."""

    def _capture_queued(self):
        patchers = [
            mock.patch("apps.notification.utils.send_push_to_user"),
            mock.patch("apps.notification.utils.send_fcm_to_user"),
        ]
        mocks = [p.start() for p in patchers]
        for m in mocks:
            self.addCleanup(m.stop)
        return mocks

    def test_place_order_hits_zero_notifies_admins(self):
        draft = self.make_draft(created_by=self.agent_user)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=4
        )
        self.make_order_item(draft, quantity=4)

        web, fcm = self._capture_queued()
        self.client.credentials(**get_auth_header(self.agent_user))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/orders/{draft.id}/place-order/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "PENDING")

        titles = []
        for call in web.apply_async.call_args_list:
            args = call.kwargs["args"]
            titles.append(args[1])
        fcm_titles = [
            call.kwargs["args"][1]
            for call in fcm.apply_async.call_args_list
        ]
        self.assertIn("Item Out of Stock", titles)
        self.assertIn("Item Out of Stock", fcm_titles)

    def test_place_order_not_to_zero_no_stock_alert(self):
        draft = self.make_draft(created_by=self.agent_user)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=10
        )
        self.make_order_item(draft, quantity=4)

        web, _ = self._capture_queued()
        self.client.credentials(**get_auth_header(self.agent_user))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/orders/{draft.id}/place-order/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        titles = [
            call.kwargs["args"][1]
            for call in web.apply_async.call_args_list
        ]
        self.assertNotIn("Item Out of Stock", titles)

    def test_agent_order_notifies_only_the_designated_company_admin(self):
        recipient = User.objects.create_user(
            username="order-recipient", email="recipient@example.test", role="ADMIN", brand=self.brand,
        )
        self.brand.order_notification_admin = recipient
        self.brand.save(update_fields=["order_notification_admin"])
        self.agent_user.display_name = "Field Agent"
        self.agent_user.save(update_fields=["display_name"])
        draft = self.make_draft(created_by=self.agent_user)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=10
        )
        self.make_order_item(draft, quantity=2)

        web, fcm = self._capture_queued()
        self.client.credentials(**get_auth_header(self.agent_user))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/orders/{draft.id}/place-order/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        draft.refresh_from_db()
        self.assertEqual(draft.status, "PENDING")

        for delivery in (web, fcm):
            delivery.apply_async.assert_called_once()
            arguments = delivery.apply_async.call_args.kwargs
            self.assertEqual(arguments["args"], (
                recipient.pk, "New Order Received",
                f"Agent Field Agent has taken a new order. Order ID: {draft.pk}",
            ))
            self.assertEqual(arguments["kwargs"]["data"], {
                "type": "order_status", "event": "agent_order_placed", "order_id": str(draft.pk),
                "recipient_user_id": str(recipient.pk), "brand_id": str(self.brand.pk),
            })

        with self.captureOnCommitCallbacks(execute=True):
            self.client.post(f"/api/orders/{draft.pk}/place-order/", {}, format="json")
        fcm.apply_async.assert_called_once()

    def test_unassigned_company_agent_order_does_not_broadcast(self):
        draft = self.make_draft(created_by=self.agent_user)
        ItemVariantSize.objects.create(item_variant=self.variant, size="M,L,XL", stock=10)
        self.make_order_item(draft, quantity=2)
        web, fcm = self._capture_queued()
        self.client.credentials(**get_auth_header(self.agent_user))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"/api/orders/{draft.pk}/place-order/", {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        web.apply_async.assert_not_called()
        fcm.apply_async.assert_not_called()

    def test_pre_exhausted_other_size_row_does_not_alert(self):
        draft = self.make_draft(created_by=self.agent_user)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=10
        )
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="S", stock=0
        )
        self.make_order_item(draft, quantity=4)

        web, _ = self._capture_queued()
        self.client.credentials(**get_auth_header(self.agent_user))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                f"/api/orders/{draft.id}/place-order/", {}, format="json"
            )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        titles = [
            call.kwargs["args"][1]
            for call in web.apply_async.call_args_list
        ]
        self.assertNotIn("Item Out of Stock", titles)


class OrderEditFlowTests(DraftTestBase):
    """Edit-mode lifecycle: start-edit sets EDITING, save/cancel revert cleanly."""

    def _variant_stock(self, quantity=5, stock=100):
        order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="PENDING"
        )
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=stock
        )
        self.make_order_item(order, quantity=quantity)
        return order

    def test_start_edit_sets_editing_with_snapshot(self):
        order = self._variant_stock()

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(f"/api/orders/{order.id}/start-edit/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.status, "EDITING")
        self.assertEqual(order.previous_edit_status, "PENDING")
        self.assertEqual(len(order.reservation_snapshot), 1)
        self.assertIsNotNone(order.editing_started_at)

    def test_second_start_edit_rejected_while_editing(self):
        order = self._variant_stock()
        self.client.credentials(**get_auth_header(self.agent_user))

        first = self.client.post(f"/api/orders/{order.id}/start-edit/")
        self.assertEqual(first.status_code, status.HTTP_200_OK)

        second = self.client.post(f"/api/orders/{order.id}/start-edit/")
        self.assertEqual(second.status_code, status.HTTP_400_BAD_REQUEST)

    def test_start_edit_rejects_non_editable_status(self):
        dispatched = Order.objects.create(
            customer=self.customer, agent=self.agent, status="DISPATCHED"
        )
        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(f"/api/orders/{dispatched.id}/start-edit/")
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_agent_cannot_start_edit_another_agents_order(self):
        other_user = User.objects.create_user(
            username="agent2",
            email="agent2@test.com",
            password="pass1234",
            role="AGENT", brand=self.brand,
        )
        other_agent = Agent.objects.create(user=other_user, contact="3333333333")
        order = Order.objects.create(
            customer=self.customer, agent=other_agent, status="PENDING"
        )

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(f"/api/orders/{order.id}/start-edit/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        order.refresh_from_db()
        self.assertEqual(order.status, "PENDING")

    def test_admin_can_start_edit_any_order(self):
        order = self._variant_stock()

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(f"/api/orders/{order.id}/start-edit/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        order.refresh_from_db()
        self.assertEqual(order.status, "EDITING")

    def test_save_edit_requires_editing_mode(self):
        order = self._variant_stock()
        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(
            f"/api/orders/{order.id}/save-edit/",
            {"notes": "nope"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)

    def test_complete_edit_cycle_preserves_stock_and_restores_pending(self):
        order = self._variant_stock(quantity=5, stock=100)

        self.client.credentials(**get_auth_header(self.agent_user))
        start = self.client.post(f"/api/orders/{order.id}/start-edit/")
        self.assertEqual(start.status_code, status.HTTP_200_OK)

        save = self.client.post(
            f"/api/orders/{order.id}/save-edit/",
            {"notes": "edited note", "expected_delivery_date": "2026-10-01"},
            format="json",
        )
        self.assertEqual(save.status_code, status.HTTP_200_OK)

        order.refresh_from_db()
        self.assertEqual(order.status, "PENDING")
        self.assertEqual(order.notes, "edited note")
        self.assertEqual(order.reservation_snapshot, [])
        self.assertIsNone(order.editing_started_at)
        self.assertIsNone(order.previous_edit_status)
        self.assertEqual(order.items.count(), 1)

    def test_cancel_edit_restores_snapshot_and_reverts_status(self):
        order = self._variant_stock(quantity=5, stock=100)

        self.client.credentials(**get_auth_header(self.agent_user))
        start = self.client.post(f"/api/orders/{order.id}/start-edit/")
        self.assertEqual(start.status_code, status.HTTP_200_OK)

        order.items.all().delete()

        cancel = self.client.post(f"/api/orders/{order.id}/cancel-edit/")
        self.assertEqual(cancel.status_code, status.HTTP_200_OK)

        order.refresh_from_db()
        self.assertEqual(order.status, "PENDING")
        self.assertEqual(order.items.count(), 1)
        self.assertEqual(order.items.first().quantity, 5)
        self.assertEqual(order.reservation_snapshot, [])
        self.assertEqual(order.editing_started_at, None)
        self.assertEqual(order.previous_edit_status, None)

    def test_admin_can_add_item_during_editing(self):
        order = self._variant_stock()

        self.client.credentials(**get_auth_header(self.admin_user))
        start = self.client.post(f"/api/orders/{order.id}/start-edit/")
        self.assertEqual(start.status_code, status.HTTP_200_OK)

        add = self.client.post(
            f"/api/orders/{order.id}/add-item/",
            {
                "qr_code": str(self.variant.qr_code),
                "quantity": 2,
                "size_group": "M,L,XL",
            },
            format="json",
        )
        self.assertEqual(add.status_code, status.HTTP_201_CREATED)
        self.assertEqual(order.items.count(), 2)

    def test_packed_order_edit_returns_to_packed(self):
        packed = Order.objects.create(
            customer=self.customer, agent=self.agent, status="PACKED"
        )
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=50
        )
        self.make_order_item(packed, quantity=3)

        self.client.credentials(**get_auth_header(self.admin_user))
        start = self.client.post(f"/api/orders/{packed.id}/start-edit/")
        self.assertEqual(start.status_code, status.HTTP_200_OK)

        save = self.client.post(
            f"/api/orders/{packed.id}/save-edit/", {}, format="json"
        )
        self.assertEqual(save.status_code, status.HTTP_200_OK)

        packed.refresh_from_db()
        self.assertEqual(packed.status, "PACKED")
        self.assertEqual(
            ItemVariantSize.objects.get(
                item_variant=self.variant, size="M,L,XL"
            ).stock,
            50,
        )

    def test_save_edit_without_stock_returns_400_and_keeps_editing(self):
        order = self._variant_stock(quantity=5, stock=10)

        self.client.credentials(**get_auth_header(self.admin_user))
        start = self.client.post(f"/api/orders/{order.id}/start-edit/")
        self.assertEqual(start.status_code, status.HTTP_200_OK)

        add = self.client.post(
            f"/api/orders/{order.id}/add-item/",
            {
                "qr_code": str(self.variant.qr_code),
                "quantity": 20,
                "size_group": "M,L,XL",
            },
            format="json",
        )
        self.assertEqual(add.status_code, status.HTTP_201_CREATED)

        with mock.patch("apps.notification.utils.send_push_to_user.apply_async"):
            with mock.patch("apps.notification.utils.send_fcm_to_user.apply_async"):
                save = self.client.post(
                    f"/api/orders/{order.id}/save-edit/", {}, format="json"
                )
        self.assertEqual(save.status_code, status.HTTP_400_BAD_REQUEST)
        order.refresh_from_db()
        self.assertEqual(order.status, "EDITING")
        self.assertEqual(
            ItemVariantSize.objects.get(
                item_variant=self.variant, size="M,L,XL"
            ).stock,
            10,
        )

    def test_direct_item_update_insufficient_stock_rolls_back_return(self):
        order = self._variant_stock(quantity=5, stock=10)
        order_item = order.items.first()

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.patch(
            f"/api/orders/order-items/{order_item.id}/",
            {"quantity": 20},
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            ItemVariantSize.objects.get(
                item_variant=self.variant, size="M,L,XL"
            ).stock,
            10,
        )


class PlaceDraftOrderIdempotencyTests(DraftTestBase):
    def test_shared_place_function_rejects_already_placed_order(self):
        from apps.orders.views import place_draft_order

        draft = self.make_draft(created_by=self.agent_user, with_item=True)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=10
        )

        first = place_draft_order(draft, {}, placed_by=self.agent_user)
        # Simulate a second request holding the stale DRAFT instance it read
        # before the first request committed.
        draft.status = "DRAFT"
        second = place_draft_order(draft, {}, placed_by=self.agent_user)

        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(
            second.data["error"], "This order has already been placed."
        )
        self.assertEqual(
            ItemVariantSize.objects.get(
                item_variant=self.variant, size="M,L,XL"
            ).stock,
            5,
        )


class OrderEditBusinessScopeTests(DraftTestBase):
    """An admin may only edit an order inside their own business scope.

    ``self.admin_user`` is scoped to the ``gents`` business while
    ``self.item`` is a gents item, so a ``kids`` order stands in for
    an out-of-scope order.
    """

    def setUp(self):
        super().setUp()

        self.kids_item = Item.objects.create(
            name="Kids Tee",
            price=300.00,
            type="kids",
            brand=self.brand,
        )
        self.kids_variant = ItemVariant.objects.create(
            item=self.kids_item, display_order="201"
        )
        ItemVariantSize.objects.create(
            item_variant=self.kids_variant, size="20-36", stock=100
        )

    def kids_order(self, order_status="PENDING", quantity=4):
        order = Order.objects.create(
            customer=self.customer, agent=self.agent, status=order_status
        )
        OrderItem.objects.create(
            order=order,
            item=self.kids_item,
            variant=self.kids_variant,
            quantity=quantity,
            packed_quantity=0,
            item_name="Kids Tee",
            item_price=300.00,
            size_group="20-36",
            item_type="kids",
        )
        return order

    def editing_kids_order(self, editor):
        order = self.kids_order("PENDING")
        self.client.credentials(**get_auth_header(editor))
        start = self.client.post(f"/api/orders/{order.id}/start-edit/")
        self.assertEqual(start.status_code, status.HTTP_200_OK)
        return order

    def test_admin_cannot_start_edit_out_of_business_order(self):
        order = self.kids_order()

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(f"/api/orders/{order.id}/start-edit/")

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        order.refresh_from_db()
        self.assertEqual(order.status, "PENDING")
        self.assertEqual(order.reservation_snapshot, [])

    def test_admin_cannot_save_edit_out_of_business_order(self):
        order = self.editing_kids_order(self.agent_user)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            f"/api/orders/{order.id}/save-edit/", {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        order.refresh_from_db()
        self.assertEqual(order.status, "EDITING")

    def test_admin_cannot_add_item_to_out_of_business_edit(self):
        order = self.editing_kids_order(self.agent_user)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            f"/api/orders/{order.id}/add-item/",
            {
                "qr_code": str(self.kids_variant.qr_code),
                "quantity": 1,
                "size_group": "20-36",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        order.refresh_from_db()
        self.assertEqual(order.items.count(), 1)

    def test_admin_cannot_cancel_out_of_business_edit_session(self):
        order = self.editing_kids_order(self.agent_user)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(f"/api/orders/{order.id}/cancel-edit/")

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)
        order.refresh_from_db()
        self.assertEqual(order.status, "EDITING")

    def test_admin_without_business_scope_may_edit_any_business(self):
        superuser = User.objects.create_user(
            username="admin2",
            email="admin2@test.com",
            password="pass1234",
            role="ADMIN",
            business="",
            brand=self.brand,
        )
        order = self.kids_order()

        self.client.credentials(**get_auth_header(superuser))
        start = self.client.post(f"/api/orders/{order.id}/start-edit/")
        self.assertEqual(start.status_code, status.HTTP_200_OK)

        add = self.client.post(
            f"/api/orders/{order.id}/add-item/",
            {
                "qr_code": str(self.kids_variant.qr_code),
                "quantity": 1,
                "size_group": "20-36",
            },
            format="json",
        )
        self.assertEqual(add.status_code, status.HTTP_201_CREATED)

    def test_agent_without_item_assignment_cannot_add_to_another_agents_edit(
        self,
    ):
        """An agent with no assignment for the item is rejected.

        ``add-item`` authorises agents through their AgentItem assignments
        rather than an order-ownership check, so this is the guard that stops
        one agent from topping up another agent's in-progress edit.
        """
        order = self.editing_kids_order(self.agent_user)

        other_user = User.objects.create_user(
            username="agent2",
            email="agent2@test.com",
            password="pass1234",
            role="AGENT", brand=self.brand,
        )
        other_agent = Agent.objects.create(user=other_user, contact="3333333333")

        self.client.credentials(**get_auth_header(other_user))
        response = self.client.post(
            f"/api/orders/{order.id}/add-item/",
            {
                "qr_code": str(self.kids_variant.qr_code),
                "quantity": 1,
                "size_group": "20-36",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("not assigned", response.data["error"])
        order.refresh_from_db()
        self.assertEqual(order.items.count(), 1)
        self.assertNotEqual(order.agent_id, other_agent.id)

    def test_edit_responses_expose_status_and_order_id(self):
        order = Order.objects.create(
            customer=self.customer, agent=self.agent, status="PENDING"
        )
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=100
        )
        self.make_order_item(order, quantity=5)

        self.client.credentials(**get_auth_header(self.admin_user))

        start = self.client.post(f"/api/orders/{order.id}/start-edit/")
        self.assertEqual(start.status_code, status.HTTP_200_OK)
        self.assertEqual(start.data["status"], "EDITING")
        self.assertEqual(start.data["order_id"], order.id)

        with mock.patch("apps.notification.utils.send_push_to_user.apply_async"):
            with mock.patch("apps.notification.utils.send_fcm_to_user.apply_async"):
                save = self.client.post(
                    f"/api/orders/{order.id}/save-edit/", {}, format="json"
                )
        self.assertEqual(save.status_code, status.HTTP_200_OK)
        self.assertEqual(save.data["status"], "PENDING")
        self.assertEqual(save.data["order_id"], order.id)

        self.client.post(f"/api/orders/{order.id}/start-edit/")
        cancel = self.client.post(f"/api/orders/{order.id}/cancel-edit/")
        self.assertEqual(cancel.status_code, status.HTTP_200_OK)
        self.assertEqual(cancel.data["status"], "PENDING")
        self.assertEqual(cancel.data["order_id"], order.id)


class AbandonedDraftTestBase(DraftTestBase):
    """Shared helpers for the admin abandoned-draft endpoints."""

    drafts_url = "/api/orders/admin-drafts/"

    def accept_url(self, order_id):
        return f"/api/orders/{order_id}/admin-accept-draft/"

    def reject_url(self, order_id):
        return f"/api/orders/{order_id}/admin-reject-draft/"

    def _capture_queued(self):
        patchers = [
            mock.patch("apps.notification.utils.send_push_to_user"),
            mock.patch("apps.notification.utils.send_fcm_to_user"),
        ]
        mocks = [p.start() for p in patchers]
        for m in mocks:
            self.addCleanup(m.stop)
        return mocks

    def _titles(self, queued_mock, title=None):
        calls = []
        for call in queued_mock.apply_async.call_args_list:
            if title is None or call.kwargs["args"][1] == title:
                calls.append(call)
        return calls

    def make_kids_draft(self):
        """A draft whose item is of the ``kids`` business type."""
        kids_item = Item.objects.create(
            name="Kids Tee", price=300.00, type="kids", brand=self.brand
        )
        kids_variant = ItemVariant.objects.create(
            item=kids_item, display_order="201"
        )
        draft = Order.objects.create(
            customer=self.customer,
            agent=self.agent,
            status="DRAFT",
            created_by=self.agent_user,
        )
        OrderItem.objects.create(
            order=draft,
            item=kids_item,
            variant=kids_variant,
            quantity=2,
            packed_quantity=0,
            item_name="Kids Tee",
            item_price=300.00,
            size_group="20-24",
            item_type="kids",
        )
        return draft


class AdminAbandonedDraftListTests(AbandonedDraftTestBase):
    def test_lists_agent_draft_with_derived_expiry(self):
        draft = self.make_draft(created_by=self.agent_user, with_item=True)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.drafts_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.data["results"]
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]["id"], draft.id)

        draft.refresh_from_db()
        expected = (draft.created_at + timedelta(minutes=30)).isoformat()
        self.assertEqual(results[0]["expires_at"], expected)
        self.assertEqual(results[0]["status"], "DRAFT")

    def test_excludes_admin_created_drafts(self):
        agent_draft = self.make_draft(
            created_by=self.agent_user, agent=self.agent, with_item=True
        )
        self.make_draft(
            created_by=self.admin_user, agent=self.agent, with_item=True
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.drafts_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        ids = [r["id"] for r in response.data["results"]]
        self.assertEqual(ids, [agent_draft.id])

    def test_excludes_empty_drafts(self):
        draft_with_item = self.make_draft(
            created_by=self.agent_user, with_item=True
        )
        self.make_draft(created_by=self.agent_user, with_item=False)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.drafts_url)

        ids = [r["id"] for r in response.data["results"]]
        self.assertEqual(ids, [draft_with_item.id])

    def test_excludes_draft_whose_items_were_all_removed(self):
        """Deliberate caveat: an emptied-out draft is treated as empty."""
        emptied = self.make_draft(created_by=self.agent_user, with_item=True)
        emptied.items.all().delete()
        self.make_draft(created_by=self.agent_user, with_item=True)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.drafts_url)

        ids = [r["id"] for r in response.data["results"]]
        self.assertNotIn(emptied.id, ids)
        self.assertEqual(len(ids), 1)

    def test_excludes_drafts_older_than_thirty_minutes(self):
        fresh = self.make_draft(created_by=self.agent_user, with_item=True)
        self.make_draft(
            created_by=self.agent_user,
            with_item=True,
            age=timedelta(minutes=31),
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.drafts_url)

        ids = [r["id"] for r in response.data["results"]]
        self.assertEqual(ids, [fresh.id])

    def test_orders_oldest_first(self):
        urgent = self.make_draft(
            created_by=self.agent_user,
            with_item=True,
            age=timedelta(minutes=10),
        )
        later = self.make_draft(
            created_by=self.agent_user, with_item=True, age=timedelta(minutes=1)
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.drafts_url)

        ids = [r["id"] for r in response.data["results"]]
        self.assertEqual(ids, [urgent.id, later.id])

    def test_business_scoped(self):
        gents_draft = self.make_draft(
            created_by=self.agent_user, with_item=True
        )
        kids_draft = self.make_kids_draft()
        kids_admin = User.objects.create_user(
            username="admin2",
            email="admin2@test.com",
            password="pass1234",
            role="ADMIN",
            business="kids",
            brand=self.brand,
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        gents_ids = [
            r["id"] for r in self.client.get(self.drafts_url).data["results"]
        ]

        self.client.credentials(**get_auth_header(kids_admin))
        kids_ids = [
            r["id"] for r in self.client.get(self.drafts_url).data["results"]
        ]

        self.assertEqual(gents_ids, [gents_draft.id])
        self.assertEqual(kids_ids, [kids_draft.id])

    def test_browsing_does_not_sweep_stale_drafts(self):
        stale = self.make_draft(
            created_by=None,
            agent=self.agent,
            with_item=True,
            age=timedelta(minutes=35),
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.get(self.drafts_url)

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["results"], [])
        self.assertTrue(Order.objects.filter(id=stale.id).exists())

    def test_agent_forbidden(self):
        self.make_draft(created_by=self.agent_user, with_item=True)

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.get(self.drafts_url)

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class AdminDraftAcceptTests(AbandonedDraftTestBase):
    def test_accept_places_order_and_deducts_stock(self):
        self.admin_user.set_pin("1234")
        self.admin_user.save()
        draft = self.make_draft(created_by=self.agent_user, with_item=True)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=10
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.accept_url(draft.id), {"pin": "1234"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["message"], "Order placed successfully")
        self.assertEqual(response.data["order_id"], draft.id)

        draft.refresh_from_db()
        self.assertEqual(draft.status, "PENDING")
        size = ItemVariantSize.objects.get(
            item_variant=self.variant, size="M,L,XL"
        )
        # make_order_item() defaults to quantity=5
        self.assertEqual(size.stock, 5)

    def test_accept_out_of_stock_returns_place_order_400(self):
        self.admin_user.set_pin("1234")
        self.admin_user.save()
        draft = self.make_draft(created_by=self.agent_user, with_item=True)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=2
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.accept_url(draft.id), {"pin": "1234"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("out_of_stock_items", response.data)
        self.assertEqual(len(response.data["out_of_stock_items"]), 1)
        self.assertEqual(
            response.data["out_of_stock_items"][0]["available"], 2
        )

        draft.refresh_from_db()
        self.assertEqual(draft.status, "DRAFT")
        size = ItemVariantSize.objects.get(
            item_variant=self.variant, size="M,L,XL"
        )
        self.assertEqual(size.stock, 2)

    def test_accept_admin_own_draft_forbidden(self):
        own = self.make_draft(
            created_by=self.admin_user, agent=self.agent, with_item=True
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.accept_url(own.id), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        own.refresh_from_db()
        self.assertEqual(own.status, "DRAFT")

    def test_accept_non_draft_rejected(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.accept_url(self.order.id), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["error"], "Only DRAFT orders can be placed"
        )

    def test_accept_expired_draft_rejected(self):
        draft = self.make_draft(
            created_by=self.agent_user,
            with_item=True,
            age=timedelta(minutes=31),
        )

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.accept_url(draft.id), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error"], "This draft has expired")
        draft.refresh_from_db()
        self.assertEqual(draft.status, "DRAFT")

    def test_accept_outside_business_scope_forbidden(self):
        kids_draft = self.make_kids_draft()

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.accept_url(kids_draft.id), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.data["error"], "This order is outside your business type"
        )
        kids_draft.refresh_from_db()
        self.assertEqual(kids_draft.status, "DRAFT")

    def test_accept_empty_draft_rejected(self):
        """An admin without a business scope reaches the empty check.

        (A business-scoped admin fails the scope check first, because an
        order with no items cannot match any item type.)
        """
        unscoped_admin = User.objects.create_user(
            username="admin3",
            email="admin3@test.com",
            password="pass1234",
            role="ADMIN", brand=self.brand,
        )
        draft = self.make_draft(created_by=self.agent_user, with_item=False)

        self.client.credentials(**get_auth_header(unscoped_admin))
        response = self.client.post(
            self.accept_url(draft.id), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["error"], "Cannot place an empty order"
        )
        draft.refresh_from_db()
        self.assertEqual(draft.status, "DRAFT")

    def test_accept_notifies_agent(self):
        self.admin_user.set_pin("1234")
        self.admin_user.save()
        draft = self.make_draft(created_by=self.agent_user, with_item=True)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=10
        )
        web, fcm = self._capture_queued()

        self.client.credentials(**get_auth_header(self.admin_user))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.accept_url(draft.id), {"pin": "1234"}, format="json"
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        web_calls = self._titles(web, "Order Placed")
        fcm_calls = self._titles(fcm, "Order Placed")
        self.assertTrue(web_calls)
        self.assertTrue(fcm_calls)

        call = web_calls[0]
        self.assertEqual(call.kwargs["args"][0], self.agent_user.id)
        body = call.kwargs["args"][2]
        self.assertIn("ABC Fashions", body)
        self.assertIn(f"#{draft.id}", body)
        self.assertIn("accepted by admin", body)
        self.assertEqual(
            call.kwargs["kwargs"]["data"]["order_id"], str(draft.id)
        )

    def test_accept_agent_forbidden(self):
        draft = self.make_draft(created_by=self.agent_user, with_item=True)

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(
            self.accept_url(draft.id), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_accept_unknown_order_404(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.accept_url(999999), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class AdminDraftRejectTests(AbandonedDraftTestBase):
    def test_reject_without_pin_forbidden(self):
        draft = self.make_draft(created_by=self.agent_user, with_item=True)

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.reject_url(draft.id), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.data["error"], "PIN is required to delete."
        )
        self.assertTrue(Order.objects.filter(id=draft.id).exists())

    def test_reject_with_wrong_pin_forbidden(self):
        draft = self.make_draft(created_by=self.agent_user, with_item=True)
        self.admin_user.set_pin("1234")
        self.admin_user.save()

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.reject_url(draft.id), {"pin": "9999"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(response.data["error"], "Incorrect PIN.")
        self.assertTrue(Order.objects.filter(id=draft.id).exists())

    def test_reject_with_pin_deletes_without_stock_movement(self):
        draft = self.make_draft(created_by=self.agent_user, with_item=True)
        ItemVariantSize.objects.create(
            item_variant=self.variant, size="M,L,XL", stock=10
        )
        self.admin_user.set_pin("1234")
        self.admin_user.save()

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.reject_url(draft.id), {"pin": "1234"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data, {"message": "Draft rejected", "order_id": draft.id}
        )
        self.assertFalse(Order.objects.filter(id=draft.id).exists())
        self.assertFalse(OrderItem.objects.filter(order_id=draft.id).exists())
        size = ItemVariantSize.objects.get(
            item_variant=self.variant, size="M,L,XL"
        )
        self.assertEqual(size.stock, 10)

    def test_reject_superuser_skips_pin(self):
        draft = self.make_draft(created_by=self.agent_user, with_item=True)
        root = User.objects.create_superuser(
            username="root2", email="root2@test.com", password="pass1234"
        )

        self.client.credentials(**get_auth_header(root))
        response = self.client.post(
            self.reject_url(draft.id), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(Order.objects.filter(id=draft.id).exists())

    def test_reject_notifies_agent(self):
        draft = self.make_draft(created_by=self.agent_user, with_item=True)
        self.admin_user.set_pin("1234")
        self.admin_user.save()
        web, fcm = self._capture_queued()

        self.client.credentials(**get_auth_header(self.admin_user))
        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(
                self.reject_url(draft.id), {"pin": "1234"}, format="json"
            )
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        web_calls = self._titles(web, "Draft Discarded")
        fcm_calls = self._titles(fcm, "Draft Discarded")
        self.assertTrue(web_calls)
        self.assertTrue(fcm_calls)

        call = web_calls[0]
        self.assertEqual(call.kwargs["args"][0], self.agent_user.id)
        body = call.kwargs["args"][2]
        self.assertIn("ABC Fashions", body)
        self.assertIn(f"#{draft.id}", body)
        self.assertIn("discarded", body)
        self.assertEqual(
            call.kwargs["kwargs"]["data"]["order_id"], str(draft.id)
        )

    def test_reject_admin_own_draft_forbidden(self):
        own = self.make_draft(
            created_by=self.admin_user, agent=self.agent, with_item=True
        )
        self.admin_user.set_pin("1234")
        self.admin_user.save()

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.reject_url(own.id), {"pin": "1234"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Order.objects.filter(id=own.id).exists())

    def test_reject_non_draft_rejected(self):
        self.admin_user.set_pin("1234")
        self.admin_user.save()

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.reject_url(self.order.id), {"pin": "1234"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(
            response.data["error"], "Only DRAFT orders can be rejected"
        )
        self.assertTrue(Order.objects.filter(id=self.order.id).exists())

    def test_reject_expired_draft_rejected(self):
        draft = self.make_draft(
            created_by=self.agent_user,
            with_item=True,
            age=timedelta(minutes=31),
        )
        self.admin_user.set_pin("1234")
        self.admin_user.save()

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.reject_url(draft.id), {"pin": "1234"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertEqual(response.data["error"], "This draft has expired")
        self.assertTrue(Order.objects.filter(id=draft.id).exists())

    def test_reject_outside_business_scope_forbidden(self):
        kids_draft = self.make_kids_draft()
        self.admin_user.set_pin("1234")
        self.admin_user.save()

        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.reject_url(kids_draft.id), {"pin": "1234"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertEqual(
            response.data["error"], "This order is outside your business type"
        )
        self.assertTrue(Order.objects.filter(id=kids_draft.id).exists())

    def test_reject_agent_forbidden(self):
        draft = self.make_draft(created_by=self.agent_user, with_item=True)

        self.client.credentials(**get_auth_header(self.agent_user))
        response = self.client.post(
            self.reject_url(draft.id), {"pin": "1234"}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)
        self.assertTrue(Order.objects.filter(id=draft.id).exists())

    def test_reject_unknown_order_404(self):
        self.client.credentials(**get_auth_header(self.admin_user))
        response = self.client.post(
            self.reject_url(999999), {}, format="json"
        )

        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class PieceCountTests(UnpackedOrderItemsTestBase):
    def test_kids_32_38_has_four_pieces_per_set(self):
        self.assertEqual(get_piece_count("32-38", "kids"), 4)

    def test_existing_size_ranges_keep_their_piece_counts(self):
        self.assertEqual(get_piece_count("32-36", "kids"), 3)
        self.assertEqual(get_piece_count("38", "kids"), 1)
        self.assertEqual(get_piece_count("20-38", "kids"), 10)
        self.assertEqual(get_piece_count("M,L,XL", "gents"), 3)
        self.assertEqual(get_piece_count("S,M,L,XL,XXL", "gents"), 5)

    def test_order_totals_multiply_sets_by_pieces_per_set(self):
        OrderItem.objects.create(
            order=self.order,
            item=self.item,
            variant=self.variant,
            quantity=2,
            packed_quantity=0,
            item_name="Kids Set",
            item_price=300.00,
            size_group="32-38",
            item_type="kids",
        )

        data = OrderSerializer(self.order).data

        self.assertEqual(data["items"][0]["piece_count"], 4)
        self.assertEqual(data["total_pieces"], 8)
