import os
import tempfile
from io import StringIO
from unittest import mock
from urllib.parse import quote

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage, Storage
from django.core.management import call_command, CommandError
from django.test import RequestFactory, TestCase, override_settings

from apps.business.models import Brand
from apps.customers.models import Customer
from apps.items.media import variant_media_url
from apps.items.models import Item, ItemVariant
from apps.orders.models import Order, OrderItem
from apps.orders.serializers import AddOrderItemSerializer, OrderItemSerializer


class FakeS3Storage(Storage):
    """Storage stub that behaves like S3: no .path(), signed-looking URLs."""

    def __init__(self, location=None, **kwargs):
        self.location = location
        self._fs = FileSystemStorage(location=location, base_url="/media/")

    def _open(self, name, mode="rb"):
        return self._fs.open(name, mode)

    def _save(self, name, content):
        return self._fs._save(name, content)

    def delete(self, name):
        return self._fs.delete(name)

    def exists(self, name):
        return self._fs.exists(name)

    def listdir(self, path):
        return self._fs.listdir(path)

    def size(self, name):
        return self._fs.size(name)

    def get_modified_time(self, name):
        return self._fs.get_modified_time(name)

    def url(self, name):
        return (
            f"https://myproject-media.t3.storage.dev/{quote(name)}"
            "?X-Amz-Algorithm=AWS4-HMAC-SHA256"
            f"&X-Amz-Credential=tid_{'b' * 40}%2F20261222%2Fauto%2Fs3%2Faws4_request"
            "&X-Amz-Date=20261222T000000Z&X-Amz-Expires=3600&X-Amz-SignedHeaders=host"
            f"&X-Amz-Signature={'a' * 64}"
        )


