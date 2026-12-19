"""Due-work policy and the existing master request's provider/publication fence."""

from datetime import timedelta
from hashlib import sha256
from secrets import compare_digest

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError

from apps.business.datasets import operating_context

from .connection_lifecycle import guid
from .company_observations import credential_fingerprint
from .models import TallyAgent, TallyInvoiceSyncJob, TallyLedgerSyncJob, TallyManagementAudit, TallySyncRequest, TallySyncRun


MINIMUM_SECONDS = {
    "invoice_poll": 30, "ledger_poll": 30, "master": 300, "full_verification": 1800,
    "outstanding": 300, "ledger_balance": 300, "voucher_history": 300,
    "optional_observation": 60, "reconciliation_observation": 60,
}
MAXIMUM_SECONDS = 7 * 24 * 60 * 60
RETRY_SECONDS = (30, 60, 120)
TRANSIENT_READ_FAILURES = {"provider_unavailable", "backend_unavailable"}
READ_FAILURES = TRANSIENT_READ_FAILURES | {
    "identity_mismatch", "malformed_evidence", "unsupported", "reference_changed", "verification_pending",
}


class WorkBlocked(APIException):
    status_code = 409
    default_detail = "Conflicting Tally work is still held."


def validate_intervals(values, supported):
    if not isinstance(values, dict):
        raise ValidationError("A schedule must be a map of operation names to seconds or null.")
    for operation, interval in values.items():
        if operation not in MINIMUM_SECONDS or (interval is not None and operation not in supported):
            raise ValidationError({operation: "This operation has no approved scheduling capability."})
        if interval is not None and (type(interval) is not int or not MINIMUM_SECONDS[operation] <= interval <= MAXIMUM_SECONDS):
            raise ValidationError({operation: "The interval is outside the allowed range."})
    return values


SCHEDULE_ACTION = "ADMIN_TALLY_SCHEDULE"


def approved_intervals(context):
    policies = getattr(settings, "TALLY_SCHEDULE_INTERVALS", {})
    key = f"{context.brand_id}:{context.event_scope}"
    if context.legacy or context.mode != "TALLY" or not context.available:
        return {}
    if not isinstance(policies, dict):
        raise ValidationError("The server scheduling policy is invalid.")
    approved = validate_intervals(policies.get(key, {}), {"master", "invoice_poll", "ledger_poll"})
    if "master" not in approved:
        from .automatic_onboarding import INSTALLED
        from .company_onboarding import active_scope
        from .operating_scope import operational_connections

        technical = operational_connections(context.brand_id, context=context).first()
        if technical and (scope := active_scope(technical)) and scope.get("automatic_contract") == INSTALLED:
            return {**approved, "master": MINIMUM_SECONDS["full_verification"]}
    return approved


def configured_intervals(context):
    base = approved_intervals(context)
    supported = {key for key, value in base.items() if value is not None}
    if not supported:
        return base
    latest = TallyManagementAudit.objects.filter(company_id=context.brand_id, action=SCHEDULE_ACTION,
        connection__dataset_id=context.dataset_id, details__revision=context.provenance,
    ).order_by("-pk").values_list("details__intervals", flat=True).first()
    if not latest:
        return base
    return {**base, **validate_intervals({key: value for key, value in latest.items() if key in supported}, supported)}

def component_diagnostics(connection, context, master):
    from . import actual_financial, financial_capture
    from .models import TallyOutstandingSnapshot

    result = {"master": {
        "state": master["request_state"], "last_success": master["last_verified_success"],
        "interval_seconds": master["effective_interval_seconds"], "changes": master.get("change_counts"),
    }}
    captures = TallyOutstandingSnapshot.objects.filter(company_id=connection.company_id, connection=connection,
        sync_run__company_id=connection.company_id, sync_run__connection=connection,
        sync_run__workspace_revision=context.provenance, reconciliation__financial_capture__dataset_id=context.dataset_id,
        reconciliation__financial_capture__protocol__in=(actual_financial.PROTOCOL, financial_capture.PROTOCOL),
        reconciliation__verified=True)
    published = Q(status="COMPLETE", sync_run__status="COMPLETED")
    for key, capture_type in (("voucher_history", actual_financial.HISTORY),
                              ("ledger_balance", actual_financial.LEDGER_BALANCE), ("outstanding", financial_capture.OUTSTANDING)):
        eligible = captures.filter(published, reconciliation__financial_capture__capture_type=capture_type)
        if key == "voucher_history":
            eligible = eligible.filter(reconciliation__movements_verified=True)
        elif key == "ledger_balance":
            initial = captures.filter(reconciliation__financial_capture__capture_type=actual_financial.HISTORY,
                reconciliation__financial_capture__initial_paged=True, reconciliation__movements_verified=True)
            eligible = eligible | initial.filter(published | Q(status="SUPERSEDED", sync_run__status="SUPERSEDED"))
        row = eligible.select_related("sync_run").order_by("-snapshot_at", "-pk").first()
        scope = row.reconciliation["financial_capture"] if row else {}
        result[key] = {"state": "VERIFIED_SNAPSHOT" if row else "UNAVAILABLE", "automatic": False,
                       "last_success": row.completed_at if row else None, "as_of": scope.get("accounting_date"),
                       "records": (row.reconciliation.get("voucher_count", row.sync_run.total_voucher_count)
                                   if key == "voucher_history"
                                   else row.sync_run.total_ledger_count) if row else None}
    return result


