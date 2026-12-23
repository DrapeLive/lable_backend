from rest_framework import permissions, viewsets
from rest_framework.response import Response
from rest_framework.decorators import action
from .models import Transport
from .serializers import TransportSerializer


class IsAdminUser(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(user and user.is_authenticated and user.is_staff)


class CanCreateTransport(permissions.BasePermission):
    def has_permission(self, request, view):
        user = request.user
        return bool(
            user
            and user.is_authenticated
            and (user.is_staff or user.role == "ADMIN")
        )


class TransportViewSet(viewsets.ModelViewSet):
    queryset = Transport.objects.all()
    serializer_class = TransportSerializer

    def get_permissions(self):
        if self.request.method in permissions.SAFE_METHODS:
            return [permissions.AllowAny()]
        if self.request.method == "POST":
            return [CanCreateTransport()]
        return [IsAdminUser()]

    def options(self, request, *args, **kwargs):
        response = super().options(request, *args, **kwargs)
        user = request.user
        response.data["can_manage"] = bool(user and user.is_staff)
        response.data["can_create"] = bool(
            user
            and user.is_authenticated
            and (user.is_staff or user.role == "ADMIN")
        )
        response["Cache-Control"] = "private, no-store"
        return response

    @action(detail=False, methods=["get"])
    def active(self, request):
        transports = Transport.objects.filter(is_active=True)
        serializer = self.get_serializer(transports, many=True)
        return Response(serializer.data)