class S3MediaIntegrationTests(TestCase):
    def setUp(self):
        self.tempdir = tempfile.mkdtemp(prefix="s3-media-test-")
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tempdir, True))
        self.storage_override = override_settings(
            STORAGES={
                **settings.STORAGES,
                "default": {
                    "BACKEND": "apps.items.test_media_storage.FakeS3Storage",
                    "OPTIONS": {"location": self.tempdir},
                },
            },
            MEDIA_ROOT=os.path.join(self.tempdir, "local-media"),
        )
        self.storage_override.enable()
        self.addCleanup(self.storage_override.disable)
        self.factory = RequestFactory()
        self.brand = Brand.objects.create(
            name="S3 Brand", phone="1234567890", email="s3@example.com",
            address_line1="Address",
        )
        self.item = Item.objects.create(
            name="S3 Shirt", price=100, type="gents", brand=self.brand
        )
        self.variant = ItemVariant.objects.create(item=self.item)
        self.variant.image.save("example.jpg", ContentFile(b"example-image"), save=True)
        self.key = self.variant.image.name

    def test_variant_media_url_uses_signed_storage_url_and_protects_range_brands(self):
        request = self.factory.get("/api/items/")
        url = variant_media_url(request, self.variant.image.name)
        self.assertTrue(url.startswith("https://myproject-media.t3.storage.dev/"))
        self.assertGreater(len(url), 200)

        Brand.objects.filter(pk=self.brand.pk).update(range_protocol_required=True)
        protected = variant_media_url(request, self.variant.image.name)
        self.assertIn(f"/media/{self.key}", protected)
        self.assertIn("access=", protected)
        # A signed storage URL must still be converted to the protected backend URL.
        protected_from_url = variant_media_url(request, self.variant.image.url)
        self.assertIn(f"/media/{self.key}", protected_from_url)
        self.assertIn("access=", protected_from_url)

        self.assertEqual(self.client.get(f"/media/{self.key}").status_code, 404)
        query = protected.split("?", 1)[1]
        response = self.client.get(f"/media/{self.key}?{query}")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"example-image")

    def test_order_snapshot_stores_stable_key_and_resigns_on_read(self):
        request = self.factory.post("/api/orders/")
        serializer = AddOrderItemSerializer(
            data={"qr_code": str(self.variant.qr_code), "quantity": 1},
            context={"request": type("R", (), {
                "user": type("U", (), {"brand_id": self.brand.pk})(),
            })()},
        )
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["variant_image"], self.key)
        self.assertLess(len(serializer.validated_data["variant_image"]), 200)

        customer = Customer.objects.create(name="S3 Customer", contact="9999999999")
        order = Order.objects.create(customer=customer, status="DRAFT")
        line = OrderItem.objects.create(
            order=order, item=self.item, variant=self.variant,
            item_name="S3 Shirt", item_price=100, quantity=1,
            variant_image=serializer.validated_data["variant_image"],
        )
        self.assertEqual(len(line.variant_image), len(self.key))

        serialized = OrderItemSerializer(line, context={"request": request}).data
        self.assertTrue(
            serialized["variant_image"].startswith("https://myproject-media.t3.storage.dev/")
        )
        self.assertEqual(serialized["variant_image_display"], serialized["variant_image"])

        legacy = OrderItem.objects.create(
            order=order, item=self.item, variant=self.variant,
            item_name="Legacy", item_price=100, quantity=1,
            variant_image=(
                f"https://myproject-media.t3.storage.dev/{self.key}"
                "?X-Amz-Signature=old-expired-signature"
            ),
        )
        legacy_serialized = OrderItemSerializer(
            legacy, context={"request": request}
        ).data
        self.assertNotIn("old-expired-signature", legacy_serialized["variant_image"])
        self.assertIn(self.key, legacy_serialized["variant_image"])

    def test_deleting_variant_removes_object_without_local_path(self):
        storage = self.variant.image.storage
        self.assertTrue(storage.exists(self.key))
        with self.captureOnCommitCallbacks(execute=True):
            self.variant.delete()
        self.assertFalse(storage.exists(self.key))
        self.assertFalse(ItemVariant.objects.filter(pk=self.variant.pk).exists())

    def test_cleanup_command_works_with_storage_backend(self):
        orphan = self.variant.image.storage.save(
            "items/999/orphan.jpg", ContentFile(b"orphan")
        )
        out = StringIO()
        call_command("cleanup_orphaned_media", dry_run=True, stdout=out)
        storage = self.variant.image.storage
        self.assertTrue(storage.exists(orphan))
        self.assertIn("WOULD DELETE", out.getvalue())

        call_command("cleanup_orphaned_media", stdout=StringIO())
        self.assertFalse(storage.exists(orphan))
        self.assertTrue(storage.exists(self.key))

    def test_copy_media_to_s3_uploads_local_files_without_overwriting(self):
        local_path = os.path.join(settings.MEDIA_ROOT, "items", "1")
        os.makedirs(local_path, exist_ok=True)
        with open(os.path.join(local_path, "legacy.jpg"), "wb") as fh:
            fh.write(b"legacy-image")

        storage = self.variant.image.storage
        call_command("copy_media_to_s3", stdout=StringIO())
        self.assertTrue(storage.exists("items/1/legacy.jpg"))

        with open(os.path.join(local_path, "legacy.jpg"), "wb") as fh:
            fh.write(b"changed")
        out = StringIO()
        call_command("copy_media_to_s3", stdout=out)
        self.assertIn("SKIP", out.getvalue())
        with storage.open("items/1/legacy.jpg", "rb") as stored:
            self.assertEqual(stored.read(), b"legacy-image")

        call_command("copy_media_to_s3", "--overwrite", stdout=StringIO())
        with storage.open("items/1/legacy.jpg", "rb") as stored:
            self.assertEqual(stored.read(), b"changed")

    def test_copy_media_to_s3_reports_bucket_access_error(self):
        os.makedirs(settings.MEDIA_ROOT, exist_ok=True)

        class AccessDenied(Exception):
            response = {
                "Error": {"Code": "AccessDenied", "Message": "Access Denied"},
                "ResponseMetadata": {"HTTPStatusCode": 403},
            }

        def deny_listdir(*args):
            raise AccessDenied()

        with mock.patch.object(FakeS3Storage, "listdir", deny_listdir):
            with self.assertRaisesMessage(
                CommandError, "AccessDenied - Access Denied - HTTP 403"
            ):
                call_command("copy_media_to_s3", "--dry-run", stdout=StringIO())
