from django.contrib.auth import get_user_model
from django.middleware.csrf import get_token, rotate_token
from django.utils.cache import add_never_cache_headers
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.authentication import SessionAuthentication
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView
from rest_framework_simplejwt.tokens import RefreshToken

from .authentication import (
    BROWSER_REFRESH_COOKIE, clear_browser_session, require_browser_session,
    revoke_access, revoke_browser_cookie, rotate_refresh, rotating_session, set_browser_session,
)
from .identity import credential_claims, verify_existing_password
from .permissions import check_admin_pin
from .staff_access import permissions_for
from .serializers import (
    LoginRequestSerializer,
    LoginResponseSerializer,
    UserSerializer,
    VerifyPinRequestSerializer,
)

User = get_user_model()


class LoginView(APIView):
    authentication_classes = []
    permission_classes = []

    @extend_schema(
        request=LoginRequestSerializer,
        responses={200: LoginResponseSerializer},
        tags=["Authentication"],
    )
    def post(self, request):
        browser = request.data.get("session_mode") == "browser"
        if browser:
            require_browser_session(request)
            SessionAuthentication().enforce_csrf(request)
        test_brand = getattr(request, "tally_commercial_testing_brand", None)
        serializer = LoginRequestSerializer(data=request.data)

        if not serializer.is_valid():
            if test_brand is not None:
                return Response({"error": "Invalid email or password"}, status=status.HTTP_401_UNAUTHORIZED)
            # Return a flat { "error": "..." } so the frontend can read it
            first_error = next(iter(serializer.errors.values()))
            message = (
                first_error[0] if isinstance(first_error, list) else str(first_error)
            )
            return Response(
                {"error": message},
                status=status.HTTP_400_BAD_REQUEST,
            )

        user = serializer.validated_data["user"]

        if user is None or (user.brand_id and not user.is_superuser and not user.brand.is_active) or (test_brand is not None and (
            user.is_superuser or user.brand_id != test_brand or user.role not in {"ADMIN", "AGENT"}
        )):
            return Response(
                {"error": "Invalid email or password"},
                status=status.HTTP_401_UNAUTHORIZED,
            )

        if browser:
            revoke_browser_cookie(request)
            credentials = rotating_session(user, browser=True)
        elif request.data.get("session_mode") == "rotating":
            credentials = rotating_session(user)
        else:
            refresh = RefreshToken.for_user(user)
            refresh.payload.update(credential_claims(user))
            refresh["session"] = f"db:{refresh['jti']}"
            credentials = {"access": str(refresh.access_token), "refresh": str(refresh)}
        response = Response(
            {
                **({} if browser else credentials),
                "role": user.role,
                "user_id": user.id,
                "username": user.username,
                "email": user.email,
                "business": user.business or None,
                "brand_id": user.brand_id,
                "display_name": user.display_name,
                "permissions": permissions_for(user),
                "is_superuser": user.is_superuser,
            },
            status=status.HTTP_200_OK,
        )
        if browser:
            rotate_token(request._request)
            set_browser_session(response, credentials)
        add_never_cache_headers(response)
        return response


class RefreshSessionView(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        browser = request.data.get("session_mode") == "browser"
        if browser:
            require_browser_session(request)
            SessionAuthentication().enforce_csrf(request)
        raw_token = request.COOKIES.get(BROWSER_REFRESH_COOKIE) if browser else request.data.get("refresh")
        pair = rotate_refresh(raw_token, browser=browser,
                              testing_brand=getattr(request, "tally_commercial_testing_brand", None))
        response = (Response({} if browser else pair) if pair else Response(
            {"error": "This session has ended."}, status=status.HTTP_401_UNAUTHORIZED,
        ))
        if browser:
            if pair:
                set_browser_session(response, pair)
            else:
                clear_browser_session(response)
        add_never_cache_headers(response)
        return response


class LogoutView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        revoke_access(request.auth)
        return Response(status=status.HTTP_204_NO_CONTENT)


class BrowserCsrfView(APIView):
    authentication_classes = []
    permission_classes = []

    def get(self, request):
        require_browser_session(request)
        response = Response({"csrf": get_token(request._request)})
        add_never_cache_headers(response)
        return response


class BrowserLogoutView(APIView):
    authentication_classes = []
    permission_classes = []

    def post(self, request):
        require_browser_session(request)
        SessionAuthentication().enforce_csrf(request)
        revoke_browser_cookie(request)
        response = Response(status=status.HTTP_204_NO_CONTENT)
        clear_browser_session(response)
        add_never_cache_headers(response)
        return response


class ProfileView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        responses={200: UserSerializer},
        tags=["Authentication"],
    )
    def get(self, request):
        serializer = UserSerializer(request.user)
        return Response(serializer.data)


class VerifyPinView(APIView):
    permission_classes = [IsAuthenticated]

    @extend_schema(
        request=VerifyPinRequestSerializer,
        responses={200: None},
        tags=["Authentication"],
    )
    def post(self, request):
        pin_error = check_admin_pin(request)
        if pin_error:
            return pin_error
        return Response({"ok": True})


class SetOperatorPinView(APIView):
    def put(self, request):
        from re import fullmatch

        from .permissions import OPERATOR_ROLES

        user = request.user
        if not user.is_authenticated or not user.brand_id or user.role not in OPERATOR_ROLES:
            return Response({"detail": "Company staff access is required."}, status=403)
        pin = request.data.get("pin")
        password = request.data.get("password")
        if not isinstance(pin, str) or not fullmatch(r"[0-9]{6}", pin):
            return Response({"pin": "Enter a six-digit security PIN."}, status=400)
        if not isinstance(password, str) or len(password) > 1024 or not verify_existing_password(user, password):
            return Response({"password": "The account password is incorrect."}, status=400)
        user.set_pin(pin)
        user.save(update_fields=["pin"])
        return Response(status=204)
