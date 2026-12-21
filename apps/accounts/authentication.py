from datetime import timedelta
from time import time

from asgiref.sync import iscoroutinefunction
from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.cache import caches
from django.db import DatabaseError, transaction
from django.utils.cache import add_never_cache_headers, patch_vary_headers
from django.utils.decorators import sync_and_async_middleware
from redis.exceptions import RedisError
from rest_framework.authentication import SessionAuthentication
from rest_framework.exceptions import APIException, AuthenticationFailed, NotFound, PermissionDenied
from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import AccessToken, RefreshToken

from .models import SessionMarker
from .identity import credential_claims, credential_is_current, require_current_credential


BROWSER_ACCESS_COOKIE = "__Host-sf-access"
BROWSER_REFRESH_COOKIE = "__Host-sf-refresh"
BROWSER_SESSION_COOKIE = "__Host-sf-session"
BROWSER_COOKIE_OPTIONS = {"secure": True, "samesite": "Lax", "path": "/"}


@sync_and_async_middleware
def browser_session_cache_control(get_response):
    def protect(request, response):
        if (settings.BROWSER_SESSION_ENABLED and request.path_info.startswith("/api/")
                and BROWSER_ACCESS_COOKIE in request.COOKIES):
            add_never_cache_headers(response)
            patch_vary_headers(response, ("Cookie",))
        return response

    if iscoroutinefunction(get_response):
        async def middleware(request):
            return protect(request, await get_response(request))
    else:
        def middleware(request):
            return protect(request, get_response(request))
    return middleware


def require_browser_session(request):
    if not settings.BROWSER_SESSION_ENABLED or not request.is_secure():
        raise NotFound()
    origin = request.headers.get("Origin")
    if origin and origin != f"https://{request.get_host()}":
        raise PermissionDenied("Browser sessions require the application origin.")


def set_browser_session(response, credentials):
    refresh = RefreshToken(credentials["refresh"])
    access = AccessToken(credentials["access"])
    now = int(time())
    response.set_cookie(BROWSER_ACCESS_COOKIE, credentials["access"], httponly=True,
                        max_age=max(0, access["exp"] - now), **BROWSER_COOKIE_OPTIONS)
    response.set_cookie(BROWSER_REFRESH_COOKIE, credentials["refresh"], httponly=True,
                        max_age=max(0, refresh["exp"] - now), **BROWSER_COOKIE_OPTIONS)
    marker = f"{refresh['session'][3:]}.{access['exp']}.{refresh['exp']}"
    response.set_cookie(BROWSER_SESSION_COOKIE, marker, max_age=max(0, refresh["exp"] - now),
                        **BROWSER_COOKIE_OPTIONS)


def clear_browser_session(response):
    for name in (BROWSER_ACCESS_COOKIE, BROWSER_REFRESH_COOKIE, BROWSER_SESSION_COOKIE):
        response.delete_cookie(name, path="/", samesite="Lax")


def revoke_browser_cookie(request):
    raw = request.COOKIES.get(BROWSER_REFRESH_COOKIE)
    if not raw or len(raw) > 4096:
        return
    try:
        token = RefreshToken(raw)
    except TokenError:
        return
    if token.get("browser") is not True:
        return
    brand = getattr(request, "tally_commercial_testing_brand", None)
    if brand is None or token.get("session_authority", [None])[0] == brand:
        revoke_access(token)


def rotating_session(user, *, browser=False):
    refresh = RefreshToken.for_user(user)
    refresh.payload.update(credential_claims(user))
    refresh["session"] = f"db:{refresh['jti']}"
    refresh["session_expires"] = refresh["exp"]
    refresh["session_authority"] = [user.brand_id, user.role, user.business]
    if browser:
        refresh["browser"] = True
    SessionMarker.objects.create(key=f"rotate:{refresh['session']}", expires_at=refresh["exp"] + 1)
    return _session_pair(refresh)


def _session_pair(refresh):
    access = refresh.access_token
    access.set_exp(lifetime=timedelta(minutes=10))
    access["exp"] = min(access["exp"], refresh["session_expires"])
    return {"access": str(access), "refresh": str(refresh)}


