from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.contrib.auth.tokens import default_token_generator
from django.core.mail import send_mail
from django.urls import reverse
from django.utils.encoding import force_bytes
from django.utils.http import urlsafe_base64_encode
from django.core.exceptions import PermissionDenied
from django.db import transaction
from django.shortcuts import get_object_or_404
from django.db.models import Q
from django.utils import timezone
from rest_framework import mixins, serializers, viewsets
from rest_framework.authentication import SessionAuthentication
from rest_framework.decorators import action
from rest_framework.permissions import BasePermission
from rest_framework.pagination import PageNumberPagination
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.accounts.authentication import HTTPJWTAuthentication

from .models import Brand, CompanySubscription, PlatformAudit, SubscriptionPlan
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
    company.is_active = active
    company.deactivated_at = None if active else timezone.now()
    company.save(update_fields=["is_active", "deactivated_at", "updated_at"])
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
        fields = ("code", *LIMITS, "tally", "whatsapp", "reference_price_paise", "reference_term_days")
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
    password = serializers.CharField(write_only=True, min_length=12, max_length=128)

    class Meta:
        model = User
        fields = ("id", "username", "email", "display_name", "password", "is_active")
        read_only_fields = ("is_active",)

    def create(self, validated_data):
        return User.objects.create_user(**validated_data)


class AdminInvitationSerializer(serializers.ModelSerializer):
    class Meta:
        model = User
        fields = ("id", "username", "email", "display_name")

    def validate_email(self, value):
        email = value.strip().lower()
        if User.objects.filter(email__iexact=email).exists():
            raise serializers.ValidationError("An account already exists for this email address.")
        return email


def invite_company_admin(request, company, serializer):
    user = User.objects.create_user(brand=company, role="ADMIN", **serializer.validated_data)
    serializer.instance = user
    link = request.build_absolute_uri(reverse("platform-invitation", kwargs={
        "uidb64": urlsafe_base64_encode(force_bytes(user.pk)),
        "token": default_token_generator.make_token(user),
    }))
    transaction.on_commit(lambda: send_mail(
        "Stock Flow company invitation",
        f"You have been invited to manage {company.name} in Stock Flow. Set your password at {link}",
        None, [user.email],
    ), robust=True)
    audit(request.user, "admin_invited", company, user_id=user.pk)


class PlatformViewSet(viewsets.GenericViewSet):
    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response.headers["Cache-Control"] = "no-store"
        return response

    permission_classes = [IsPlatformAdmin]
    authentication_classes = [SessionAuthentication, HTTPJWTAuthentication]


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

    @action(detail=True, methods=["post"])
    @transaction.atomic
    def admins(self, request, pk=None):
        company = self.get_object()
        serializer = AdminInvitationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        invite_company_admin(request, company, serializer)
        return Response(serializer.data, status=201)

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
        if not user.is_authenticated or not user.brand_id or user.role not in ("ADMIN", "SUB_ADMIN"):
            raise PermissionDenied
        return Response(subscription_details(user.brand_id))


class SubAdminView(APIView):
    def company(self, request):
        if not request.user.is_authenticated or request.user.role != "ADMIN" or not request.user.brand_id:
            raise PermissionDenied
        return request.user.brand

    def get(self, request):
        company = self.company(request)
        return Response(StaffSerializer(User.objects.filter(brand=company, role="SUB_ADMIN"), many=True).data)

    @transaction.atomic
    def post(self, request):
        company = self.company(request)
        serializer = StaffSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        require_capacity(company.pk, "sub_admins")
        serializer.save(brand=company, role="SUB_ADMIN")
        audit(request.user, "sub_admin_created", company, user_id=serializer.instance.pk)
        return Response(serializer.data, status=201)

    @transaction.atomic
    def patch(self, request, user_id):
        company = self.company(request)
        serializer = ActivationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        user = get_object_or_404(User.objects.select_for_update(), pk=user_id, brand=company, role="SUB_ADMIN")
        active = serializer.validated_data["active"]
        if active and not user.is_active:
            require_capacity(company.pk, "sub_admins")
        user.is_active = active
        user.save(update_fields=["is_active"])
        audit(request.user, "sub_admin_activation", company, user_id=user.pk, active=active)
        return Response(StaffSerializer(user).data)
