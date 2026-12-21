from django.conf import settings
from django.contrib.auth import authenticate, login, logout
from django.middleware.csrf import get_token
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.cache import never_cache
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.parsers import JSONParser
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.authentication import revoke_access
from apps.accounts.identity import credential_claims
from apps.accounts.models import User

from .platform import is_platform_admin
from .platform_authentication import PlatformAccessToken, PlatformAuthentication


class Credentials(serializers.Serializer):
    identifier = serializers.CharField(max_length=254)
    password = serializers.CharField(trim_whitespace=False, max_length=1024, write_only=True)


def platform_user(user):
    if is_platform_admin(user):
        return {"id": user.pk, "username": user.username, "display_name": user.display_name}
    return None


def authenticate_platform_user(request):
    credentials = Credentials(data=request.data)
    credentials.is_valid(raise_exception=True)
    identifier = credentials.validated_data["identifier"]
    has_email = "@" in identifier and User.objects.filter(email__iexact=identifier).exists()
    identifier_field = {"email" if has_email else "username": identifier}
    return authenticate(request._request, password=credentials.validated_data["password"], **identifier_field)


@method_decorator(never_cache, name="dispatch")
@method_decorator(csrf_protect, name="dispatch")
class PlatformSessionView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({"user": platform_user(request.user), "csrf_token": get_token(request._request)})

    def post(self, request):
        user = authenticate_platform_user(request)
        if user is None or not is_platform_admin(user):
            return Response({"detail": "Invalid platform sign-in credentials."}, status=401)
        login(request._request, user)
        return Response({"user": platform_user(user), "csrf_token": get_token(request._request)})

    def delete(self, request):
        logout(request._request)
        return Response(status=204)


@method_decorator(never_cache, name="dispatch")
class PlatformTokenView(APIView):
    authentication_classes = [PlatformAuthentication]
    permission_classes = [AllowAny]
    parser_classes = [JSONParser]

    def get(self, request):
        return Response({"user": platform_user(request.user)})

    def post(self, request):
        origin = request.headers.get("Origin")
        if origin and origin not in settings.PLATFORM_CONSOLE_ORIGINS:
            return Response({"detail": "This Super Admin origin is not allowed."}, status=403)
        user = authenticate_platform_user(request)
        if user is None or not is_platform_admin(user):
            return Response({"detail": "Invalid platform sign-in credentials."}, status=401)
        token = PlatformAccessToken.for_user(user)
        token.payload.update(credential_claims(user))
        token["session"] = f"db:platform:{token['jti']}"
        return Response({"user": platform_user(user), "access": str(token)})

    def delete(self, request):
        if isinstance(request.auth, PlatformAccessToken):
            revoke_access(request.auth)
        return Response(status=204)
