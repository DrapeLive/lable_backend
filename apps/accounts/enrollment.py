from uuid import uuid4

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db import transaction
from django.utils import timezone

from . import firebase_identity
from .models import FirebaseEmailChange, FirebaseEnrollment, PasswordResetToken, User
from .recovery import (
    LINK_LIFETIME, InvalidRecoveryLink, account_client, account_enabled, digest, get_email_account, new_code,
    public_origin, send_link, validate_recovery_password,
)


def issue_enrollment(user):
    if not settings.FIREBASE_ENROLLMENT_ENABLED:
        raise ValidationError("Firebase enrollment is disabled.")
    validate_email(user.email)
    code = new_code()
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        match = get_email_account(user.email)
        if not match or match.pk != user.pk or user.firebase_uid or not user.has_usable_password() or not account_enabled(user):
            raise ValidationError("Only active, eligible accounts with a unique current email can enroll.")
        enrollment = FirebaseEnrollment.objects.filter(user=user).first()
        if enrollment and enrollment.email.casefold() != user.email.casefold():
            # A disabled Firebase account may have been created during a prior
            # attempt. Never reuse that reservation with a different address.
            raise ValidationError("The reserved enrollment address has changed. Reconcile the prior enrollment.")
        if enrollment and enrollment.expires_at > timezone.now():
            return False
        FirebaseEnrollment.objects.update_or_create(user=user, defaults={
            "uid": enrollment.uid if enrollment else f"sf_{uuid4().hex}",
            "email": user.email, "proof_digest": digest(code), "auth_generation": user.auth_generation,
            "expires_at": timezone.now() + LINK_LIFETIME,
        })
    try:
        send_link(user.email, "Activate your StockFlow sign-in", "Confirm your email and set your new password.",
                  f"{public_origin()}/account/activate/#{code}")
    except Exception:
        FirebaseEnrollment.objects.filter(user=user, proof_digest=digest(code)).update(expires_at=timezone.now())
        raise firebase_identity.FirebaseUnavailable() from None
    return True


@transaction.atomic
def complete_enrollment(code, current_password, new_password):
    if not settings.FIREBASE_ENROLLMENT_ENABLED:
        raise InvalidRecoveryLink()
    value = digest(code)
    user_id = FirebaseEnrollment.objects.filter(proof_digest=value).values_list("user_id", flat=True).first()
    user = User.objects.select_for_update().filter(pk=user_id).first() if user_id else None
    if not user:
        raise InvalidRecoveryLink()
    entry = FirebaseEnrollment.objects.filter(proof_digest=value, user=user).first()
    if (
        not entry or entry.completed_at or entry.expires_at <= timezone.now() or user.firebase_uid
        or entry.auth_generation != user.auth_generation or user.email != entry.email
        or not account_enabled(user) or not check_password(current_password, user.password)
    ):
        raise InvalidRecoveryLink()
    match = get_email_account(user.email)
    if not match or match.pk != user.pk:
        raise InvalidRecoveryLink()
    validate_recovery_password(new_password, user)
    remote = firebase_identity.get_user(entry.uid)
    if remote is None:
        firebase_identity.create_disabled(entry.uid, entry.email, new_password)
    elif remote.disabled and remote.email_verified and (remote.email or "").casefold() == entry.email.casefold():
        # A prior attempt could have created the reserved disabled account
        # before its Django transaction rolled back.
        firebase_identity.update_user(entry.uid, password=new_password)
    else:
        raise firebase_identity.FirebaseRejected()
    User.objects.filter(pk=user.pk).update(
        firebase_uid=entry.uid, firebase_sync_pending=True, password=make_password(None),
        auth_generation=user.auth_generation + 1,
    )
    entry.completed_at = timezone.now()
    entry.save(update_fields=["completed_at"])
    PasswordResetToken.objects.filter(user=user, used=False).update(used=True)
    return user.pk, account_client(user)


def issue_email_change(user, email):
    validate_email(email)
    email = email.strip().lower()
    if not user.firebase_uid or user.firebase_sync_pending or not account_enabled(user):
        raise ValidationError("This account cannot change its sign-in email right now.")
    if User.objects.filter(email__iexact=email).exists():
        raise ValidationError("Choose a different email address.")
    code = new_code()
    with transaction.atomic():
        user = User.objects.select_for_update().get(pk=user.pk)
        pending = FirebaseEmailChange.objects.filter(user=user).first()
        if user.firebase_sync_pending or (pending and pending.expires_at > timezone.now()):
            raise ValidationError("There is already an email change in progress.")
        FirebaseEmailChange.objects.update_or_create(user=user, defaults={
            "email": email, "proof_digest": digest(code), "auth_generation": user.auth_generation,
            "expires_at": timezone.now() + LINK_LIFETIME, "verified_at": None,
        })
    try:
        send_link(email, "Confirm your new StockFlow email", "Confirm this email as your StockFlow sign-in address.",
                  f"{public_origin()}/account/email/change/#{code}")
    except Exception:
        FirebaseEmailChange.objects.filter(user=user, proof_digest=digest(code)).update(expires_at=timezone.now())
        raise firebase_identity.FirebaseUnavailable() from None


@transaction.atomic
def complete_email_change(code, current_password):
    value = digest(code)
    user_id = FirebaseEmailChange.objects.filter(proof_digest=value).values_list("user_id", flat=True).first()
    user = User.objects.select_for_update().filter(pk=user_id).first() if user_id else None
    if not user:
        raise InvalidRecoveryLink()
    entry = FirebaseEmailChange.objects.filter(user=user, proof_digest=value).first()
    if (
        not entry or entry.verified_at or entry.expires_at <= timezone.now() or not user.firebase_uid
        or entry.auth_generation != user.auth_generation or not account_enabled(user)
        or User.objects.filter(email__iexact=entry.email).exists()
    ):
        raise InvalidRecoveryLink()
    try:
        firebase_identity.authenticate_password(user, current_password)
    except firebase_identity.FirebaseRejected:
        raise InvalidRecoveryLink() from None
    entry.verified_at = timezone.now()
    entry.save(update_fields=["verified_at"])
    User.objects.filter(pk=user.pk).update(firebase_sync_pending=True, auth_generation=user.auth_generation + 1)
    return user.pk, account_client(user)


@transaction.atomic
def sync_firebase_account(user_id):
    user = User.objects.select_for_update().filter(
        pk=user_id, firebase_uid__isnull=False, firebase_sync_pending=True,
    ).first()
    if not user:
        return
    change = FirebaseEmailChange.objects.filter(user=user, verified_at__isnull=False).first()
    target_email = change.email if change else user.email
    remote = firebase_identity.get_user(user.firebase_uid)
    if not remote or (remote.email or "").casefold() not in {user.email.casefold(), target_email.casefold()}:
        raise firebase_identity.FirebaseRejected()
    if change and User.objects.filter(email__iexact=target_email).exclude(pk=user.pk).exists():
        raise firebase_identity.FirebaseRejected()
    fields = {"disabled": not account_enabled(user)}
    if change:
        fields.update(email=target_email, email_verified=True)
    firebase_identity.update_user(user.firebase_uid, **fields)
    firebase_identity.revoke(user.firebase_uid)
    User.objects.filter(pk=user.pk).update(email=target_email, firebase_sync_pending=False)
    if change:
        change.delete()
