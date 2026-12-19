from rest_framework.viewsets import ModelViewSet
from apps.accounts.permissions import IsAdmin
from apps.accounts.models import User
from .serializers import AdminSerializer

class AdminViewSet(ModelViewSet):
    serializer_class = AdminSerializer
    permission_classes = [IsAdmin]

    def get_permissions(self):
        if self.request.method not in ("GET", "HEAD", "OPTIONS"):
            from rest_framework.exceptions import PermissionDenied

            raise PermissionDenied("Manage company admins in the platform console.")
        return super().get_permissions()

    def get_queryset(self):
        qs = User.objects.filter(role='ADMIN')
        return qs.filter(brand_id=self.request.user.brand_id) if self.request.user.brand_id else qs.none()
