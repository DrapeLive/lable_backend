from rest_framework import permissions, viewsets
from rest_framework.response import Response
from rest_framework.decorators import action
from .models import Transport
from .serializers import TransportSerializer


class IsAdminUser(permissions.BasePermission):
    def has_permission(self, request, view):
        return request.user and request.user.is_staff


class TransportViewSet(viewsets.ModelViewSet):
    queryset = Transport.objects.all()
    serializer_class = TransportSerializer

    def get_permissions(self):
        if self.request.method not in permissions.SAFE_METHODS:
            return [IsAdminUser()]
        return [permissions.AllowAny()]

    def options(self, request, *args, **kwargs):
        response = super().options(request, *args, **kwargs)
        response.data["can_manage"] = bool(IsAdminUser().has_permission(request, self))
        response["Cache-Control"] = "private, no-store"
        return response

    @action(detail=False, methods=["get"])
    def active(self, request):
        transports = Transport.objects.filter(is_active=True)
        serializer = self.get_serializer(transports, many=True)
        return Response(serializer.data)