def next_due(interval, now, *, completed=None, failure=None, attempt=0):
    if interval is None:
        return None, None
    if completed is None:
        return now, None
    if failure == "verification_pending":
        return completed + timedelta(seconds=interval), None
    if failure in TRANSIENT_READ_FAILURES and attempt < len(RETRY_SECONDS):
        delay = RETRY_SECONDS[attempt]
        return completed + timedelta(seconds=delay), delay
    if failure:
        return None, None
    return completed + timedelta(seconds=interval), None


def request_rows(connection):
    return TallySyncRequest.objects.filter(company_id=connection.company_id, connection=connection,
        workspace_revision=operating_context(connection.company_id).provenance)


def claimed_work(connection):
    # A revision change alone cannot prove a provider call on this technical connection ended.
    return TallySyncRequest.objects.filter(company_id=connection.company_id, connection=connection,
        status="CLAIMED").order_by("claimed_at", "pk").first()


def credential_scope(connection, auth):
    context = operating_context(connection.company_id)
    company_guid = guid(connection.external_id)
    if not isinstance(auth, TallyAgent) or auth.connection_id != connection.pk or auth.is_preparation_only or (
        company_guid is None or company_guid != connection.dataset_observed_guid or not auth.token_hash
    ):
        raise PermissionDenied("A current registered connector and verified company are required for this work.")
    return {"brand": connection.company_id, "dataset": context.dataset_id, "connection": connection.pk,
            "company_guid": str(company_guid), "workspace_revision": context.provenance, "connector": auth.pk,
            "credential_generation": credential_fingerprint(auth)}


def lease_digest(token):
    return sha256(token.encode()).hexdigest()


def active_request_administrator(actor_id, brand_id, *, lock=True):
    # Fence role and membership changes while allowing unrelated order foreign-key checks.
    users = get_user_model().objects.filter(pk=actor_id, is_active=True, role="ADMIN")
    if lock:
        users = users.select_for_update(no_key=connection.vendor == "postgresql")
    return users.filter(
        Q(brand_id=brand_id) | Q(is_superuser=True)
    ).exists()


def require_claim(row, connection, auth, token, *, active=True, now=None):
    if (row.scheduling.get("scope") != credential_scope(connection, auth)
            or not token or len(token) > 80
            or not compare_digest(row.scheduling.get("lease_digest", ""), lease_digest(token))):
        raise PermissionDenied("This credential generation does not own the Tally request.")
    if active and (row.status != "CLAIMED" or not row.claim_expires_at or row.claim_expires_at <= (now or timezone.now())):
        raise WorkBlocked("The publication lease expired. Confirm completion of the original provider operation before retrying.")
    if (active and row.scheduling.get("origin") == "manual"
            and not active_request_administrator(row.requested_by_id, connection.company_id)):
        raise PermissionDenied("The administrator who requested this refresh no longer has access.")


def active_provider_work(connection):
    revision = operating_context(connection.company_id).provenance
    filters = {"company_id": connection.company_id, "connection": connection, "workspace_revision": revision}
    unresolved = Q(status__in=("CLAIMED", "PROCESSING")) | Q(
        status__in=("NEEDS_REVIEW", "UNKNOWN_OUTCOME"), error_code__in=("OUTCOME_UNKNOWN", "UNKNOWN_OUTCOME"))
    return (TallySyncRun.objects.filter(**filters, status="RUNNING").exists()
            or TallyInvoiceSyncJob.objects.filter(unresolved, **filters).exists()
            or TallyLedgerSyncJob.objects.filter(unresolved, **filters).exists())


