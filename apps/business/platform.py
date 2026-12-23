from datetime import datetime, time, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth.password_validation import validate_password
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from drf_spectacular.utils import extend_schema, extend_schema_field
from rest_framework import mixins, serializers, status, viewsets
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import action
from rest_framework.generics import get_object_or_404
from rest_framework.permissions import BasePermission
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.accounts.recovery import schedule_brand_identity_sync
from apps.accounts.staff_access import (
    empty_permissions,
    normalize_permissions,
    permissions_for,
)

from .models import Brand, CompanySubscription, PlatformAudit, SubscriptionPlan
from .platform_authentication import PlatformAuthentication
from .subscriptions import LIMITS, require_capacity, subscription_details


def is_platform_admin(user):
    return user.is_authenticated and user.is_active and user.is_superuser


class IsPlatformAdmin(BasePermission):
    def has_permission(self, request, view):
        return is_platform_admin(request.user)


def audit(actor, action, brand=None, **details):
    PlatformAudit.objects.create(actor=actor, action=action, brand=brand, details=details)


@transaction.atomic
def create_company(actor, **fields):
    company = Brand.objects.create(range_protocol_required=True, **fields)
    CompanySubscription.objects.create(brand=company, plan_id="free", starts_at=timezone.now())
    audit(actor, "company_created", company)
    return company


@transaction.atomic
def set_company_active(actor, company, active):
    company = Brand.objects.select_for_update().get(pk=company.pk)
    changed = company.is_active != active
    company.is_active = active
    company.deactivated_at = None if active else timezone.now()
    company.save(update_fields=["is_active", "deactivated_at", "updated_at"])
    if changed:
        schedule_brand_identity_sync(company.pk)
    audit(actor, "company_reactivated" if active else "company_suspended", company)


@transaction.atomic
def assign_plan(actor, company, plan, days=None, paid_through=None):
    company = Brand.objects.select_for_update().get(pk=company.pk)
    now = timezone.now()
    subscription, _ = CompanySubscription.objects.select_for_update().get_or_create(
        brand=company, defaults={"plan": plan, "starts_at": now},
    )
    previous = subscription.plan_id
    same_plan = previous == plan.pk
    extension_base = max(subscription.ends_at or now, now) if same_plan else now
    subscription.plan = plan
    subscription.starts_at = now
    if paid_through:
        subscription.ends_at = datetime.combine(
            paid_through + timedelta(days=1), time.min, tzinfo=ZoneInfo("Asia/Kolkata"),
        )
    else:
        subscription.ends_at = extension_base + timedelta(days=days) if days else None
    subscription.save()
    audit(actor, "subscription_changed", company, previous=previous, plan=plan.pk, days=days,
          paid_through=paid_through.isoformat() if paid_through else None)


class PlanSerializer(serializers.ModelSerializer):
    class Meta:
        model = SubscriptionPlan
        fields = ("code", *LIMITS, "tally", "reference_price_paise", "reference_term_days")
        read_only_fields = ("code",)
        extra_kwargs = {
            "reference_price_paise": {"min_value": 1, "max_value": 999_999_999_999},
            "reference_term_days": {"min_value": 1, "max_value": 3650},
        }

    def validate(self, data):
        price = data.get("reference_price_paise", self.instance.reference_price_paise)
        term = data.get("reference_term_days", self.instance.reference_term_days)
        if self.instance.pk == SubscriptionPlan.Code.FREE and (price or term):
            raise serializers.ValidationError("The Free plan does not have a reference price.")
        if bool(price) != bool(term):
            raise serializers.ValidationError("Enter both a reference price and a term, or leave both empty.")
        return data


class CompanySerializer(serializers.ModelSerializer):
    class Meta:
        model = Brand
        fields = ("id", "name", "email", "phone", "address_line1", "gst", "is_active")
        read_only_fields = ("is_active",)


class AssignmentSerializer(serializers.Serializer):
    plan = serializers.PrimaryKeyRelatedField(queryset=SubscriptionPlan.objects.all())
    days = serializers.IntegerField(required=False, min_value=1, max_value=3650, allow_null=True)
    paid_through = serializers.DateField(required=False, allow_null=True)

    def validate(self, data):
        date = data.get("paid_through")
        if date:
            today = timezone.localdate(timezone=ZoneInfo("Asia/Kolkata"))
            if data.get("days") is not None or not today <= date <= today + timedelta(days=3650):
                raise serializers.ValidationError({"paid_through": "Choose an end date in the next ten years without a duration."})
        return data


