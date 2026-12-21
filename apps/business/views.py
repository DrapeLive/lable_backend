from django.utils import timezone
from django.db import transaction
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.response import Response
from rest_framework.viewsets import ModelViewSet
from rest_framework.permissions import IsAuthenticated
from apps.accounts.permissions import IsSuperuser, check_admin_pin
from apps.items.models import Item
from apps.accounts.models import User
from apps.accounts.recovery import schedule_brand_identity_sync
from .models import Brand
from apps.customers.models import Customer
from .serializers import BrandSerializer


class BrandViewSet(ModelViewSet):
    queryset = Brand.objects.filter(is_active=True)
    serializer_class = BrandSerializer

    def get_queryset(self):
        user = self.request.user
        if user.is_superuser:
            return self.queryset
        return self.queryset.filter(pk=user.brand_id)

    def perform_create(self, serializer):
        from .platform import create_company

        serializer.instance = create_company(self.request.user, **serializer.validated_data)

    def get_permissions(self):
        if self.request.method in ['POST', 'PUT', 'PATCH', 'DELETE']:
            return [IsSuperuser()]
        return [IsAuthenticated()]

    @action(detail=True, methods=["get"])
    def delete_info(self, request, pk=None):
        if not request.user.is_superuser:
            return Response(status=status.HTTP_403_FORBIDDEN)
        brand = self.get_object()
        items_count = Item.objects.filter(brand=brand).count()
        users_count = User.objects.filter(brand=brand).count()
        other_brands = Brand.objects.filter(is_active=True).exclude(id=brand.id)
        transferable_brands = [
            {"id": b.id, "name": b.name} for b in other_brands
        ]
        return Response({
            "items_count": items_count,
            "users_count": users_count,
            "transferable_brands": transferable_brands,
        })

    @transaction.atomic
    def destroy(self, request, *args, **kwargs):
        pin_error = check_admin_pin(request)
        if pin_error:
            return pin_error

        brand = self.get_object()
        action = request.data.get("action", "deactivate")

        if action == "transfer":
            transfer_to_id = request.data.get("transfer_to_id")
            if not transfer_to_id:
                return Response(
                    {"error": "transfer_to_id is required for transfer action."},
                    status=status.HTTP_400_BAD_REQUEST,
                )
            try:
                target_brand = Brand.objects.get(id=transfer_to_id, is_active=True)
            except Brand.DoesNotExist:
                return Response(
                    {"error": "Target brand not found."},
                    status=status.HTTP_404_NOT_FOUND,
                )

            list(Brand.objects.select_for_update().filter(pk__in=(brand.pk, target_brand.pk)).order_by("pk"))
            if (
                brand.pk == target_brand.pk or brand.range_protocol_required or target_brand.range_protocol_required
                or brand.commercial_datasets.exists()
                or brand.tally_connections.exists()
                or Customer.objects.filter(company=brand).exists()
                or Customer.objects.filter(company__isnull=True, agent__user__brand=brand).exists()
            ):
                return Response({"error": "Commercial ownership requires review before a Brand transfer."}, status=409)
            Item.objects.filter(brand=brand).update(brand=target_brand)
            schedule_brand_identity_sync(brand.pk)
            User.objects.filter(brand=brand).update(brand=target_brand)
            return super().destroy(request, *args, **kwargs)

        brand.is_active = False
        brand.deactivated_at = timezone.now()
        brand.save(update_fields=["is_active", "deactivated_at"])
        schedule_brand_identity_sync(brand.pk)
        return Response(status=status.HTTP_204_NO_CONTENT)
