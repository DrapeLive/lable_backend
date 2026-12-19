from django.contrib.auth import authenticate, login, logout
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.cache import never_cache
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User

from .platform import is_platform_admin


class Credentials(serializers.Serializer):
    identifier = serializers.CharField(max_length=254)
    password = serializers.CharField(trim_whitespace=False, max_length=1024, write_only=True)


def session_result(request, user=None):
    return {
        "csrf_token": get_token(request._request),
        "user": {"id": user.pk, "username": user.username, "display_name": user.display_name}
        if user is not None else None,
    }


@method_decorator(never_cache, name="dispatch")
@method_decorator(csrf_protect, name="dispatch")
class PlatformSessionView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def get(self, request):
        user = request.user
        return Response(session_result(request, user if is_platform_admin(user) else None))

    def post(self, request):
        credentials = Credentials(data=request.data)
        credentials.is_valid(raise_exception=True)
        identifier = credentials.validated_data["identifier"]
        username = identifier
        if "@" in identifier:
            matches = list(User.objects.filter(email__iexact=identifier).values_list("username", flat=True)[:2])
            if len(matches) == 1:
                username = matches[0]
        user = authenticate(request._request, username=username, password=credentials.validated_data["password"])
        if user is None or not is_platform_admin(user):
            return Response({"detail": "Invalid platform sign-in credentials."}, status=401)
        login(request._request, user)
        return Response(session_result(request, user))

    def delete(self, request):
        logout(request._request)
        return Response(status=204)
