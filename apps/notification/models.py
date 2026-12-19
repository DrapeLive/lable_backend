from django.db import models

from apps.accounts.models import User


class PushSubscription(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="push_subscriptions",
    )
    endpoint = models.TextField(unique=True)
    p256dh = models.TextField()
    auth = models.TextField()

    user_agent = models.TextField(blank=True, null=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"PushSubscription(user={self.user_id})"


class DeviceToken(models.Model):
    user = models.ForeignKey(
        User,
        on_delete=models.CASCADE,
        related_name="device_tokens",
    )
    token = models.CharField(max_length=4096, unique=True)
    PLATFORM_CHOICES = (
        ("android", "Android"),
        ("ios", "iOS"),
    )
    platform = models.CharField(
        max_length=16, choices=PLATFORM_CHOICES, default="android"
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def __str__(self):
        return f"DeviceToken(user={self.user_id}, platform={self.platform})"


class WhatsAppConfiguration(models.Model):
    brand = models.OneToOneField("business.Brand", on_delete=models.PROTECT)
    phone_number_id = models.CharField(max_length=32, unique=True)
    placed_template = models.CharField(max_length=100)
    dispatched_template = models.CharField(max_length=100)
    language = models.CharField(max_length=12, default="en")
    enabled = models.BooleanField(default=False)


class WhatsAppDelivery(models.Model):
    configuration = models.ForeignKey(WhatsAppConfiguration, on_delete=models.PROTECT)
    customer = models.ForeignKey("customers.Customer", on_delete=models.PROTECT)
    order_id = models.PositiveBigIntegerField()
    event = models.CharField(max_length=12)
    state = models.CharField(max_length=16, default="PENDING", db_index=True)
    provider_id = models.CharField(max_length=200, blank=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["order_id", "event"], name="whatsapp_order_event_once"),
        ]