class StaffSerializer(serializers.ModelSerializer):
    password = serializers.CharField(
        write_only=True, min_length=12, max_length=128, trim_whitespace=False
    )
    permissions = serializers.JSONField(required=False, default=empty_permissions)

    class Meta:
        model = User
        fields = (
            "id", "username", "email", "display_name", "password", "is_active",
            "permissions",
        )
        read_only_fields = ("id", "is_active")
        extra_kwargs = {"display_name": {"required": False, "allow_blank": True}}

    def validate_username(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("Enter a username.")
        if User.objects.filter(username__iexact=value).exists():
            raise serializers.ValidationError("This username is already taken.")
        return value

    def validate_email(self, value):
        value = (value or "").strip().lower()
        if User.objects.filter(email__iexact=value).exists():
            raise serializers.ValidationError(
                "An account already exists for this email address."
            )
        return value

    def validate_password(self, value):
        if value != value.strip():
            raise serializers.ValidationError(
                "Remove spaces from the beginning and end of the password."
            )
        return value

    def validate_permissions(self, value):
        try:
            return normalize_permissions(value, strict=True)
        except ValueError as error:
            raise serializers.ValidationError(str(error)) from error

    def to_representation(self, instance):
        data = super().to_representation(instance)
        data["permissions"] = permissions_for(instance)
        return data

    def create(self, validated_data):
        password = validated_data.pop("password")
        permissions = validated_data.pop("permissions", None) or empty_permissions()
        return User.objects.create_user(
            password=password,
            subadmin_permissions=normalize_permissions(permissions),
            **validated_data,
        )


class StaffUpdateSerializer(serializers.Serializer):
    display_name = serializers.CharField(
        required=False, allow_blank=True, max_length=255
    )
    permissions = serializers.JSONField(required=False)
    active = serializers.BooleanField(required=False)

    def validate_permissions(self, value):
        try:
            return normalize_permissions(value, strict=True)
        except ValueError as error:
            raise serializers.ValidationError(str(error)) from error

    def validate(self, data):
        if not data:
            raise serializers.ValidationError(
                "Supply display_name, permissions or active."
            )
        return data


class CompanyAdminSerializer(serializers.ModelSerializer):
    status = serializers.SerializerMethodField()

    class Meta:
        model = User
        fields = ("id", "email", "status")

    @extend_schema_field(serializers.ChoiceField(choices=("active", "pending", "inactive")))
    def get_status(self, user):
        if not user.is_active:
            return "inactive"
        if user.firebase_uid:
            return "pending" if user.firebase_sync_pending else "active"
        return "active" if user.has_usable_password() else "pending"


class CompanyAdminSetupSerializer(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    password = serializers.CharField(write_only=True, min_length=12, max_length=128, trim_whitespace=False)
    duplicate_email_message = "An account already exists for this email address."

    def validate_email(self, value):
        email = value.strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError(self.duplicate_email_message)
        return email

    def validate_password(self, value):
        if value != value.strip():
            raise serializers.ValidationError("Remove spaces from the beginning and end of the password.")
        return value

    def create(self, validated_data):
        password = validated_data.pop("password")
        company = validated_data.pop("brand")
        user = User(
            username=f"company-admin-{uuid4().hex}", email=validated_data["email"],
            display_name=company.name, brand=company, role="ADMIN",
        )
        try:
            validate_password(password, user=user)
        except ValidationError as error:
            raise serializers.ValidationError({"password": error.messages}) from error

        user.set_password(password)
        try:
            with transaction.atomic():
                user.save(force_insert=True)
        except IntegrityError as error:
            if User.objects.filter(email__iexact=user.email).exists():
                raise serializers.ValidationError({"email": self.duplicate_email_message}) from error
            raise
        return user


class PlatformViewSet(viewsets.GenericViewSet):
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response.headers["Cache-Control"] = "no-store"
        return response

    permission_classes = [IsPlatformAdmin]
    authentication_classes = [SessionAuthentication, PlatformAuthentication]


class PlanViewSet(PlatformViewSet, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                  mixins.UpdateModelMixin):
    queryset = SubscriptionPlan.objects.all().order_by("code")
    serializer_class = PlanSerializer

    @transaction.atomic
    def perform_update(self, serializer):
        plan = serializer.save()
        audit(self.request.user, "plan_updated", plan=plan.pk, changes=serializer.validated_data)


class CompanyPagination(PageNumberPagination):
    page_size = 25


class CompanyViewSet(PlatformViewSet, mixins.ListModelMixin, mixins.RetrieveModelMixin,
                     mixins.CreateModelMixin, mixins.UpdateModelMixin):
    queryset = Brand.objects.all().order_by("name", "pk")
    serializer_class = CompanySerializer
    pagination_class = CompanyPagination

    def list(self, request):
        rows = self.get_queryset()
        search = request.query_params.get("search", "").strip()[:120]
        if search:
            rows = rows.filter(Q(name__icontains=search) | Q(email__icontains=search))
        if "page" in request.query_params:
            return self.get_paginated_response(self.get_serializer(self.paginate_queryset(rows), many=True).data)
        return Response(self.get_serializer(rows, many=True).data)

    def perform_create(self, serializer):
        serializer.instance = create_company(self.request.user, **serializer.validated_data)

    @transaction.atomic
    def perform_update(self, serializer):
        company = serializer.save()
        audit(self.request.user, "company_updated", company)

    @action(detail=True, methods=["get", "put"])
    def subscription(self, request, pk=None):
        company = self.get_object()
        if request.method == "PUT":
            serializer = AssignmentSerializer(data=request.data)
            serializer.is_valid(raise_exception=True)
            assign_plan(request.user, company, **{"days": None, **serializer.validated_data})
        return Response(subscription_details(company.pk))

    @action(detail=True, methods=["post"])
    def activation(self, request, pk=None):
        serializer = ActivationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        company = self.get_object()
        set_company_active(request.user, company, serializer.validated_data["active"])
        return Response({"active": serializer.validated_data["active"]})

    @extend_schema(responses=CompanyAdminSerializer(many=True))
    @action(detail=True, methods=["get"])
    def admins(self, request, pk=None):
        company = self.get_object()
        admins = company.users.filter(role="ADMIN").order_by("pk")
        return Response(CompanyAdminSerializer(admins, many=True).data)

    @extend_schema(request=CompanyAdminSetupSerializer, responses={201: CompanyAdminSerializer})
    @admins.mapping.post
    @transaction.atomic
    def create_admin(self, request, pk=None):
        company = get_object_or_404(self.get_queryset().select_for_update(), pk=pk)
        self.check_object_permissions(request, company)
        if company.users.filter(role="ADMIN").exists():
            return Response({"detail": "This company already has an admin account."}, status=status.HTTP_409_CONFLICT)

        serializer = CompanyAdminSetupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        admin = serializer.save(brand=company)
        company.order_notification_admin = admin
        company.save(update_fields=["order_notification_admin"])
        audit(request.user, "admin_created", company, user_id=admin.pk)
        return Response(CompanyAdminSerializer(admin).data, status=status.HTTP_201_CREATED)

    @action(detail=True, methods=["get"])
    def history(self, request, pk=None):
        company = self.get_object()
        return Response(list(PlatformAudit.objects.filter(brand=company).values(
            "action", "actor_id", "details", "created_at",
        )[:100]))


class ActivationSerializer(serializers.Serializer):
    active = serializers.BooleanField()


class TenantSubscriptionView(APIView):
    def get(self, request):
        user = request.user
        if not user.is_authenticated or not user.brand_id or user.role != "ADMIN":
            raise PermissionDenied
        return Response(subscription_details(user.brand_id))


class SubAdminView(APIView):
    def company(self, request):
        if not request.user.is_authenticated or request.user.role != "ADMIN" or not request.user.brand_id:
            raise PermissionDenied("Only the company administrator can manage sub-admins.")
        return request.user.brand

    def get(self, request, user_id=None):
        company = self.company(request)
        queryset = User.objects.filter(brand=company, role="SUB_ADMIN").order_by("pk")
        if user_id is None:
            return Response(StaffSerializer(queryset, many=True).data)
        user = get_object_or_404(queryset, pk=user_id)
        return Response(StaffSerializer(user).data)

    @transaction.atomic
    def post(self, request):
        company = self.company(request)
        serializer = StaffSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        require_capacity(company.pk, "sub_admins")
        user = serializer.save(brand=company, role="SUB_ADMIN")
        audit(
            request.user,
            "sub_admin_created",
            company,
            user_id=user.pk,
            permissions=permissions_for(user),
        )
        return Response(StaffSerializer(user).data, status=201)

    @transaction.atomic
    def patch(self, request, user_id):
        company = self.company(request)
        serializer = StaffUpdateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = get_object_or_404(
            User.objects.select_for_update(),
            pk=user_id,
            brand=company,
            role="SUB_ADMIN",
        )
        fields = []
        permissions_changed = False
        profile_changed = False
        if "display_name" in data and data["display_name"] != user.display_name:
            user.display_name = data["display_name"]
            fields.append("display_name")
            profile_changed = True
        if "permissions" in data:
            permissions = normalize_permissions(data["permissions"])
            if permissions != permissions_for(user):
                user.subadmin_permissions = permissions
                fields.append("subadmin_permissions")
                permissions_changed = True
        active_changed = "active" in data and data["active"] != user.is_active
        if active_changed:
            if data["active"]:
                require_capacity(company.pk, "sub_admins")
            user.is_active = data["active"]
            fields.append("is_active")
        if fields:
            user.save(update_fields=fields)
        if active_changed:
            audit(
                request.user,
                "sub_admin_activation",
                company,
                user_id=user.pk,
                active=user.is_active,
            )
        if permissions_changed:
            audit(
                request.user,
                "sub_admin_permissions_updated",
                company,
                user_id=user.pk,
                permissions=permissions_for(user),
            )
        if profile_changed:
            audit(
                request.user,
                "sub_admin_profile_updated",
                company,
                user_id=user.pk,
                display_name=user.display_name,
            )
        return Response(StaffSerializer(user).data)