def rotate_refresh(raw_token, *, testing_brand=None, browser=False):
    if not isinstance(raw_token, str) or len(raw_token) > 4096:
        return None
    try:
        token = RefreshToken(raw_token)
    except TokenError:
        return None
    if token.get("browser", False) is not browser:
        return None
    session = token.get("session")
    expires = token.get("session_expires")
    if not isinstance(session, str) or not isinstance(expires, int) or expires != token["exp"] or expires <= time():
        return None
    with transaction.atomic():
        family = SessionMarker.objects.select_for_update().filter(key=f"rotate:{session}").first()
        if family is None or family.expires_at != expires + 1 or not active_access(session):
            return None
        user = get_user_model().objects.filter(pk=token["user_id"], is_active=True).first()
        if testing_brand is not None and (user is None or user.is_superuser or user.brand_id != testing_brand):
            return None
        authority = [user.brand_id, user.role, user.business] if user else None
        if authority is None or authority != token.get("session_authority") or not credential_is_current(user, token):
            revoke_access(token)
            return None
        _, unused = SessionMarker.objects.get_or_create(key=f"refresh-used:{token['jti']}", defaults={"expires_at": expires + 1})
        if not unused:
            revoke_access(token)
            return None
        token.set_jti()
        token.set_iat()
        return _session_pair(token)


class HTTPJWTAuthentication(JWTAuthentication):
    def get_user(self, validated_token):
        user = super().get_user(validated_token)
        if user.brand_id and not user.is_superuser and not user.brand.is_active:
            raise AuthenticationFailed("This company is suspended.")
        require_current_credential(user, validated_token)
        return user

    def require_supported_size_protocol(self, request, user):
        path = request.path_info
        affected = path.startswith(("/api/items/", "/api/orders/", "/api/sync/")) or path.startswith((
            "/api/agents/profile/", "/api/dashboard/",
        ))
        if (
            affected and user.brand_id and user.brand.range_protocol_required
            and request.headers.get("X-StockFlow-Size-Protocol") != "1"
        ):
            error = APIException(
                {"code": "app_update_required", "detail": "Update Stock Flow to work with this company's size charts."},
            )
            error.status_code = 409
            raise error

    def authenticate(self, request):
        if self.get_header(request) is not None:
            result = super().authenticate(request)
            if result and result[1].get("browser") is True:
                raise AuthenticationFailed("This credential is only valid as a browser session cookie.")
            if result:
                self.require_supported_size_protocol(request, result[0])
            return result
        if not settings.BROWSER_SESSION_ENABLED or not request.is_secure():
            return None
        raw = request.COOKIES.get(BROWSER_ACCESS_COOKIE)
        if not raw:
            return None
        require_browser_session(request)
        token = self.get_validated_token(raw)
        if token.get("browser") is not True:
            raise AuthenticationFailed("This credential is invalid for a browser session.")
        if request.headers.get("X-StockFlow-Browser-Session") != token["session"][3:]:
            raise AuthenticationFailed("The browser session has changed.")
        user = self.get_user(token)
        if [user.brand_id, user.role, user.business] != token.get("session_authority"):
            revoke_access(token)
            raise AuthenticationFailed("This session has ended.")
        SessionAuthentication().enforce_csrf(request)
        self.require_supported_size_protocol(request, user)
        return user, token

    def get_validated_token(self, raw_token):
        token = super().get_validated_token(raw_token)
        if token.get("scope") == "ws":
            raise AuthenticationFailed("A realtime ticket is only valid for a WebSocket.")
        if not active_access(token.get("session")):
            raise AuthenticationFailed("This session has ended.")
        return token


def active_access(session):
    if not session:
        return True  # Tokens issued before session tracking expire on their original schedule.
    try:
        if session.startswith("db:"):
            return not SessionMarker.objects.filter(pk=f"revoked:{session}").exists()
        return not caches["realtime"].get(f"revoked:{session}")
    except (RedisError, DatabaseError):
        return False


def revoke_access(token):
    if token is None or not (session := token.get("session")):
        return
    key = f"revoked:{session}"
    try:
        if session.startswith("db:"):
            expiry = max(token["exp"], token.get("session_expires") or 0)
            SessionMarker.objects.get_or_create(pk=key, defaults={"expires_at": expiry + 1})
        else:
            caches["realtime"].set(key, True, timeout=max(1, token["exp"] - int(time()) + 1))
    except (RedisError, DatabaseError) as exc:
        raise APIException("Session revocation is temporarily unavailable.", code="session_unavailable") from exc
