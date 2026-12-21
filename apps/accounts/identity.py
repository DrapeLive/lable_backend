"""Resolve human credentials without changing StockFlow's session contracts."""

from django.contrib.auth import BACKEND_SESSION_KEY, SESSION_KEY, logout, user_logged_in
from django.contrib.auth.backends import ModelBackend
from django.contrib.auth.hashers import check_password, make_password
from django.dispatch import receiver
from django.http import HttpResponse
from rest_framework.exceptions import AuthenticationFailed

from . import firebase_identity
from .models import User


DJANGO_SESSION_CREDENTIAL = "stockflow_credential"


def get_email_account(email):
    matches = list(User.objects.select_related("brand").filter(email__iexact=email)[:2])
    return matches[0] if len(matches) == 1 else None


def account_enabled(user):
    return user.is_active and (not user.brand_id or user.is_superuser or user.brand.is_active)


def credential_claims(user):
    claims = {"auth_generation": user.auth_generation}
    if user.firebase_uid:
        claims["firebase_auth_time"] = getattr(user, "_firebase_auth_time", None)
    return claims


def verify_existing_password(user, password):
    if not password or not account_enabled(user):
        return False
    if not user.firebase_uid:
        return check_password(password, user.password)
    try:
        firebase_identity.authenticate_password(user, password)
        return True
    except firebase_identity.FirebaseRejected:
        return False


def credential_is_current(user, claims):
    if not account_enabled(user) or user.auth_generation != claims.get("auth_generation", 0):
        return False
    if user.firebase_uid:
        return firebase_identity.session_is_current(user, claims.get("firebase_auth_time"))
    return "firebase_auth_time" not in claims


def require_current_credential(user, claims):
    if not credential_is_current(user, claims):
        raise AuthenticationFailed("This session has ended. Sign in again.")


class StockFlowBackend(ModelBackend):
    def authenticate(self, request, username=None, password=None, *, email=None, trim_legacy=False, **kwargs):
        if not password or not (email or username):
            return None
        user = get_email_account(email) if email else (
            User.objects.select_related("brand").filter(username=username).first()
        )
        if user is None:
            make_password(password)
            return None
        if user.firebase_uid:
            if not account_enabled(user) or user.firebase_sync_pending:
                return None
            try:
                user._firebase_auth_time = firebase_identity.authenticate_password(user, password)
            except firebase_identity.FirebaseRejected:
                return None
        else:
            def upgrade_hash(raw_password):
                upgraded = make_password(raw_password)
                # A concurrent reset or enrollment must win over a hash upgrade.
                updated = User.objects.filter(
                    pk=user.pk, password=user.password, auth_generation=user.auth_generation,
                    firebase_uid__isnull=True,
                ).update(password=upgraded)
                if updated:
                    user.password = upgraded

            if not check_password(password.strip() if trim_legacy else password, user.password, setter=upgrade_hash):
                return None
        return user if account_enabled(user) else None


@receiver(user_logged_in, dispatch_uid="stockflow.bind_django_session")
def bind_django_session(sender, request, user, **kwargs):
    request.session[DJANGO_SESSION_CREDENTIAL] = credential_claims(user)


def migrate_django_session_backend(get_response):
    def middleware(request):
        if SESSION_KEY in request.session and request.session.get(BACKEND_SESSION_KEY) == "django.contrib.auth.backends.ModelBackend":
            request.session[BACKEND_SESSION_KEY] = "apps.accounts.identity.StockFlowBackend"
        return get_response(request)
    return middleware


def check_django_session(get_response):
    def middleware(request):
        if SESSION_KEY in request.session and request.user.is_authenticated:
            try:
                current = credential_is_current(request.user, request.session.get(DJANGO_SESSION_CREDENTIAL, {}))
            except firebase_identity.FirebaseUnavailable:
                return HttpResponse("Sign-in is temporarily unavailable. Please try again.", status=503)
            if not current:
                logout(request)
        return get_response(request)
    return middleware
