import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from .enrollment import sync_firebase_account
from .models import PasswordResetToken, RecoveryDelivery, User
from .recovery import deliver_once


logger = logging.getLogger(__name__)


@shared_task(ignore_result=True)
def deliver_recovery(delivery_id):
    deliver_once(delivery_id)


@shared_task(ignore_result=True)
def process_account_recovery():
    pending = RecoveryDelivery.objects.filter(claimed_at=None).order_by("pk").values_list("pk", flat=True)[:100]
    for delivery_id in pending:
        deliver_recovery.delay(delivery_id)
    expired = timezone.now() - timedelta(hours=1)
    RecoveryDelivery.objects.filter(claimed_at__lt=expired, result="").update(email="", client_ip=None, result="failed")
    RecoveryDelivery.objects.filter(created_at__lt=timezone.now() - timedelta(days=7)).delete()
    PasswordResetToken.objects.filter(expires_at__lte=timezone.now()).delete()
    if settings.FIREBASE_AUTH_ENABLED:
        dirty = User.objects.filter(firebase_uid__isnull=False, firebase_sync_pending=True).order_by("pk")
        for user_id in dirty.values_list("pk", flat=True)[:100]:
            try:
                sync_firebase_account(user_id)
            except Exception:
                logger.warning("Firebase account reconciliation failed", extra={"stockflow_user_id": user_id})
