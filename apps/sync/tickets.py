from datetime import timedelta
from time import time

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import DatabaseError
from rest_framework.exceptions import PermissionDenied
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.tokens import Token
from apps.business.datasets import actor_context
from apps.accounts.authentication import active_access
from apps.accounts.firebase_identity import FirebaseUnavailable
from apps.accounts.identity import credential_is_current
from apps.accounts.models import SessionMarker

User = get_user_model()


class RealtimeTicket(Token):
    token_type = "realtime"
    lifetime = timedelta(seconds=30)


def issue_ticket(user, access=None):
    if getattr(user, "role", None) == "SUB_ADMIN":
        raise PermissionDenied("Realtime sync is unavailable for this account.")
    token = RealtimeTicket.for_user(user)
    token["scope"] = "ws"
    token["redemption_version"] = 1
    token["auth_generation"] = access.get("auth_generation", 0) if access else user.auth_generation
    if access and "firebase_auth_time" in access:
        token["firebase_auth_time"] = access["firebase_auth_time"]
    token["brand_id"] = user.brand_id
    token["workspace"] = actor_context(user).event_scope or "closed"
    # Renew long-running socket authorization through the normal ticket endpoint.
    token["session_until"] = min(int(time()) + 15 * 60, access["exp"]) if access else int(time()) + 15 * 60
    if access and access.get("session"):
        token["session"] = access["session"]
    token.set_exp(lifetime=timedelta(seconds=settings.SYNC_WS_TICKET_SECONDS))
    return str(token)


def _resolve_ticket(raw_ticket):
    if not raw_ticket:
        return None
    try:
        token = RealtimeTicket(raw_ticket)
    except TokenError:
        return None
    if token.get("scope") != "ws" or token.get("redemption_version") != 1:
        return None
    user_id = token.get("user_id")
    if not user_id:
        return None
    user = (
        User.objects.select_related("brand")
        .filter(pk=user_id, is_active=True, brand_id=token.get("brand_id"))
        .first()
    )
    if user is None or user.role == "SUB_ADMIN" or token.get("workspace") != (actor_context(user).event_scope or "closed"):
        return None
    try:
        if not credential_is_current(user, token):
            return None
    except FirebaseUnavailable:
        return None
    return user, token


def resolve_ticket(raw_ticket):
    result = _resolve_ticket(raw_ticket)
    return result[0] if result else None


def redeem_ticket(raw_ticket):
    result = _resolve_ticket(raw_ticket)
    if not result:
        return None
    user, token = result
    now = int(time())
    if token["exp"] <= now or token.get("session_until", 0) <= now or not active_access(token.get("session")):
        return None
    try:
        _, created = SessionMarker.objects.get_or_create(
            pk=f'used:{token["jti"]}', defaults={"expires_at": token["exp"] + 1},
        )
    except DatabaseError:
        return None
    if not created:
        return None
    return user, token["session_until"], token.get("session"), token.payload
