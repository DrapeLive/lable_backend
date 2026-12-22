import re

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import DatabaseError
from django.http import Http404, JsonResponse
from django.shortcuts import render
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_http_methods
from redis.exceptions import RedisError
from rest_framework import serializers, status
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from . import enrollment, firebase_identity, recovery
from .identity import account_enabled
from .models import User


class RecoveryInput(serializers.Serializer):
    email = serializers.EmailField(max_length=254)
    client = serializers.ChoiceField(choices=recovery.CLIENTS, default="console")


class ResetCodeInput(serializers.Serializer):
    token = serializers.CharField(max_length=128)


class ResetInput(ResetCodeInput):
    password = serializers.CharField(
        min_length=recovery.MIN_PASSWORD_LENGTH,
        max_length=recovery.MAX_PASSWORD_LENGTH,
        trim_whitespace=False,
        write_only=True,
    )


def protected_response(response):
    response["Cache-Control"] = "no-store"
    response["Referrer-Policy"] = "same-origin"
    response["X-Robots-Tag"] = "noindex, nofollow"
    return response


class UnauthenticatedRecoveryView(APIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def finalize_response(self, request, response, *args, **kwargs):
        return protected_response(
            super().finalize_response(request, response, *args, **kwargs)
        )


def throttled(seconds):
    return Response(
        {"error": "Too many attempts. Please try again later."},
        status=429,
        headers={"Retry-After": str(seconds)},
    )


class ForgotPasswordView(UnauthenticatedRecoveryView):
    def post(self, request):
        values = RecoveryInput(data=request.data)
        if not values.is_valid():
            return Response({"error": "Enter a valid email address."}, status=400)
        if not recovery.public_origin():
            return Response({"error": recovery.UNAVAILABLE_MESSAGE}, status=503)
        ip = recovery.request_ip(request)
        try:
            if delay := recovery.rate_limit_ip(ip):
                return throttled(delay)
            recovery.queue_recovery(
                values.validated_data["email"].lower(),
                values.validated_data["client"],
                ip,
            )
        except (DatabaseError, RedisError):
            return Response({"error": recovery.UNAVAILABLE_MESSAGE}, status=503)
        return Response(
            {"success": True, "message": recovery.ACCEPTED_MESSAGE},
            status=status.HTTP_202_ACCEPTED,
        )


class ResetPasswordView(UnauthenticatedRecoveryView):
    def post(self, request):
        values = ResetInput(data=request.data)
        if not values.is_valid():
            return Response(
                {"error": str(next(iter(values.errors.values()))[0])}, status=400
            )
        try:
            if delay := recovery.rate_limit_ip(recovery.request_ip(request), "confirm"):
                return throttled(delay)
            recovery.reset_password(
                values.validated_data["token"], values.validated_data["password"]
            )
        except recovery.InvalidRecoveryLink:
            return Response({"error": recovery.INVALID_LINK}, status=400)
        except ValidationError as error:
            return Response({"error": " ".join(error.messages)}, status=400)
        except (DatabaseError, RedisError):
            return Response({"error": recovery.UNAVAILABLE_MESSAGE}, status=503)
        return Response({"message": "Password updated. You can now sign in."})


class ValidateResetView(UnauthenticatedRecoveryView):
    def post(self, request):
        values = ResetCodeInput(data=request.data)
        try:
            if delay := recovery.rate_limit_ip(recovery.request_ip(request), "confirm"):
                return throttled(delay)
            valid = values.is_valid() and recovery.code_is_valid(
                values.validated_data["token"]
            )
        except (DatabaseError, RedisError):
            return Response({"error": recovery.UNAVAILABLE_MESSAGE}, status=503)
        return (
            Response({"status": "OK"})
            if valid
            else Response({"error": recovery.INVALID_LINK}, status=400)
        )


def _managed_account(actor, user_id):
    targets = User.objects.select_related("brand")
    if actor.is_superuser:
        targets = targets.filter(
            role__in=("ADMIN", "SUB_ADMIN", "AGENT"), brand_id__isnull=False
        )
    elif actor.role == "ADMIN" and actor.brand_id:
        targets = targets.filter(
            brand_id=actor.brand_id, role__in=("SUB_ADMIN", "AGENT")
        )
    else:
        raise PermissionDenied()
    target = targets.filter(pk=user_id).first()
    if not target:
        raise NotFound()
    return target


class ManagedResetView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, user_id):
        target = _managed_account(request.user, user_id)
        if not recovery.public_origin():
            return Response({"error": recovery.UNAVAILABLE_MESSAGE}, status=503)
        ip = recovery.request_ip(request)
        try:
            if delay := recovery.rate_limit_ip(ip):
                return throttled(delay)
            if account_enabled(target):
                recovery.queue_recovery(
                    target.email.lower(),
                    recovery.account_client(target),
                    ip,
                    target_user_id=target.pk,
                )
        except (DatabaseError, RedisError):
            return Response({"error": recovery.UNAVAILABLE_MESSAGE}, status=503)
        return protected_response(
            Response(
                {"success": True, "message": recovery.ACCEPTED_MESSAGE}, status=202
            )
        )


