import json
import logging
from celery import shared_task
from django.conf import settings
from pywebpush import WebPushException, webpush
from .models import DeviceToken, PushSubscription
from .order_notifications import AGENT_ORDER_PLACED, AGENT_ORDER_TITLE, designated_order_admin_id

logger = logging.getLogger(__name__)

def submit_web_push(subscription, title, body, data, *, urgency="high", ttl=86400, timeout=None):
    return webpush(
        subscription_info={
            "endpoint": subscription.endpoint,
            "keys": {"p256dh": subscription.p256dh, "auth": subscription.auth},
        },
        data=json.dumps({"title": title, "body": body, **(data or {})}),
        vapid_private_key=settings.PRIVATE_VAPID_KEY,
        vapid_claims={"sub": "mailto:muhammedmuflih9605@gmail.com"},
        ttl=ttl,
        headers={"Urgency": urgency},
        **({"timeout": timeout} if timeout is not None else {}),
    )


def submit_fcm(app, token, title, body, data):
    from firebase_admin import messaging

    message = messaging.Message(
        notification=messaging.Notification(title=title, body=body),
        data=data or None,
    )
    message.token = token
    return messaging.send(message, app=app)


def _eligible_recipient(user_id, commercial_notice, title="", data=None):
    data = data or {}
    if commercial_notice is None:
        return not (data.get("order_id") or title in (
            "New Customer", "New Order", AGENT_ORDER_TITLE, "Order Placed", "Draft Discarded", "Order Dispatched",
            "Order Partially Dispatched", "Items Out of Stock", "Stock Alert",
        ))
    from django.contrib.auth import get_user_model
    from apps.business.datasets import actor_context
    from apps.orders.models import Order

    user = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if user is None or user.brand_id != commercial_notice["brand_id"]:
        return False
    context = actor_context(user)
    if not context.available or context.dataset_id != commercial_notice["dataset_id"]:
        return False
    if context.provenance != commercial_notice.get("workspace_revision"):
        return False
    if data.get("event") == AGENT_ORDER_PLACED or title == AGENT_ORDER_TITLE:
        from apps.orders.views import readable_orders, tenant_orders

        return (
            designated_order_admin_id(user.brand_id) == user.pk
            and data.get("recipient_user_id") == str(user.pk)
            and data.get("brand_id") == str(user.brand_id)
            and data.get("order_id") == str(commercial_notice.get("order_id"))
            and readable_orders(user, tenant_orders(user)).exclude(status="DRAFT").filter(
                pk=commercial_notice.get("order_id"),
            ).exists()
        )
    if user.role == "ADMIN":
        return True
    if user.role != "AGENT" or not getattr(user, "agent", None) or not user.agent.is_active:
        return False
    order_id = commercial_notice.get("order_id")
    if commercial_notice.get("removed"):
        return user.agent.pk == commercial_notice.get("agent_id")
    return bool(order_id and Order.objects.filter(
        pk=order_id, agent__user=user, dataset_id=context.dataset_id,
    ).exists())


@shared_task(bind=True)
def send_push_to_user(self, user_id, title, body, urgency="high", ttl=86400, data=None, commercial_notice=None):
    if not _eligible_recipient(user_id, commercial_notice, title, data):
        return
    subscribers = PushSubscription.objects.filter(user_id=user_id)

    if not subscribers.exists():
        logger.warning(f"[PushTask] No subscription for user {user_id} — skipping")
        return

    for sub in subscribers:
        try:
            submit_web_push(sub, title, body, data, urgency=urgency, ttl=ttl)
            logger.info(f"[PushTask] Sent push to user {user_id} sub={sub.id} (urgency={urgency})")
        except WebPushException as e:
            response = e.response
            if response is not None:
                logger.error(
                    f"[PushTask] Push rejected (user={user_id}, sub={sub.id}) "
                    f"status={response.status_code}"
                )
                if response.status_code in (404, 410):
                    logger.warning(
                        f"[PushTask] Expired subscription (user={user_id}, sub={sub.id}) — deleting"
                    )
                    sub.delete()
            else:
                logger.error(
                    f"[PushTask] WebPush failed (no response) for user {user_id} sub={sub.id}"
                )
        except Exception as e:
            logger.error("[PushTask] Failed user_id=%s subscription_id=%s error_type=%s", user_id, sub.id, type(e).__name__)


_FCM_APP = None


def _get_fcm_app():
    """Lazily initialise the Firebase Admin app.

    Returns None when FCM is not configured so dispatch stays best-effort.
    """
    global _FCM_APP
    if _FCM_APP is not None:
        return _FCM_APP

    credential_path = getattr(settings, "FIREBASE_CREDENTIALS", None)
    if not credential_path:
        logger.warning("[FCMTask] FIREBASE_CREDENTIALS not set — FCM disabled")
        return None

    try:
        import firebase_admin
        from firebase_admin import credentials

        _FCM_APP = firebase_admin.initialize_app(
            credentials.Certificate(credential_path),
            name="push-notifications",
        )
        logger.info("[FCMTask] Firebase Admin initialised")
    except Exception as error:
        logger.warning("[FCMTask] Firebase initialization failed error_type=%s", type(error).__name__)
    return _FCM_APP or None


@shared_task(bind=True, autoretry_for=(), max_retries=0)
def send_fcm_to_user(self, user_id, title, body, data=None, commercial_notice=None):
    """Send a push notification to every registered device of ``user_id``.

    Best-effort: when FCM is not configured or a token is stale/revoked we
    log and skip/delete rather than raising to the caller.
    """
    if not _eligible_recipient(user_id, commercial_notice, title, data):
        return
    app = _get_fcm_app()
    if app is None:
        return

    tokens = list(
        DeviceToken.objects.filter(user_id=user_id).values_list("token", "id", "updated_at")
    )
    if not tokens:
        logger.info(f"[FCMTask] No device tokens for user {user_id} — skipping")
        return

    try:
        from firebase_admin import messaging
    except Exception:
        logger.exception("[FCMTask] firebase_admin unavailable — FCM disabled")
        return

    for token, token_id, updated_at in tokens:
        registered = DeviceToken.objects.filter(pk=token_id, user_id=user_id, token=token)
        if not registered.exists():
            continue
        try:
            submit_fcm(app, token, title, body, data)
            logger.info(f"[FCMTask] Sent to user {user_id} token_id={token_id}")
        except Exception as e:
            code = getattr(e, "code", None)
            unregistered = isinstance(e, getattr(messaging, "UnregisteredError", ())) or code in (
                "UNREGISTERED", "messaging/registration-token-not-registered",
            )
            invalid_token = code in ("INVALID_ARGUMENT", "messaging/invalid-argument") and (
                "not a valid fcm registration token" in str(e).lower()
            )
            if unregistered or invalid_token:
                logger.warning(
                    f"[FCMTask] Stale device token (user={user_id}, token_id={token_id}) — deleting"
                )
                registered.filter(updated_at=updated_at).delete()
            else:
                logger.error("[FCMTask] Send failed user_id=%s device_id=%s error_type=%s", user_id, token_id, type(e).__name__)


# Register the outbox delivery task when Celery discovers notification tasks.
from . import whatsapp  # noqa: E402,F401
