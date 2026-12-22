import logging
from datetime import timedelta
from hashlib import sha256
from ipaddress import ip_address, ip_network
from secrets import token_urlsafe

from django.conf import settings
from django.contrib.auth.password_validation import validate_password
from django.core.mail import send_mail
from django.db import transaction
from django.utils import timezone
from django.utils.crypto import salted_hmac
from redis import Redis

from . import firebase_identity
from .identity import account_enabled, get_email_account
from .models import PasswordResetToken, RecoveryDelivery, User

logger = logging.getLogger(__name__)
CLIENTS = ("admin", "agent", "console")
ACCEPTED_MESSAGE = (
    "If an account exists with this email, a password reset link will be sent."
)
UNAVAILABLE_MESSAGE = "Password recovery is temporarily unavailable. Please try again."
INVALID_LINK = "This link is invalid or expired. Please request a new one."
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 128
LINK_LIFETIME = timedelta(minutes=30)

# Fixed windows with shared atomic admission. Suppressed requests do not
# advance the address cooldown or disclose whether mail was sent.
_INCREMENT = """
local count = redis.call('INCR', KEYS[1])
if count == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
if count > tonumber(ARGV[2]) then return redis.call('TTL', KEYS[1]) end
return 0
"""
_ADMIT_ADDRESS = """
if redis.call('EXISTS', KEYS[1]) == 1 then return 0 end
if tonumber(redis.call('GET', KEYS[2]) or '0') >= 5 then return 0 end
redis.call('SET', KEYS[1], '1', 'EX', ARGV[1])
if redis.call('INCR', KEYS[2]) == 1 then redis.call('EXPIRE', KEYS[2], 86400) end
return 1
"""


class InvalidRecoveryLink(Exception):
    pass


def digest(code):
    return sha256(code.encode()).hexdigest()


def new_code():
    return token_urlsafe(32)


def request_ip(request):
    try:
        peer = ip_address(request.META.get("REMOTE_ADDR", ""))
    except ValueError:
        return "0.0.0.0"
    networks = tuple(
        ip_network(value) for value in settings.AUTH_RECOVERY_PROXY_NETWORKS
    )
    hops = request.META.get("HTTP_X_FORWARDED_FOR", "").split(",")
    for hop in reversed(hops[-20:]):
        if not any(peer in network for network in networks):
            break
        try:
            peer = ip_address(hop.strip())
        except ValueError:
            break
    return str(peer)


def _key(kind, value):
    return f"stockflow:recovery:{kind}:{salted_hmac('stockflow.recovery.limit', value).hexdigest()}"


def _redis():
    return Redis.from_url(
        settings.AUTH_RECOVERY_REDIS_URL, socket_connect_timeout=2, socket_timeout=2
    )


def rate_limit_ip(ip, operation="send"):
    address = ip_address(ip)
    bucket = (
        str(ip_network((address, 64), strict=False))
        if address.version == 6
        else str(address)
    )
    with _redis() as connection:
        return max(0, connection.eval(_INCREMENT, 1, _key(operation, bucket), 900, 10))


def address_admitted(email):
    with _redis() as connection:
        return bool(
            connection.eval(
                _ADMIT_ADDRESS,
                2,
                _key("cooldown", email),
                _key("day", email),
                settings.AUTH_RECOVERY_RESEND_SECONDS,
            )
        )


def public_origin():
    if settings.AUTH_PUBLIC_ORIGIN:
        return settings.AUTH_PUBLIC_ORIGIN
    return "http://localhost:8000" if settings.DEBUG and settings.LOOPBACK_ONLY else ""


def return_path(client):
    if client not in CLIENTS:
        client = "console"
    return f"/account/return/{client}/"


def account_client(user):
    if user.is_superuser:
        return "console"
    return "agent" if user.role == "AGENT" else "admin"


def queue_recovery(email, client, ip, *, target_user_id=None):
    if not address_admitted(email):
        return
    RecoveryDelivery.objects.create(
        email=email,
        client=client,
        client_ip=ip,
        target_user_id=target_user_id,
    )


