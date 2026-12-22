import uuid
from datetime import timedelta
from functools import partial
from io import BytesIO

from django.conf import settings
from django.core.files.base import ContentFile
from django.db import transaction
from django.utils import timezone
from PIL import Image
from rest_framework import serializers

from apps.items.media import delete_storage_file, variant_media_url
from apps.business.models import Brand
from apps.business.subscriptions import require_capacity
from apps.orders.utils import SIZE_MAPPING

from .models import Item, ItemCategory, ItemType, ItemVariant, ItemVariantSize, SizeRange
from .services import touch_catalog
from .size_charts import item_ranges, stock_new_variant, variant_ranges
from apps.accounts.permissions import admin_business

KIDS_SIZES = set()
for sizes in SIZE_MAPPING.get("kids", {}).values():
    KIDS_SIZES.update(sizes)
KIDS_SIZES = list(KIDS_SIZES)

GENTS_SIZES = set()
for sizes in SIZE_MAPPING.get("gents", {}).values():
    GENTS_SIZES.update(sizes)
GENTS_SIZES = list(GENTS_SIZES)


class ItemVariantSizeSerializer(serializers.ModelSerializer):
    class Meta:
        model = ItemVariantSize
        fields = ["id", "size", "stock"]


class ItemVariantSerializer(serializers.ModelSerializer):
    sizes = ItemVariantSizeSerializer(many=True, read_only=True)

    class Meta:
        model = ItemVariant
        fields = ["id", "qr_code", "image", "sizes", "display_order"]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        request = self.context.get("request")
        if instance.item.item_type_id:
            data.pop("sizes", None)
            data.update(variant_ranges(instance))
        if data.get("image") and request:
            data["image"] = variant_media_url(request, data["image"])
        return data

    def create(self, validated_data):
        sizes_data = validated_data.pop("sizes", [])
        variant = ItemVariant.objects.create(**validated_data)
        for size_data in sizes_data:
            ItemVariantSize.objects.create(item_variant=variant, **size_data)

        if variant.item_id:
            touch_catalog(variant.item)
        return variant

    def update(self, instance, validated_data):
        old_image = instance.image.name if instance.image else ""
        old_storage = instance.image.storage if instance.image else None
        for attr, value in validated_data.items():
            setattr(instance, attr, value)
        instance.save()

        new_image = instance.image.name if instance.image else ""
        if old_image and old_image != new_image and old_storage is not None:
            delete_storage_file(old_storage, old_image)

        if instance.item_id:
            touch_catalog(instance.item)
        return instance


class ItemSerializer(serializers.ModelSerializer):
    variants = ItemVariantSerializer(many=True, read_only=True)
    brand_id = serializers.IntegerField(source="brand.id", read_only=True)
    brand_name = serializers.CharField(source="brand.name", read_only=True)
    purge_on = serializers.SerializerMethodField()
    days_until_purge = serializers.SerializerMethodField()
    item_type_id = serializers.IntegerField(read_only=True, allow_null=True)
    size_chart_name = serializers.CharField(source="item_type.name", read_only=True, allow_null=True)

    class Meta:
        model = Item
        fields = [
            "id",
            "name",
            "type",
            "price",
            "description",
            "item_type_id",
            "size_chart_name",
            "category",
            "fabric",
            "brand_id",
            "brand_name",
            "variants",
            "out_of_stock_since",
            "purge_on",
            "days_until_purge",
        ]

    def to_representation(self, instance):
        data = super().to_representation(instance)
        if instance.item_type_id:
            data.update(item_ranges(data["variants"]))
        return data

    def _purge_date(self, obj):
        if not obj.out_of_stock_since:
            return None
        total = settings.ARCHIVE_AFTER_DAYS + settings.ARCHIVED_ITEM_RETENTION_DAYS
        return timezone.localdate(obj.out_of_stock_since + timedelta(days=total))

    def get_purge_on(self, obj):
        purge = self._purge_date(obj)
        return purge.isoformat() if purge else None

    def get_days_until_purge(self, obj):
        purge = self._purge_date(obj)
        if purge is None:
            return None
        return max((purge - timezone.localdate()).days, 0)


