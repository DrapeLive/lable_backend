"""Synthetic, revision-bound reminders and escalation on the diagnostic outbox."""

from datetime import timedelta
from itertools import islice

from django.conf import settings
from django.db import transaction

from apps.business.datasets import operating_context
from apps.business.historical_ownership import canonical_digest
from apps.business.models import Brand
from apps.notification.models import DeviceToken, PushSubscription

from .incident_models import DiagnosticAcknowledgment, DiagnosticDelivery, DiagnosticNotice
from .incidents import active_incident_admins, require_incident_fixture, selected_scope


CHANNELS = {"FCM": DeviceToken, "WEB": PushSubscription}
POLICY_FIELDS = {"version", "reasons", "severity", "channels", "reminder_seconds", "reminder_count",
                 "escalation_seconds", "reminder_admins", "escalation_admins"}


def scoped_policy(brand_id, workspace_revision):
    policies = settings.TALLY_SYNTHETIC_INCIDENT_NOTICE_POLICIES
    if not isinstance(policies, dict):
        return "UNAVAILABLE", None
    policy = policies.get((brand_id, workspace_revision))
    if policy is None or policy is False:
        return "DISABLED", None
    if not isinstance(policy, dict) or policy.keys() != POLICY_FIELDS:
        return "UNAVAILABLE", None
    for key in ("reminder_admins", "escalation_admins"):
        ids = policy[key]
        if not isinstance(ids, (tuple, list)) or not 1 <= len(ids) <= 25 or any(
            type(pk) is not int or not 0 < pk < 2**63 for pk in ids
        ) or len(set(ids)) != len(ids):
            return "UNAVAILABLE", None
    reasons, channels = policy["reasons"], policy["channels"]
    version = policy["version"]
    delay, count, escalation = policy["reminder_seconds"], policy["reminder_count"], policy["escalation_seconds"]
    if (not isinstance(version, str) or not 1 <= len(version.strip()) <= 40 or len(version) > 40
            or policy["severity"] != "blocking"
            or not isinstance(reasons, (tuple, list)) or not reasons
            or any(not isinstance(reason, str) or reason not in settings.TALLY_SYNTHETIC_INCIDENT_ALERT_REASONS
                   for reason in reasons)
            or not isinstance(channels, (tuple, list)) or not channels
            or any(not isinstance(channel, str) or channel not in CHANNELS for channel in channels)
            or len(set(channels)) != len(channels)
            or any(type(value) is not int for value in (delay, count, escalation))
            or not 1 <= count <= 5 or not 1 <= delay <= 86400
            or not delay * count < escalation <= 604800
            or set(policy["reminder_admins"]).intersection(policy["escalation_admins"])):
        return "UNAVAILABLE", None
    return "CONFIGURED", policy


def plan_notices(revision):
    incident = revision.incident
    _, policy = scoped_policy(incident.brand_id, incident.workspace_revision)
    if (not policy or revision.transition not in ("OPENED", "CHANGED")
            or incident.severity != policy["severity"] or incident.reason not in policy["reasons"]):
        return
    digest = canonical_digest(policy)
    stages = [
        ("REMINDER", sequence, policy["reminder_seconds"] * sequence)
        for sequence in range(1, policy["reminder_count"] + 1)
    ]
    stages.append(("ESCALATION", 1, policy["escalation_seconds"]))
    DiagnosticNotice.objects.bulk_create([
        DiagnosticNotice(revision=revision, policy_digest=digest, policy_version=policy["version"],
                         stage=stage, sequence=sequence, ready_at=revision.observed_at + timedelta(seconds=delay))
        for stage, sequence, delay in stages
    ])


def current_notice_policy(notice):
    incident = notice.revision.incident
    _, policy = scoped_policy(incident.brand_id, incident.workspace_revision)
    if policy and canonical_digest(policy) == notice.policy_digest:
        return policy
    return None


def recipient_cohort(policy, stage):
    return policy["reminder_admins" if stage == "REMINDER" else "escalation_admins"]


def materialize_notice(pk, now):
    require_incident_fixture()
    brand_id = DiagnosticNotice.objects.values_list("revision__incident__brand_id", flat=True).filter(pk=pk).first()
    if brand_id is None:
        return False
    with transaction.atomic():
        Brand.objects.select_for_update().only("pk").get(pk=brand_id)
        notice = DiagnosticNotice.objects.select_for_update(of=("self",)).select_related("revision__incident").filter(
            pk=pk, state="PENDING", ready_at__lte=now,
        ).first()
        if notice is None:
            return False
        incident = notice.revision.incident
        context = operating_context(brand_id)
        technical = selected_scope(brand_id, context) if context.revision == incident.workspace_revision else None
        policy = current_notice_policy(notice)
        if (incident.state != "OPEN" or incident.revision != notice.revision.number
                or not technical or technical.pk != incident.connection_id or context.dataset_id != incident.dataset_id):
            notice.state = "SUPERSEDED"
        elif not policy:
            notice.state = "POLICY_CHANGED"
        else:
            users = active_incident_admins(brand_id).filter(pk__in=recipient_cohort(policy, notice.stage))
            if notice.stage == "REMINDER":
                users = users.exclude(pk__in=DiagnosticAcknowledgment.objects.filter(
                    revision=notice.revision,
                ).values("actor_id"))
            count = 0
            for channel in policy["channels"]:
                endpoints = CHANNELS[channel].objects.filter(
                    user__in=users, created_at__lte=notice.revision.observed_at,
                    updated_at__lte=notice.revision.observed_at,
                ).values_list("pk", "user_id", "updated_at").iterator(chunk_size=300)
                while batch := list(islice(endpoints, 300)):
                    DiagnosticDelivery.objects.bulk_create([
                        DiagnosticDelivery(revision=notice.revision, notice=notice, recipient_id=user_id,
                                           channel=channel, endpoint_id=endpoint, endpoint_version=version,
                                           ready_at=now) for endpoint, user_id, version in batch
                    ])
                    count += len(batch)
            notice.state = "QUEUED" if count else "SUPPRESSED"
        notice.save(update_fields=["state"])
        return True
