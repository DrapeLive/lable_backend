"""Fenced per-endpoint delivery using the existing notification transports."""

from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Exists
from django.utils import timezone
from pywebpush import WebPushException

from apps.business.datasets import operating_context
from apps.notification import tasks as push
from apps.notification.models import DeviceToken, PushSubscription

from .incident_models import DiagnosticAcknowledgment, DiagnosticDelivery
from .incident_notices import current_notice_policy, recipient_cohort
from .incidents import active_incident_admins, require_incident_fixture
from .operating_scope import operational_connections


RETRY = (15, 60, 300, 900)
LEASE = timedelta(minutes=3)
MAX_ATTEMPTS = len(RETRY) + 1
DUE = ("PENDING", "RETRY", "PROCESSING")


def claim_delivery():
    now = timezone.now()
    with transaction.atomic():
        eligible = DiagnosticDelivery.objects.filter(state__in=DUE, ready_at__lte=now).order_by("ready_at", "pk")
        delivery = eligible.select_related("revision__incident", "notice").select_for_update(
            of=("self",), skip_locked=connection.features.has_select_for_update_skip_locked,
        ).first()
        if delivery is None:
            return None
        if delivery.state == "PROCESSING" and delivery.send_started:
            delivery.ambiguous = True
        _, terminal, failure = authorized_endpoint(delivery)
        if terminal:
            delivery.state, delivery.finished_at, delivery.claim = terminal, now, None
            delivery.failure = failure
        elif delivery.attempts >= MAX_ATTEMPTS:
            delivery.state, delivery.finished_at, delivery.claim = "EXHAUSTED", now, None
            delivery.failure = "claim_expired_unknown" if delivery.ambiguous else "claim_expired"
        else:
            delivery.state, delivery.ready_at, delivery.claim = "PROCESSING", now + LEASE, uuid4()
            delivery.attempts += 1
            delivery.send_started = False
        delivery.save(update_fields=["state", "ready_at", "claim", "attempts", "ambiguous", "failure",
                                     "finished_at", "send_started"])
        return delivery.pk, delivery.claim


def authorized_endpoint(delivery):
    incident = delivery.revision.incident
    if delivery.revision.number != incident.revision or incident.state != "OPEN":
        return None, "SUPERSEDED", "incident_changed"
    context = operating_context(incident.brand_id)
    if context.revision != incident.workspace_revision or context.dataset_id != incident.dataset_id:
        return None, "SUPERSEDED", "workspace_changed"
    technical = operational_connections(incident.brand_id, context=context).filter(pk=incident.connection_id)
    admins = active_incident_admins(incident.brand_id).filter(pk=delivery.recipient_id)
    model = DeviceToken if delivery.channel == "FCM" else PushSubscription
    endpoint = model.objects.filter(Exists(technical), pk=delivery.endpoint_id, user__in=admins).first()
    if endpoint is None:
        if not technical.exists():
            return None, "SUPERSEDED", "workspace_changed"
        if not admins.exists():
            return None, "REVOKED", "recipient_access_changed"
    if notice := delivery.notice:
        policy = current_notice_policy(notice)
        if (notice.revision_id != delivery.revision_id or notice.state != "QUEUED" or not policy
                or delivery.channel not in policy["channels"]
                or delivery.recipient_id not in recipient_cohort(policy, notice.stage)):
            return None, "SUPPRESSED", "notice_policy_changed"
        if notice.stage == "REMINDER" and DiagnosticAcknowledgment.objects.filter(
            revision_id=delivery.revision_id, actor_id=delivery.recipient_id,
        ).exists():
            return None, "SUPPRESSED", "revision_acknowledged"
    if endpoint is None or (delivery.endpoint_version and endpoint.updated_at != delivery.endpoint_version):
        return None, "SUPPRESSED", "endpoint_changed"
    return endpoint, None, None


