from django.db import transaction
from django.shortcuts import get_object_or_404
from rest_framework import serializers, status
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.permissions import IsAdmin
from apps.business.models import Brand

from .models import DeviceToken, PushSubscription
from .order_notifications import eligible_order_admins


class SaveSubscriptionView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        data = request.data
        endpoint = data.get("endpoint")
        keys = data.get("keys", {})
        p256dh = keys.get("p256dh")
        auth = keys.get("auth")

        if not all([endpoint, p256dh, auth]):
            return Response(
                {"error": "Missing required fields: endpoint, keys.p256dh, keys.auth"},
                status=status.HTTP_400_BAD_REQUEST,
            )

        subscription, created = PushSubscription.objects.update_or_create(
            endpoint=data["endpoint"],
            defaults={
                "user": request.user,
                "p256dh": data["keys"]["p256dh"],
                "auth": data["keys"]["auth"],
            },
        )
        return Response(
            {"message": "created" if created else "updated"},
            status=status.HTTP_200_OK,
        )


class DeviceTokenInput(serializers.Serializer):
    token = serializers.CharField(max_length=4096)


class RegisterDeviceTokenInput(DeviceTokenInput):
    platform = serializers.CharField(max_length=16, default="android", allow_blank=True, allow_null=True)
    previous_token = serializers.CharField(max_length=4096, required=False, allow_blank=True, allow_null=True)

    def validate_platform(self, value):
        platform = (value or "android").lower()
        if platform not in dict(DeviceToken.PLATFORM_CHOICES):
            raise serializers.ValidationError("Choose android or ios.")
        return platform


class RegisterDeviceTokenView(APIView):
    """Register (or re-assign) a Firebase device token for push delivery."""

    permission_classes = [IsAuthenticated]
    @transaction.atomic
    def post(self, request):
        serializer = RegisterDeviceTokenInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        token = values["token"]
        DeviceToken.objects.update_or_create(
            token=token,
            defaults={"user": request.user, "platform": values["platform"]},
        )
        if (previous := values.get("previous_token")) and previous != token:
            DeviceToken.objects.filter(token=previous, user=request.user).delete()
        return Response({"registered": True}, status=status.HTTP_200_OK)


class UnregisterDeviceTokenView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        serializer = DeviceTokenInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        DeviceToken.objects.filter(token=serializer.validated_data["token"], user=request.user).delete()
        return Response({"unregistered": True}, status=status.HTTP_200_OK)


class OrderNotificationSettingsInput(serializers.Serializer):
    admin_id = serializers.IntegerField(min_value=1, max_value=2**63 - 1, allow_null=True)


class OrderNotificationSettingsView(APIView):
    permission_classes = [IsAdmin]

    @staticmethod
    def _settings(company):
        admins = list(eligible_order_admins(company.pk).order_by("display_name", "username", "pk").values(
            "id", "display_name", "username", "email",
        ))
        selected = company.order_notification_admin_id
        return {
            "admin_id": selected if any(admin["id"] == selected for admin in admins) else None,
            "admins": admins,
        }

    def get(self, request):
        company = get_object_or_404(Brand, pk=request.user.brand_id, is_active=True)
        return Response(self._settings(company))

    @transaction.atomic
    def put(self, request):
        company = get_object_or_404(Brand.objects.select_for_update(), pk=request.user.brand_id, is_active=True)
        serializer = OrderNotificationSettingsInput(data=request.data)
        serializer.is_valid(raise_exception=True)
        admin_id = serializer.validated_data["admin_id"]
        if admin_id is not None and not eligible_order_admins(company.pk).filter(pk=admin_id).exists():
            raise serializers.ValidationError({"admin_id": "Choose an active company admin with access to all orders."})
        company.order_notification_admin_id = admin_id
        company.save(update_fields=["order_notification_admin"])
        return Response(self._settings(company))