class StartFirebaseEmailChangeView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, user_id=None):
        target = (
            request.user if user_id is None else _managed_account(request.user, user_id)
        )
        values = RecoveryInput(data=request.data)
        values.is_valid(raise_exception=True)
        try:
            if delay := recovery.rate_limit_ip(recovery.request_ip(request)):
                return throttled(delay)
            enrollment.issue_email_change(target, values.validated_data["email"])
        except ValidationError as error:
            return Response({"error": " ".join(error.messages)}, status=400)
        except (DatabaseError, RedisError):
            return Response({"error": recovery.UNAVAILABLE_MESSAGE}, status=503)
        return protected_response(
            Response(
                {"message": "Check your new email for a confirmation link."}, status=202
            )
        )


def _page(request, template, context, status_code=200):
    response = render(request, f"accounts/{template}.html", context, status=status_code)
    response["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'self'; style-src 'self'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    )
    return protected_response(response)


def _form_response(request, *, mode, client="console"):
    if client not in recovery.CLIENTS:
        raise Http404
    context = {
        "mode": mode,
        "client": client,
        "return_path": recovery.return_path(client),
    }
    if request.method == "GET":
        return _page(request, "credential_form", context)
    form = request.POST
    code, password, current = (
        form.get("token", ""),
        form.get("password", ""),
        form.get("current_password", ""),
    )
    error_status = 400
    retryable = True
    try:
        if delay := recovery.rate_limit_ip(recovery.request_ip(request), "confirm"):
            response = _page(
                request,
                "credential_form",
                {
                    **context,
                    "token": code[:128],
                    "error": "Too many attempts. Please try again later.",
                },
                429,
            )
            response["Retry-After"] = str(delay)
            return response
        if (
            not 24 <= len(code) <= 128
            or len(current) > 1024
            or len(password) > recovery.MAX_PASSWORD_LENGTH
        ):
            raise recovery.InvalidRecoveryLink()
        if mode != "email" and password != form.get("confirmation"):
            raise ValidationError("The passwords do not match.")
        if mode == "reset":
            recovery.reset_password(code, password)
            title, message = "Password updated", "Sign in using your new password."
        else:
            if mode == "activate":
                user_id, origin_client = enrollment.complete_enrollment(
                    code, current, password
                )
                title, message = (
                    "Sign-in updated",
                    "The change may take a moment. Sign in with your new password.",
                )
            else:
                user_id, origin_client = enrollment.complete_email_change(code, current)
                title, message = (
                    "Email confirmed",
                    "The change may take a moment. Sign in with your new email.",
                )
            context["return_path"] = recovery.return_path(origin_client)
            try:
                enrollment.sync_firebase_account(user_id)
            except (
                firebase_identity.FirebaseUnavailable,
                firebase_identity.FirebaseRejected,
            ):
                # The committed change is still queued for reconciliation.
                pass
        return _page(
            request,
            "credential_result",
            {**context, "title": title, "message": message},
        )
    except (recovery.InvalidRecoveryLink, firebase_identity.FirebaseRejected):
        error, retryable = recovery.INVALID_LINK, False
    except ValidationError as failure:
        error = " ".join(failure.messages)
    except (DatabaseError, RedisError, firebase_identity.FirebaseUnavailable):
        error, error_status = recovery.UNAVAILABLE_MESSAGE, 503
    return _page(
        request,
        "credential_form",
        {
            **context,
            "token": code if retryable and len(code) <= 128 else "",
            "error": error,
            "link_invalid": not retryable,
        },
        error_status,
    )


@csrf_protect
@require_http_methods(["GET", "POST"])
def reset_page(request, client):
    return _form_response(request, mode="reset", client=client)


@csrf_protect
@require_http_methods(["GET", "POST"])
def activation_page(request):
    if not settings.FIREBASE_ENROLLMENT_ENABLED:
        raise Http404
    return _form_response(request, mode="activate")


@csrf_protect
@require_http_methods(["GET", "POST"])
def email_change_page(request):
    return _form_response(request, mode="email")


@require_GET
def return_page(request, client, app_fallback=False):
    if client not in recovery.CLIENTS:
        raise Http404
    mobile = client != "console"
    return _page(
        request,
        "credential_result",
        {
            "title": "Return to StockFlow",
            "message": "Open the app and sign in to continue."
            if mobile
            else "Sign in to continue.",
            "login_url": (f"/account/app/{client}/" if not app_fallback else "")
            if mobile
            else settings.AUTH_PLATFORM_LOGIN_URL,
            "login_label": "Open Admin app"
            if client == "admin"
            else "Open Agent app"
            if mobile
            else "Back to sign in",
        },
    )


@require_GET
def android_association(request):
    statements = [
        {
            "relation": ["delegate_permission/common.handle_all_urls"],
            "target": {
                "namespace": "android_app",
                "package_name": package,
                "sha256_cert_fingerprints": fingerprints,
            },
        }
        for package, fingerprints in settings.AUTH_ANDROID_APP_LINKS.items()
        if package in {"com.lable.admin", "com.lable.agent"}
        and isinstance(fingerprints, list)
        and fingerprints
        and all(
            isinstance(item, str)
            and re.fullmatch(r"[0-9A-Fa-f]{2}(?::[0-9A-Fa-f]{2}){31}", item)
            for item in fingerprints
        )
    ]
    return JsonResponse(statements, safe=False)


@require_GET
def ios_association(request):
    app_id = settings.AUTH_IOS_AGENT_APP_ID
    details = [{"appID": app_id, "paths": ["/account/app/agent/"]}] if app_id else []
    return JsonResponse({"applinks": {"apps": [], "details": details}})