def prepare_send(pk, claim):
    with transaction.atomic():
        row = DiagnosticDelivery.objects.select_for_update(of=("self",)).filter(
            pk=pk, state="PROCESSING", claim=claim, ready_at__gt=timezone.now(), send_started=False,
        ).select_related("revision__incident", "notice").first()
        if row is None:
            return None
        endpoint, terminal, failure = authorized_endpoint(row)
        if terminal:
            finish_delivery(pk, claim, terminal, failure)
            return None
        row.send_started = True
        row.save(update_fields=["send_started"])
        return row, endpoint


def finish_delivery(pk, claim, state, failure="", *, ambiguous=False, expired_endpoint=None):
    now = timezone.now()
    with transaction.atomic():
        row = DiagnosticDelivery.objects.select_for_update().filter(
            pk=pk, state="PROCESSING", claim=claim, ready_at__gt=now,
        ).first()
        if row is None:
            return False
        row.ambiguous |= ambiguous
        row.failure, row.claim = failure, None
        if state == "RETRY" and row.attempts < MAX_ATTEMPTS:
            row.state, row.ready_at = "RETRY", now + timedelta(seconds=RETRY[row.attempts - 1])
        else:
            row.state, row.finished_at = "EXHAUSTED" if state == "RETRY" else state, now
        row.save(update_fields=["state", "ready_at", "claim", "ambiguous", "failure", "finished_at"])
        if expired_endpoint is not None:
            # A rotation or transfer during the external request must preserve the new subscription.
            type(expired_endpoint).objects.filter(pk=expired_endpoint.pk, user_id=row.recipient_id,
                updated_at=expired_endpoint.updated_at).delete()
        return True


def transport(delivery, endpoint):
    incident = delivery.revision.incident
    title = "StockFlow accounting issue"
    body = "An accounting issue requires attention. Open the app to review."
    payload = {"screen": "tally_incident", "incident_id": str(incident.pk),
               "notification_id": f"{incident.pk}:{delivery.revision.number}"}
    if delivery.notice_id:
        payload["notification_id"] += f":{delivery.notice_id}"
    if delivery.channel == "FCM":
        app = push._get_fcm_app()
        if not app:
            return "RETRY", "transport_unavailable", False, False
        try:
            push.submit_fcm(app, endpoint.token, title, body, payload)
        except Exception as error:
            code = str(getattr(error, "code", "")).upper()
            if type(error).__name__ == "UnregisteredError" or code in {
                "UNREGISTERED", "MESSAGING/REGISTRATION-TOKEN-NOT-REGISTERED",
            }:
                return "PERMANENT", "endpoint_invalid", False, True
            if code in {"INVALID_ARGUMENT", "PERMISSION_DENIED", "UNAUTHENTICATED", "NOT_FOUND"}:
                return "PERMANENT", "transport_rejected", False, False
            return "RETRY", "transport_uncertain", True, False
    else:
        if not settings.PRIVATE_VAPID_KEY:
            return "RETRY", "transport_unavailable", False, False
        try:
            push.submit_web_push(endpoint, title, body, payload, timeout=10)
        except WebPushException as error:
            status = error.response.status_code if error.response is not None else None
            if status in (404, 410):
                return "PERMANENT", "endpoint_invalid", False, True
            if status and 400 <= status < 500 and status not in (408, 429):
                return "PERMANENT", "transport_rejected", False, False
            return "RETRY", "transport_uncertain", status in (None, 408), False
        except Exception:
            return "RETRY", "transport_uncertain", True, False
    return "ACCEPTED", "", False, False


def deliver_next():
    require_incident_fixture()
    if connection.in_atomic_block:
        raise RuntimeError("Diagnostic push requires a connection outside database transactions.")
    claimed = claim_delivery()
    if claimed is None:
        return False
    pk, claim = claimed
    if claim and (prepared := prepare_send(pk, claim)):
        row, endpoint = prepared
        state, failure, ambiguous, invalid = transport(row, endpoint)
        finish_delivery(pk, claim, state, failure, ambiguous=ambiguous, expired_endpoint=endpoint if invalid else None)
    return True