def master_diagnostics(connection, interval, now, *, lease=None, include_checkpoints=True):
    rows = request_rows(connection).exclude(scheduling__has_key="synthetic_accounting")
    last = rows.exclude(claimed_at__isnull=True).order_by("-claimed_at", "-pk").first()
    last_closed = rows.exclude(completed_at__isnull=True).order_by("-completed_at", "-pk").first()
    scheduled = rows.filter(scheduling__origin="scheduled", completed_at__isnull=False).order_by("-completed_at", "-pk").first()
    if (last_closed and last_closed.scheduling.get("failure") == "verification_pending"
            and (not scheduled or last_closed.completed_at >= scheduled.completed_at)):
        scheduled = last_closed
    failure = scheduled.scheduling.get("failure") if scheduled else None
    attempts = scheduled.scheduling.get("retry_count", 0) if scheduled else 0
    last_success_row = rows.filter(status="COMPLETED").order_by("-completed_at", "-pk").values_list(
        "completed_at", "sync_run__snapshot__reconciliation__master_change_counts",
    ).first()
    last_success, change_counts = last_success_row or (None, None)
    # A completed manual refresh satisfies the same scheduled master evidence.
    if last_success and (not scheduled or last_success > scheduled.completed_at):
        failure, attempts = None, 0
    completed = scheduled.completed_at if failure else last_success
    due, retry = next_due(interval, now, completed=completed, failure=failure, attempt=attempts)
    if lease:
        pending = "EXPIRED_HELD" if not lease.claim_expires_at or lease.claim_expires_at <= now else "RUNNING"
    else:
        pending = "QUEUED" if rows.filter(status="QUEUED").exists() else "IDLE"
    result = {
        "operation": "master", "effective_interval_seconds": interval, "capability": "SUPPORTED",
        "last_attempt": last.claimed_at if last else None, "last_completed_attempt": last_closed.completed_at if last_closed else None,
        "last_verified_success": last_success, "next_due_at": due, "retry_delay_seconds": retry,
        "request_state": pending, "failure": last_closed.scheduling.get("failure") if last_closed else None,
        "change_counts": change_counts,
        "retry_count": attempts,
        "blocked_reason": ("provider_completion_unconfirmed" if pending == "EXPIRED_HELD" else
            "retry_exhausted" if failure in TRANSIENT_READ_FAILURES and due is None and interval is not None else
            "permanent_failure" if failure and due is None and interval is not None else None),
        "action": "Confirm the original connector operation has ended." if pending == "EXPIRED_HELD" else (
            "Review the connector configuration and request a verified refresh." if failure and due is None else None),
    }
    if not include_checkpoints:
        return result

    from .master_sync import checkpoint_diagnostics, verified_masters_enabled

    if verified_masters_enabled(connection.pk):
        result["verified_master_checkpoints"] = checkpoint_diagnostics(
            connection, operating_context(connection.company_id).provenance,
        )
    if getattr(settings, "TALLY_SYNTHETIC_ACCOUNTING_ENABLED", False):
        from .accounting_incremental import WINDOW, checkpoint
        from .financial_capture import FINANCIAL

        current = checkpoint(connection.pk, operating_context(connection.company_id).provenance)
        if current:
            result["verified_voucher_checkpoint"] = {
                "cursor": current.cursor, "source_as_of": current.publication.source_snapshot_at,
                "scope": current.source["scope"],
                "strategy": current.publication.snapshot.reconciliation[FINANCIAL][WINDOW]["strategy"],
                "initial": current.publication.snapshot.reconciliation[FINANCIAL][WINDOW]["previous"] is None,
            }
    return result


