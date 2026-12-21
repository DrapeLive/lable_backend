import uuid

from django.db import models
from django.utils import timezone


class Item(models.Model):
    TYPE_CHOICES = [("kids", "Kids"), ("gents", "Gents")]

    name = models.CharField(max_length=100)

    description = models.TextField(blank=True)

    category = models.CharField(max_length=100, blank=True, db_default="")
    fabric = models.CharField(max_length=150, blank=True)

    price = models.DecimalField(max_digits=10, decimal_places=2)

    type = models.CharField(max_length=60, default="NONE")
    item_type = models.ForeignKey("ItemType", null=True, blank=True, on_delete=models.PROTECT)

    brand = models.ForeignKey(
        "business.Brand",
        related_name="items",
        on_delete=models.PROTECT,
        null=True,
        blank=True,
    )

    is_deleted = models.BooleanField(default=False)
    out_of_stock_since = models.DateTimeField(null=True, blank=True)
    catalog_updated_at = models.DateTimeField(
        default=timezone.now, db_index=True
    )

    def __str__(self):
        return self.name

    @property
    def size_chart_key(self):
        return f"size-chart:{self.item_type_id}" if self.item_type_id else ""


def item_variant_image_path(instance, filename):
    return f"items/{instance.item.id}/{filename}"


class ItemVariant(models.Model):
    item = models.ForeignKey(Item, related_name="variants", on_delete=models.CASCADE)
    display_order = models.CharField(max_length=100, blank=True, null=True)

    qr_code = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    image = models.ImageField(upload_to=item_variant_image_path, null=True, blank=True)

    def __str__(self):
        img_name = self.image.name.split("/")[-1] if self.image else "no image"
        return f"{self.item.name} - {img_name}"


class ItemVariantSize(models.Model):
    SIZE_CHOICES = [
        ("20-24", "20-24"),
        ("26-30", "26-30"),
        ("32-36", "32-36"),
        ("38", "38"),
        ("S", "S"),
        ("M,L,XL", "M,L,XL"),
        ("XXL", "XXL"),
    ]

    item_variant = models.ForeignKey(
        ItemVariant, related_name="sizes", on_delete=models.CASCADE
    )

    size = models.CharField(max_length=60)

    stock = models.PositiveIntegerField(default=0)

    stock_updated_at = models.DateTimeField(
        default=timezone.now, db_index=True
    )

    class Meta:
        unique_together = ["item_variant", "size"]

    def __str__(self):
        return f"{self.item_variant} - {self.size}"


class ItemCategory(models.Model):
    brand = models.ForeignKey("business.Brand", null=True, on_delete=models.PROTECT)
    name = models.CharField(max_length=100)
    size_chart = models.ForeignKey(
        "ItemType", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="categories",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["brand", "name"], name="tenant_item_category_name"),
        ]

    def __str__(self):
        return self.name


class ItemType(models.Model):
    brand = models.ForeignKey("business.Brand", on_delete=models.PROTECT, related_name="item_types")
    code = models.SlugField(max_length=60)
    name = models.CharField(max_length=100)
    sizes = models.JSONField(default=list)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["name", "pk"]
        constraints = [
            models.UniqueConstraint(fields=["brand", "code"], name="tenant_item_type_code"),
        ]


class SizeRange(models.Model):
    class Use(models.TextChoices):
        ITEM = "item", "Item creation"
        ORDER = "order", "Order creation"

    item_type = models.ForeignKey(ItemType, related_name="ranges", on_delete=models.PROTECT)
    use = models.CharField(max_length=5, choices=Use.choices)
    label = models.CharField(max_length=80)
    members = models.JSONField()
    position = models.PositiveIntegerField(default=0)
    is_active = models.BooleanField(default=True)

    class Meta:
        ordering = ["position", "pk"]
        constraints = [
            models.UniqueConstraint(
                fields=["item_type", "use", "label"], condition=models.Q(is_active=True),
                name="one_active_size_range_label",
            ),
        ]


class StockAdjustment(models.Model):
    variant = models.ForeignKey(ItemVariant, on_delete=models.CASCADE)
    operation = models.UUIDField()
    size_range = models.ForeignKey(SizeRange, on_delete=models.PROTECT)
    quantity = models.IntegerField()

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["variant", "operation"], name="unique_stock_adjustment"),
        ]
