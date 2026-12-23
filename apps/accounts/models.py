from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.contrib.auth.models import AbstractUser
from django.core.exceptions import ValidationError
from django.db import models, router, transaction

from .staff_access import empty_permissions

_SECURITY_FIELDS = {"password", "email", "is_active", "role", "brand_id", "business", "is_superuser", "is_staff"}


class User(AbstractUser):
    ROLE_CHOICES = (("SUPER_ADMIN", "Super admin"), ("ADMIN", "Admin"),
                    ("SUB_ADMIN", "Sub-admin"), ("AGENT", "Agent"))
    BUSINESS_CHOICES = (
        ("gents", "Gents"),
        ("kids", "Kids"),
    )

    email = models.EmailField(unique=True)
    role = models.CharField(max_length=11, choices=ROLE_CHOICES, blank=True)
    business = models.CharField(max_length=10, choices=BUSINESS_CHOICES, blank=True)
    brand = models.ForeignKey(
        "business.Brand",
        related_name="users",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
    )
    display_name = models.CharField(max_length=255, blank=True, default="")
    pin = models.CharField(max_length=128, blank=True, default="")
    subadmin_permissions = models.JSONField(default=empty_permissions, blank=True)
    auth_generation = models.PositiveBigIntegerField(default=0, editable=False)
    firebase_uid = models.CharField(max_length=128, unique=True, null=True, blank=True, editable=False)
    firebase_sync_pending = models.BooleanField(default=False, editable=False)

    def set_pin(self, raw_pin):
        self.pin = make_password(str(raw_pin))

    def check_pin(self, raw_pin):
        return check_password(str(raw_pin), self.pin)

    @classmethod
    def from_db(cls, db, field_names, values):
        instance = super().from_db(db, field_names, values)
        instance._loaded_security = {field: value for field, value in zip(field_names, values) if field in _SECURITY_FIELDS}
        return instance

    def save(self, *args, **kwargs):
        if self.is_superuser:
            self.role = "SUPER_ADMIN"
        fields = kwargs.get("update_fields")
        if self._state.adding or (fields is not None and not (_SECURITY_FIELDS | {"brand"}).intersection(fields)):
            return super().save(*args, **kwargs)

        using = kwargs.get("using") or router.db_for_write(User, instance=self)
        with transaction.atomic(using=using):
            current = User.objects.using(using).select_for_update().filter(pk=self.pk).values(
                *_SECURITY_FIELDS, "auth_generation", "firebase_uid", "firebase_sync_pending",
            ).first()
            if current:
                if fields is None:
                    for name, value in getattr(self, "_loaded_security", {}).items():
                        if self.__dict__.get(name) == value:
                            setattr(self, name, current[name])
                changed = {
                    name for name in _SECURITY_FIELDS
                    if (fields is None or name in fields or (name == "brand_id" and "brand" in fields))
                    and current[name] != getattr(self, name)
                }
                if current["firebase_uid"] and changed.intersection({"email", "password"}):
                    raise ValidationError("Use StockFlow account recovery to change a Firebase credential.")
                self.auth_generation = current["auth_generation"] + bool(changed)
                if fields is None:
                    self.firebase_uid = current["firebase_uid"]
                    self.firebase_sync_pending = current["firebase_sync_pending"]
                if current["firebase_uid"] and changed.intersection({"is_active", "brand_id", "is_superuser"}):
                    self.firebase_sync_pending = True
                    if fields is not None:
                        fields = {*fields, "firebase_sync_pending"}
                if fields is not None and changed:
                    kwargs["update_fields"] = {*fields, "auth_generation"}
            super().save(*args, **kwargs)
            self._loaded_security = {name: self.__dict__[name] for name in _SECURITY_FIELDS if name in self.__dict__}

    def __str__(self):
        return f"{self.username} ({self.role})"


class PasswordResetToken(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="custom_password_reset_tokens",
    )
    token = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used = models.BooleanField(default=False)
    email_snapshot = models.EmailField(blank=True, default="")
    auth_generation = models.PositiveBigIntegerField(default=0)

    class Meta:
        ordering = ["-created_at"]

    def __str__(self):
        return f"Password recovery request {self.pk}"


class RecoveryDelivery(models.Model):
    email = models.EmailField(blank=True)
    client = models.CharField(max_length=12)
    client_ip = models.GenericIPAddressField(null=True)
    target_user_id = models.PositiveBigIntegerField(null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    claimed_at = models.DateTimeField(null=True, db_index=True)
    result = models.CharField(max_length=12, blank=True)


class FirebaseEnrollment(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    uid = models.CharField(max_length=128, unique=True)
    email = models.EmailField()
    proof_digest = models.CharField(max_length=64, unique=True)
    auth_generation = models.PositiveBigIntegerField()
    expires_at = models.DateTimeField()
    completed_at = models.DateTimeField(null=True)


class FirebaseEmailChange(models.Model):
    user = models.OneToOneField(User, on_delete=models.CASCADE)
    email = models.EmailField()
    proof_digest = models.CharField(max_length=64, unique=True)
    auth_generation = models.PositiveBigIntegerField()
    expires_at = models.DateTimeField()
    verified_at = models.DateTimeField(null=True)


class SessionMarker(models.Model):
    key = models.CharField(max_length=64, primary_key=True)
    expires_at = models.PositiveBigIntegerField(db_index=True)