def synchronization_status(connection, master):
    """Human-readable current workspace evidence for the three existing status screens."""
    from .financial_capture import financial_snapshots
    from .master_sync import ACTUAL_CUSTOMERS, CATALOG_FIELDS, CATALOG_PROFILES, PARTIAL_ACTUAL, active_actual_baseline

    def strategy(checkpoint):
        if checkpoint["strategy"] == "FULL":
            return "Initial full synchronization" if checkpoint["initial"] else "Full refresh"
        return {"NATIVE": "Verified native increment",
                "FINGERPRINT": "Fingerprint-filtered complete extraction"}.get(
            checkpoint["strategy"], "Checkpoint capture details unavailable",
        )

    lines = ["Installed provider incremental capability is unverified. ODBC voucher capture is unsupported."]
    checkpoints = master.get("verified_master_checkpoints", {})
    from .company_onboarding import active_scope

    connected = active_scope(connection)
    scope = connected or active_actual_baseline()
    profile = scope.get("profile") if scope.get("connection") == connection.pk else None
    if profile in PARTIAL_ACTUAL:
        verified = all(checkpoints.get(component, {}).get("profile") in PARTIAL_ACTUAL
                       and not checkpoints[component]["recovery_reason"] for component in ("ledger_groups", "ledgers"))
        catalog = profile in CATALOG_PROFILES and all(checkpoints.get(component, {}).get("profile") in CATALOG_PROFILES
            and not checkpoints[component]["recovery_reason"] for component in CATALOG_FIELDS)
        lines.append("Customers and ledgers · Verified publication" if verified else "Customers and ledgers · Awaiting verified publication")
        if profile in CATALOG_PROFILES:
            lines.extend(["Stock items and units · Verified catalog" if catalog else "Stock items and units · Awaiting verification",
                          "Stock tax · Held"])
        else:
            lines.append("Stock and tax · Held")
        from .financial_baseline_review import routine_authority
        from .automatic_onboarding import INSTALLED
        from .models import TallyFinancialCheckpoint
        from .routine_financial import _checkpoint, company_authority

        authority = company_authority(connection, connected)
        if connected and (authority or routine_authority(connection, connected)):
            current = _checkpoint(connection, connected)
            if current:
                lines.append("Vouchers and affected ledger balances · Ready for verified sync")
            elif (authority and connected.get("automatic_contract") == INSTALLED
                  and not TallyFinancialCheckpoint.objects.filter(connection=connection,
                      workspace_revision=connected["workspace_revision"]).exists()):
                lines.append("Vouchers and ledger balances · Initial financial synchronization pending")
            else:
                lines.append("Vouchers and affected ledger balances · Awaiting verified financial baseline")
        else:
            lines.append("Financial synchronization · Held")
    if master["request_state"] == "RUNNING":
        lines.append("Synchronization in progress.")
    if master["failure"] == "verification_pending":
        lines.append("Changed ledgers are being verified across refreshes.")
    elif master["failure"]:
        lines.append(f"Last completed master attempt failed · {master['failure']}")
    if profile not in PARTIAL_ACTUAL and (stamp := master["last_verified_success"]):
        lines.append(f"Last successful master request · {stamp.isoformat()}")
    for component, checkpoint in sorted(checkpoints.items()):
        state = ("Invalid checkpoint · full baseline required" if checkpoint["recovery_reason"]
                 else "Customer and ledger profile" if checkpoint.get("profile") == ACTUAL_CUSTOMERS else strategy(checkpoint))
        label = (f"Tally XML {component} · {state}" if checkpoint["actual"]
                 else f"Synthetic {component} · {state} · checkpoint {checkpoint['cursor']}")
        lines.append(f"{label} · last verified {checkpoint['last_observed'].isoformat()}")
    if voucher := master.get("verified_voucher_checkpoint"):
        lines.append(f"Synthetic vouchers · {strategy(voucher)} · checkpoint {voucher['cursor']} · "
                     f"last verified {voucher['source_as_of'].isoformat()}")
    latest = TallySyncRun.objects.filter(connection=connection, company_id=connection.company_id,
        workspace_revision=operating_context(connection.company_id).provenance).order_by("-started_at", "-pk").first()
    if latest and latest.status in ("FAILED", "RUNNING"):
        lines.append(f"Latest synchronization attempt · {latest.status.lower()} · {latest.started_at.isoformat()}")
    balances = financial_snapshots(connection.company, None).filter(connection=connection, status="COMPLETE",
        sync_run__status="COMPLETED", reconciliation__verified=True).exclude(
            reconciliation__financial_capture__capture_type="VOUCHER_HISTORY").order_by("-snapshot_at")
    seen = set()
    for kind, stamp in balances.values_list("reconciliation__financial_capture__capture_type", "snapshot_at"):
        if kind not in seen:
            seen.add(kind)
            lines.append(f"{kind} · verified for captured ledgers only · {stamp.isoformat()}")
    if not seen:
        lines.append("Independent financial balance coverage unavailable.")
    else:
        for missing in sorted({"OUTSTANDING", "LEDGER_BALANCE"} - seen):
            lines.append(f"{missing} · independent coverage unavailable.")
    if not master.get("verified_master_checkpoints") and not master.get("verified_voucher_checkpoint"):
        lines.append("Current verified incremental checkpoint unavailable.")
    return lines


def finish_request(row, status, *, now=None, failure=None):
    from apps.sync.events import defer_publication_changes

    row.status = status
    row.completed_at = now or timezone.now()
    if failure:
        row.scheduling = {**row.scheduling, "failure": failure}
    row.error_message = "Connector synchronization did not complete." if failure else ""
    if failure == "reference_changed":
        row.error_message = "Tally masters differ from the approved independent reference. Refresh the reference before publishing."
    elif failure == "verification_pending":
        row.error_message = "Changed ledgers are still being verified. The next refresh continues verification."
    # The request and its status notification commit together without acquiring the
    # shared feed sequence while the accounting transaction can still be held open.
    with transaction.atomic(), defer_publication_changes(row.company_id):
        row.save(update_fields=["status", "completed_at", "error_message", "scheduling"])