class ItemVariantSizeRequestSerializer(serializers.Serializer):
    size = serializers.CharField(required=False, max_length=60)
    stock = serializers.IntegerField(required=False, default=0, min_value=0)
    size_range_id = serializers.IntegerField(required=False, min_value=1)
    quantity = serializers.IntegerField(required=False, min_value=0)


class ItemVariantRequestSerializer(serializers.Serializer):
    id = serializers.IntegerField(required=False)
    image = serializers.FileField(required=False)
    remove_image = serializers.BooleanField(required=False, default=False)  # ← new
    sizes = ItemVariantSizeRequestSerializer(many=True, required=False)
    display_order = serializers.CharField(
        max_length=100, required=False, allow_null=True, allow_blank=True
    )


class CreateItemSerializer(serializers.Serializer):
    name = serializers.CharField(max_length=100)
    description = serializers.CharField(required=False, allow_blank=True, default="")
    category = serializers.CharField(max_length=100, required=False, allow_blank=True)
    fabric = serializers.CharField(max_length=150, required=False, allow_blank=True)
    price = serializers.DecimalField(max_digits=10, decimal_places=2)
    type = serializers.CharField(max_length=60, required=False)
    item_type_id = serializers.IntegerField(required=False, min_value=1)
    brand_id = serializers.IntegerField(required=False)
    variants = ItemVariantRequestSerializer(many=True)

    def to_representation(self, instance):
        return ItemSerializer(instance, context=self.context).data

    def validate(self, data):
        request_user = self.context["request"].user
        if request_user.is_superuser:
            brand_id = data.get("brand_id", getattr(self.instance, "brand_id", None))
        else:
            brand_id = request_user.brand_id
        category = data.get("category")
        selected_category = None
        same_assignment = self.instance and self.instance.brand_id == brand_id and self.instance.category == category
        if category and not same_assignment:
            if brand_id:
                selected_category = ItemCategory.objects.filter(brand_id=brand_id, name=category).first()
            if selected_category is None:
                raise serializers.ValidationError({"category": "Select a category from this company."})
        if self.instance and data.keys() == {"category"}:
            return data
        configured_id = data.get("item_type_id") or getattr(self.instance, "item_type_id", None)
        if self.instance is None and configured_id is None and selected_category:
            configured_id = selected_category.size_chart_id
        item_type = data.get("type") or getattr(self.instance, "type", None)
        variants = data.get("variants") or ()
        if configured_id:
            configured = ItemType.objects.filter(pk=configured_id, brand_id=brand_id, is_active=True).first()
            if configured is None:
                raise serializers.ValidationError({"item_type_id": "Size chart is unavailable."})
            business = admin_business(request_user)
            if business and configured.code != business:
                raise serializers.ValidationError({"item_type_id": "Size chart is outside your catalogue scope."})
            if self.instance and self.instance.item_type_id != configured.pk:
                raise serializers.ValidationError({"item_type_id": "An existing product's size chart cannot be changed here."})
            data["item_type_id"] = configured.pk
            data["type"] = configured.code
            selected_ranges = set()
            for variant in variants:
                entries = variant.get("sizes") or ()
                if variant.get("id") and entries:
                    raise serializers.ValidationError({"sizes": "Use stock adjustments for existing variants."})
                if any("size_range_id" not in entry or "quantity" not in entry for entry in entries):
                    raise serializers.ValidationError({"sizes": "Supply a size range ID and quantity."})
                ids = [entry["size_range_id"] for entry in entries]
                if len(ids) != len(set(ids)):
                    raise serializers.ValidationError({"sizes": "Enter each range once per variant."})
                selected_ranges.update(ids)
            if selected_ranges and SizeRange.objects.filter(
                pk__in=selected_ranges, item_type=configured, use=SizeRange.Use.ITEM, is_active=True,
            ).count() != len(selected_ranges):
                raise serializers.ValidationError({"sizes": "Select current item ranges from this size chart."})
            return data
        if self.instance is None:
            raise serializers.ValidationError({"item_type_id": "Select a size chart before creating the product."})
        if item_type not in dict(Item.TYPE_CHOICES):
            raise serializers.ValidationError({"type": "Select a configured item type."})

        for variant in variants:
            for size_data in variant.get("sizes", []):
                size = size_data.get("size")
                if not size:
                    raise serializers.ValidationError(
                        "Size is required for each variant size"
                    )

                if item_type == "kids" and size not in KIDS_SIZES:
                    raise serializers.ValidationError(
                        f"'{size}' is not a valid size for kids items"
                    )
                if item_type == "gents" and size not in GENTS_SIZES:
                    raise serializers.ValidationError(
                        f"'{size}' is not a valid size for gents items"
                    )

        return data

    @transaction.atomic
    def create(self, validated_data):
        variants_data = validated_data.pop("variants", [])
        brand_id = validated_data.pop("brand_id", None)

        request_user = self.context["request"].user

        if request_user.is_superuser:
            if not brand_id:
                raise serializers.ValidationError("brand_id is required for superuser")

            try:
                brand = Brand.objects.get(id=brand_id)
            except Brand.DoesNotExist:
                raise serializers.ValidationError("Invalid brand_id")
        else:
            if not hasattr(request_user, "brand") or not request_user.brand:
                raise serializers.ValidationError(
                    "User has no brand assigned, please contact your superuser."
                )

            brand = request_user.brand

        require_capacity(brand.pk, "items")
        chart_id = validated_data.get("item_type_id")
        if chart_id is not None and not ItemType.objects.select_for_update().filter(
            pk=chart_id, brand=brand, is_active=True,
        ).exists():
            raise serializers.ValidationError({"item_type_id": "Size chart is unavailable."})
        item = Item.objects.create(
            name=validated_data["name"],
            description=validated_data.get("description", ""),
            category=validated_data.get("category", ""),
            fabric=validated_data.get("fabric", ""),
            price=validated_data["price"],
            type=validated_data["type"],
            item_type_id=chart_id,
            brand=brand,
        )

        for variant_data in variants_data:
            self._create_variant(item, variant_data)

        return item

    def _create_variant(self, item, variant_data):
        image_file = variant_data.pop("image", None)
        variant_data.pop("remove_image", None)  # ← ignore on create
        display_order = variant_data.pop("display_order", None) or None
        variant = ItemVariant.objects.create(
            item=item, qr_code=uuid.uuid4(), display_order=display_order
        )

        if image_file:
            self._save_variant_image(variant, image_file)

        if item.item_type_id:
            stock_new_variant(variant, variant_data.get("sizes", []))
            return variant

        for size_data in variant_data.get("sizes", []):
            ItemVariantSize.objects.create(
                item_variant=variant,
                size=size_data["size"],
                stock=size_data.get("stock", 0),
            )

        return variant

    def _save_variant_image(self, variant, image_file):
        if not image_file:
            return

        img = Image.open(image_file)
        has_transparency = img.mode in ("RGBA", "P", "LA")

        if has_transparency:
            img = img.convert("RGBA")
            img.thumbnail((1024, 1024))
            buffer = BytesIO()
            img.save(buffer, format="PNG", optimize=True)
            ext = "png"
        else:
            img = img.convert("RGB")
            img.thumbnail((1024, 1024))
            buffer = BytesIO()
            img.save(buffer, format="JPEG", quality=80)
            ext = "jpg"

        file_name = f"{uuid.uuid4().hex}.{ext}"

        if variant.image:
            transaction.on_commit(partial(variant.image.storage.delete, variant.image.name), robust=True)

        variant.image.save(file_name, ContentFile(buffer.getvalue()), save=True)

    @transaction.atomic
    def update(self, instance, validated_data):
        if validated_data.keys() == {"category"}:
            instance.category = validated_data["category"]
            instance.catalog_updated_at = timezone.now()
            instance.save(update_fields=["category", "catalog_updated_at"])
            return instance
        variants_data = validated_data.pop("variants", None)
        request_user = self.context["request"].user
        brand_id = self.initial_data.get("brand_id")

        if request_user.is_superuser:
            if brand_id:
                from apps.business.models import (
                    Brand,  # ← fixed import (was apps.brands)
                )

                instance.brand = Brand.objects.get(id=brand_id)
        else:
            if hasattr(request_user, "brand") and request_user.brand:
                instance.brand = request_user.brand

        instance.name = validated_data.get("name", instance.name)
        instance.description = validated_data.get("description", instance.description)
        instance.category = validated_data.get("category", instance.category)
        instance.fabric = validated_data.get("fabric", instance.fabric)
        instance.price = validated_data.get("price", instance.price)
        instance.type = validated_data.get("type", instance.type)
        instance.item_type_id = validated_data.get("item_type_id", instance.item_type_id)
        instance.save()

        if variants_data is None:
            touch_catalog(instance)
            return instance

        existing_variants = {v.id: v for v in instance.variants.all()}

        for variant_data in variants_data:
            variant_id = variant_data.get("id")
            remove_image = variant_data.get("remove_image", False)

            if variant_id and variant_id in existing_variants:
                variant = existing_variants.pop(variant_id)  # ← pop so it's not deleted

                if "display_order" in variant_data:
                    variant.display_order = variant_data.get("display_order") or None

                # Handle image removal
                if remove_image and variant.image:
                    transaction.on_commit(partial(variant.image.storage.delete, variant.image.name), robust=True)
                    variant.image = None
                    variant.save()

                # Handle new image upload
                image_file = variant_data.get("image")
                if image_file:
                    self._save_variant_image(variant, image_file)
                variant.save()
                if not instance.item_type_id and "sizes" in variant_data:
                    self._update_sizes(variant, variant_data["sizes"])

            else:
                # No id → brand new variant being added from the edit page
                self._create_variant(instance, dict(variant_data))

        # Delete variants that were removed on the frontend
        for variant in existing_variants.values():
            if instance.item_type_id and (variant.sizes.exists() or variant.orderitem_set.exists()):
                raise serializers.ValidationError({"variants": "A variant with inventory or order history cannot be removed."})
            variant.delete()

        touch_catalog(instance)

        return instance

    def _update_sizes(self, variant, sizes_data):
        existing_sizes = {s.size: s for s in variant.sizes.all()}

        for size_data in sizes_data:
            size_name = size_data["size"]

            if size_name in existing_sizes:
                existing = existing_sizes[size_name]
                new_stock = size_data.get("stock", existing.stock)
                if existing.stock != new_stock:
                    existing.stock = new_stock
                    existing.stock_updated_at = timezone.now()
                    existing.save()
                del existing_sizes[size_name]
            else:
                ItemVariantSize.objects.create(
                    item_variant=variant,
                    size=size_name,
                    stock=size_data.get("stock", 0),
                    stock_updated_at=timezone.now(),
                )

        for size in existing_sizes.values():
            size.delete()


