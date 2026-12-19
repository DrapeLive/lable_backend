"""Bounded retries of persisted diagnostic work and delivery intents."""

import logging
from datetime import timedelta

from celery import shared_task
from django.utils import timezone

from .incident_delivery import deliver_next
from .incident_models import DiagnosticNotice, DiagnosticWork
from .incident_notices import materialize_notice
from .incidents import WORK_PASS, consume_work, incidents_enabled, require_incident_fixture, seed_sweeps


logger = logging.getLogger(__name__)


@shared_task
def evaluate_diagnostic_work(work_id):
    if not incidents_enabled():
        return False
    return consume_work(work_id)


@shared_task
def recover_diagnostic_incidents():
    if not incidents_enabled():
        return {"work": 0, "deliveries": 0}
    require_incident_fixture()
    seed_sweeps()
    due = list(DiagnosticWork.objects.filter(available_at__lte=timezone.now()).order_by(
        "available_at", "pk",
    ).values_list("pk", "version")[:WORK_PASS])
    work, deliveries = 0, 0
    for pk, version in due:
        try:
            work += bool(consume_work(pk))
        except Exception as exc:
            now = timezone.now()
            DiagnosticWork.objects.filter(pk=pk, version=version).update(
                available_at=now + timedelta(minutes=1), last_failure_at=now,
            )
            logger.warning("Diagnostic evaluation failed id=%s error_type=%s", pk, type(exc).__name__)
    now = timezone.now()
    scheduled = 0
    for pk in list(DiagnosticNotice.objects.filter(state="PENDING", ready_at__lte=now).order_by(
        "ready_at", "pk",
    ).values_list("pk", flat=True)[:WORK_PASS]):
        try:
            scheduled += materialize_notice(pk, now)
        except Exception as exc:
            logger.warning("Diagnostic notice evaluation failed id=%s error_type=%s", pk, type(exc).__name__)
    for _ in range(WORK_PASS):
        try:
            if not deliver_next():
                break
            deliveries += 1
        except Exception as exc:
            logger.warning("Diagnostic delivery was interrupted error_type=%s", type(exc).__name__)
            break
    result = {"work": work, "deliveries": deliveries}
    if scheduled:
        result["notices"] = scheduled
    return result
