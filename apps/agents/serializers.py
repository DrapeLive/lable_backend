from collections import defaultdict

from django.contrib.auth.hashers import make_password
from rest_framework import serializers

from apps.items.media import variant_media_url
from apps.accounts.models import User
from apps.accounts.permissions import admin_business
from apps.accounts.staff_access import can as staff_can
from apps.items.models import Item, ItemVariant
from apps.items.size_charts import variant_ranges

from .models import Agent, AgentItem


class VariantSizeRangeSerializer(serializers.Serializer):
    size_range = serializers.CharField()
    stock = serializers.IntegerField()


class VariantColorSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    image = serializers.CharField(allow_null=True)
    size_ranges = VariantSizeRangeSerializer(many=True, required=False)
    item_creation_sizes = serializers.ListField(required=False)
    order_creation_sizes = serializers.ListField(required=False)
    total_stock = serializers.IntegerField(required=False)
    qr_code = serializers.CharField(allow_null=True)
    created_at = serializers.CharField(allow_null=True)
    display_order = serializers.CharField(allow_null=True)


class AgentItemListSerializer(serializers.Serializer):
    id = serializers.IntegerField()
    name = serializers.CharField()
    type = serializers.CharField()
    size_chart_name = serializers.CharField(allow_null=True)
    price = serializers.DecimalField(max_digits=10, decimal_places=2)
    variants = VariantColorSerializer(many=True)

    @staticmethod
    def get_image_url(image_obj, request=None):
        if image_obj and request:
            return variant_media_url(request, image_obj.name)
        elif image_obj:
            return image_obj.url
        return None

    @classmethod
    def from_assigned_variants(cls, item, agent_items, request=None):
        variants_data = []
        for ai in agent_items:
            variant = ai.variant
            sizes = variant.sizes.all() if hasattr(variant, "sizes") else []
            variants_data.append(
                {
                    "id": variant.id,
                    "image": cls.get_image_url(variant.image, request),
                    "qr_code": str(variant.qr_code),
                    **(variant_ranges(variant) if item.item_type_id else {
                        "size_ranges": [{"size_range": s.size, "stock": s.stock} for s in sizes]
                    }),
                    "created_at": ai.created_at.isoformat(),
                    "display_order": variant.display_order,
                }
            )

        return cls(
            {
                "id": item.id,
                "name": item.name,
                "type": item.type,
                "size_chart_name": item.item_type.name if item.item_type_id else None,
                "price": item.price,
                "variants": variants_data,
            }
        ).data


class AgentItemSerializer(serializers.ModelSerializer):
    variant = VariantColorSerializer(read_only=True)
    variant_id = serializers.PrimaryKeyRelatedField(
        queryset=ItemVariant.objects.all(),
        source="variant",
        write_only=True,
    )

    class Meta:
        model = AgentItem
        fields = ("id", "variant", "variant_id", "created_at")


class AgentUserSerializer(serializers.ModelSerializer):
    firebase_managed = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ("id", "username", "email", "role", "display_name", "firebase_managed")

    def get_firebase_managed(self, user) -> bool:
        return bool(user.firebase_uid)


class InactiveAgentSerializer(serializers.ModelSerializer):
    user = AgentUserSerializer(read_only=True)

    class Meta:
        model = Agent
        fields = ("id", "user", "contact", "deactivated_at")


class AgentSerializer(serializers.ModelSerializer):
    user = AgentUserSerializer(read_only=True)
    username = serializers.CharField(write_only=True)
    password = serializers.CharField(write_only=True)
    email = serializers.EmailField(write_only=True)
    display_name = serializers.CharField(
        write_only=True, required=False, allow_blank=True
    )

    total_customers = serializers.SerializerMethodField()
    assigned_items = serializers.SerializerMethodField()

    class Meta:
        model = Agent
        fields = (
            "id",
            "username",
            "user",
            "email",
            "password",
            "contact",
            "total_customers",
            "assigned_items",
            "display_name",
        )

    def validate_username(self, value):
        instance = self.instance
        existing = User.objects.filter(username=value)
        if instance:
            existing = existing.exclude(id=instance.user.id)
        if existing.exists():
            raise serializers.ValidationError(f'Username "{value}" is already taken.')
        return value

    def validate_email(self, value):
        instance = self.instance
        existing = User.objects.filter(email=value)
        if instance:
            existing = existing.exclude(id=instance.user.id)
        if existing.exists():
            raise serializers.ValidationError(f'Email "{value}" is already taken.')
        return value

    def get_total_customers(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if (
            getattr(user, "role", None) == "SUB_ADMIN"
            and not staff_can(user, "customers", "view")
        ):
            return 0
        from apps.business.datasets import operating_context
        from apps.tally.customer_workflow import company_customers

        context = operating_context(obj.user.brand_id)
        return context.scope(company_customers(obj.user.brand_id)).filter(agent=obj).count()

    def get_assigned_items(self, obj):
        request = self.context.get("request")
        user = getattr(request, "user", None)
        if (
            getattr(user, "role", None) == "SUB_ADMIN"
            and not staff_can(user, "stock", "view")
        ):
            return []
        qs = (
            obj.assigned_items.select_related("variant__item__item_type")
            .prefetch_related("variant__sizes")
            .filter(variant__item__is_deleted=False, variant__item__brand_id=obj.user.brand_id)
            .order_by("-created_at")
        )
        business = admin_business(user)
        if business:
            qs = qs.filter(variant__item__type=business)
        item_groups = defaultdict(list)
        for ai in qs:
            item_groups[ai.variant.item_id].append(ai)

        result = []
        for item_id, agent_items in item_groups.items():
            item_obj = agent_items[0].variant.item
            result.append(
                AgentItemListSerializer.from_assigned_variants(
                    item_obj, agent_items, request
                )
            )
        return result

    def create(self, validated_data):
        display_name = validated_data.pop("display_name", "")
        brand = validated_data.pop("brand", None)
        user = User.objects.create(
            username=validated_data["username"],
            email=validated_data["email"],
            password=make_password(validated_data["password"]),
            role="AGENT",
            brand=brand,
            display_name=display_name,
        )
        agent = Agent.objects.create(user=user, contact=validated_data["contact"])
        return agent

    def update(self, instance, validated_data):
        user = instance.user
        if user.firebase_uid:
            messages = {}
            if validated_data.get("password"):
                messages["password"] = "Send a password reset link for this account."
            if "email" in validated_data and validated_data["email"] != user.email:
                messages["email"] = "Use the verified sign-in email change for this account."
            if messages:
                raise serializers.ValidationError(messages)
        fields = []
        if "username" in validated_data and validated_data["username"] != user.username:
            user.username = validated_data["username"]
            fields.append("username")
        if "email" in validated_data and validated_data["email"] != user.email:
            user.email = validated_data["email"]
            fields.append("email")
        if "password" in validated_data:
            password = validated_data["password"]
            if password and not user.check_password(password):
                user.password = make_password(password)
                fields.append("password")
        if (
            "display_name" in validated_data
            and validated_data["display_name"] != user.display_name
        ):
            user.display_name = validated_data["display_name"]
            fields.append("display_name")
        if fields:
            user.save(update_fields=fields)
        if (
            "contact" in validated_data
            and validated_data["contact"] != instance.contact
        ):
            instance.contact = validated_data["contact"]
        instance.save()
        return instance