UpdateItemSerializer = CreateItemSerializer


class ItemCategorySerializer(serializers.ModelSerializer):
    size_chart_id = serializers.PrimaryKeyRelatedField(
        source="size_chart", queryset=ItemType.objects.none(), required=False, allow_null=True,
        error_messages={"does_not_exist": "Select an active size chart from this company."},
    )
    size_chart_name = serializers.CharField(source="size_chart.name", read_only=True, allow_null=True)

    class Meta:
        model = ItemCategory
        fields = ["id", "name", "size_chart_id", "size_chart_name"]

    def get_fields(self):
        fields = super().get_fields()
        request = self.context.get("request")
        brand_id = getattr(getattr(request, "user", None), "brand_id", None)
        if brand_id:
            fields["size_chart_id"].queryset = ItemType.objects.filter(brand_id=brand_id, is_active=True)
        return fields


class CustomerRequirementSerializer(serializers.Serializer):
    customer_name = serializers.CharField(source="order.customer.name")
    variant_display_order = serializers.CharField(
        source="variant.display_order", default=""
    )
    quantity = serializers.IntegerField()
    size_group = serializers.CharField()
    variant_image = serializers.SerializerMethodField()

    def get_variant_image(self, obj):
        request = self.context.get("request")
        image = obj.variant_image
        if not image and obj.variant and obj.variant.image:
            image = obj.variant.image.name
        if not image:
            return image
        return variant_media_url(request, image)