def send_link(email, subject, action, url):
    if (
        send_mail(
            f"StockFlow — {subject}",
            f"{action}\n\n{url}\n\nThis link expires in 30 minutes. "
            "If you didn't request it, you can ignore this email.",
            None,
            [email],
            fail_silently=False,
        )
        != 1
    ):
        raise RuntimeError("Recovery email was not accepted for delivery")


def issue_django_code(user):
    code = new_code()
    previously_selected_email = user.email
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        if (
            user.firebase_uid
            or not account_enabled(user)
            or not user.has_usable_password()
            or user.email != previously_selected_email
        ):
            raise InvalidRecoveryLink()
        PasswordResetToken.objects.create(
            user=user,
            token=digest(code),
            email_snapshot=user.email,
            auth_generation=user.auth_generation,
            expires_at=timezone.now() + LINK_LIFETIME,
        )
    return code, user.email


def deliver_once(delivery_id):
    claimed = RecoveryDelivery.objects.filter(pk=delivery_id, claimed_at=None).update(
        claimed_at=timezone.now()
    )
    if not claimed:
        return
    row = RecoveryDelivery.objects.get(pk=delivery_id)
    result = "suppressed"
    try:
        if row.created_at + LINK_LIFETIME <= timezone.now():
            return
        user = get_email_account(row.email)
        if (
            not user
            or not account_enabled(user)
            or (row.target_user_id and row.target_user_id != user.pk)
        ):
            return
        origin = public_origin()
        if not origin:
            result = "failed"
            return
        if not settings.FIREBASE_AUTH_ENABLED:
            result = "failed"
            return

        if not user.firebase_uid:
            return

        if user.firebase_sync_pending:
            return

        firebase_identity.send_reset(
            user,
            origin + return_path(row.client),
            row.client_ip,
        )

        result = "sent"
    except (InvalidRecoveryLink, firebase_identity.FirebaseRejected):
        pass
    except Exception:
        # Provider exceptions can contain addresses or transport details. A
        # timeout after submission is ambiguous, so never send the same job again.
        result = "failed"
        logger.warning(
            "Password recovery delivery failed",
            extra={"recovery_delivery_id": delivery_id},
        )
    finally:
        RecoveryDelivery.objects.filter(pk=delivery_id).update(
            email="", client_ip=None, result=result
        )


def _eligible_code(entry, user):
    return bool(
        entry
        and not entry.used
        and entry.expires_at > timezone.now()
        and entry.email_snapshot == user.email
        and entry.auth_generation == user.auth_generation
        and not user.firebase_uid
        and account_enabled(user)
    )


def code_is_valid(code):
    entry = (
        PasswordResetToken.objects.select_related("user__brand")
        .filter(token=digest(code))
        .first()
    )
    return bool(entry and _eligible_code(entry, entry.user))


@transaction.atomic
def reset_password(code, password):
    value = digest(code)
    user_id = (
        PasswordResetToken.objects.filter(token=value)
        .values_list("user_id", flat=True)
        .first()
    )
    user = (
        User.objects.select_for_update().filter(pk=user_id).first() if user_id else None
    )
    entry = PasswordResetToken.objects.filter(token=value).first() if user else None
    if not _eligible_code(entry, user):
        raise InvalidRecoveryLink()
    validate_recovery_password(password, user)
    user.set_password(password)
    user.save(update_fields=["password"])
    PasswordResetToken.objects.filter(user=user, used=False).update(used=True)


def validate_recovery_password(password, user):
    from django.core.exceptions import ValidationError

    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise ValidationError(
            f"Use between {MIN_PASSWORD_LENGTH} and {MAX_PASSWORD_LENGTH} characters."
        )
    validate_password(password, user=user)


def schedule_brand_identity_sync(brand_id):
    from django.db.models import F

    membership = User.objects.filter(brand_id=brand_id, is_superuser=False)
    membership.update(auth_generation=F("auth_generation") + 1)
    membership.filter(firebase_uid__isnull=False).update(firebase_sync_pending=True)
