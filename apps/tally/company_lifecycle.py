"""Internal managed-company retirement and preparation for synthetic rehearsals."""

from datetime import timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core import signing
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import connection as database, transaction
from django.utils import timezone

from apps.business.datasets import (
    VerifiedTallyCompanyIdentity, operating_context, prepare_standalone_dataset, prepare_tally_dataset,
)
from apps.business.models import Brand, CommercialDataset

from .company_observations import credential_fingerprint, issue_challenge, verified_observation
from .connection_lifecycle import guid, matches_identifier
from .dataset_identity import bind_verified_connection
from .models import TallyAgent, TallyCompanyConnection, TallyInvoiceSyncJob, TallyLedgerSyncJob, TallyManagementAudit
from .switching_readiness import _readiness_in_snapshot, _resolve_destination_in_snapshot
from . import fleet


SALT = "stockflow.tally.synthetic-company-lifecycle"
LIFETIME = timedelta(minutes=10)
RETIRED = "LIFECYCLE_RETIRED"
STANDALONE_RETIREMENT = "RETIRE_STANDALONE"
CANCELLED = "LIFECYCLE_CANCELLED"
ENROLLED = "LIFECYCLE_PREP_ENROLLED"
PREPARED = "LIFECYCLE_PREPARED"
RECONCILED_READ = "LIFECYCLE_HISTORY_READ"


def _locked_admin(brand_id, actor_id):
    if not getattr(settings, "TALLY_SYNTHETIC_LIFECYCLE_ENABLED", False) or database.vendor != "postgresql":
        raise PermissionDenied("The synthetic company lifecycle is unavailable.")
    if not database.in_atomic_block:
        raise RuntimeError("The lifecycle requires a Brand transaction lock.")
    with database.cursor() as cursor:
        cursor.execute("SELECT pg_has_role(session_user, to_regrole('stockflow_lifecycle_rehearsal'), 'MEMBER')")
        if cursor.fetchone()[0] is not True:
            raise PermissionDenied("The database login is outside the authorized synthetic lifecycle.")
    brand = Brand.objects.select_for_update().filter(pk=brand_id, is_active=True).first()
    user = get_user_model().objects.select_for_update().filter(
        pk=actor_id, brand_id=brand_id, role="ADMIN", is_active=True,
    ).first()
    if brand is None or user is None:
        raise PermissionDenied("An active administrator of this Brand is required.")
    return brand, user


def _open_grant(authorization, actor_id, purpose, *, expired=False):
    try:
        grant = signing.loads(authorization, salt=SALT, max_age=None if expired else LIFETIME)
    except signing.BadSignature as exc:
        raise PermissionDenied("The lifecycle authorization is invalid or expired.") from exc
    if (grant["purpose"], grant["actor_id"], grant["scope"]) != (purpose, actor_id, "SYNTHETIC"):
        raise PermissionDenied("The lifecycle authorization is scoped to a different actor or purpose.")
    brand, actor = _locked_admin(grant["brand_id"], actor_id)
    return grant, brand, actor


def _grant(purpose, brand, actor, **scope):
    return signing.dumps({
        "purpose": purpose, "scope": "SYNTHETIC", "brand_id": brand.pk, "actor_id": actor.pk,
        "operation_id": str(uuid4()), "authorized_at": timezone.now().isoformat(), **scope,
    }, salt=SALT)


def _outcome(brand, operation_id, action):
    return TallyManagementAudit.objects.filter(
        company=brand, action=action, details__operation_id=str(operation_id),
    ).first()


def _record(brand, actor, source, action, grant, **result):
    return TallyManagementAudit.objects.create(
        company=brand, actor=actor, connection=source, action=action, details={**grant, **result},
    ).details


def _current_proof(brand, challenge_id, technical, connector, revision):
    result, proof = _resolve_destination_in_snapshot(brand, challenge_id)
    if proof is None:
        raise ValidationError(result["resolution"])
    challenge = proof.challenge
    if (challenge.connection_id != technical.pk or challenge.connector_id != connector.pk
            or challenge.workspace_revision != revision or not connector.is_active or connector.revoked_at is not None
            or challenge.credential_fingerprint != credential_fingerprint(connector)
            or proof.observed_at < timezone.now() - LIFETIME):
        raise ValidationError("The exact current connector and workspace require fresh identity evidence.")
    return result, proof


def _ready_source(brand, *, connection_id, revision, challenge_id, own_pause_id=None, archive_open_orders=False):
    context = operating_context(brand.pk)
    if (not context.managed or context.mode != "TALLY" or context.revision != revision
            or brand.commercial_pause_id != own_pause_id):
        raise ValidationError("The managed source workspace, revision or pause changed.")
    list(CommercialDataset.objects.select_for_update().filter(brand=brand).order_by("pk"))
    source = TallyCompanyConnection.objects.select_for_update().filter(
        pk=connection_id, company=brand, dataset_id=context.dataset_id,
    ).first()
    connector = TallyAgent.objects.select_for_update().filter(connection=source).first() if source else None
    if source is None or connector is None:
        raise ValidationError("The exact managed source and registered connector are required.")
    destination, _ = _current_proof(brand, challenge_id, source, connector, revision)
    readiness = _readiness_in_snapshot(brand.pk, own_pause_id=own_pause_id, archive_open_orders=archive_open_orders)
    if (readiness["connection_id"] != source.pk or destination.get("dataset_id") != context.dataset_id
            or destination["resolution"] != "ACTIVE"):
        raise ValidationError("The verified operational source has changed.")
    blockers = readiness["operational"] + readiness["identity"] + readiness["historical"]
    if blockers:
        raise ValidationError(sorted({item["code"] for item in blockers}))
    return source, connector, readiness


def _standalone_source(brand, dataset_id, revision, own_pause_id, *, archive_open_orders=False):
    context = operating_context(brand.pk)
    if (not context.managed or context.mode != "STANDALONE" or context.dataset_id != dataset_id
            or context.revision != revision or brand.commercial_pause_id != own_pause_id):
        raise ValidationError("The exact managed standalone workspace, revision and pause are required.")
    list(CommercialDataset.objects.select_for_update().filter(brand=brand).order_by("pk"))
    readiness = _readiness_in_snapshot(brand.pk, own_pause_id=own_pause_id, archive_open_orders=archive_open_orders)
    blockers = readiness["operational"] + readiness["identity"] + readiness["historical"]
    if blockers:
        raise ValidationError(sorted({item["code"] for item in blockers}))
    return readiness


def _retirement_source(grant, brand, *, paused=False):
    pause_id = UUID(grant["operation_id"]) if paused else None
    archive_open_orders = grant.get("archive_open_orders", False)
    if grant["purpose"] == STANDALONE_RETIREMENT:
        readiness = _standalone_source(brand, grant["source_dataset_id"], grant["previous_revision"], pause_id,
                                       archive_open_orders=archive_open_orders)
        if readiness["fingerprint"] != grant["readiness_fingerprint"]:
            raise ValidationError("The approved switching readiness is stale.")
        return None, None
    source, connector, readiness = _ready_source(
        brand, connection_id=grant["source_connection_id"], revision=grant["previous_revision"],
        challenge_id=grant["challenge_id"], own_pause_id=pause_id, archive_open_orders=archive_open_orders,
    )
    if (source.dataset_id != grant["source_dataset_id"]
            or readiness["fingerprint"] != grant["readiness_fingerprint"]):
        raise ValidationError("The approved switching readiness is stale.")
    if getattr(settings, "TALLY_SYNTHETIC_FLEET_ENABLED", False) or fleet.monitor_exists(brand.pk):
        _require_fleet(source, grant.get("fleet_pause"), grant.get("fleet_digest"))
    return source, connector


def _require_fleet(source, pause, expected=None):
    state = fleet.state_for(source)
    if not state or state.pause.get("purpose") != "RETIREMENT":
        raise ValidationError("The exact source requires a positively drained retirement pause.")
    try:
        digest = fleet.verified_drain(state, pause)
    except fleet.WorkBlocked as exc:
        raise ValidationError("The fleet drain is incomplete or has changed.") from exc
    if expected is not None and digest != expected:
        raise ValidationError("The approved fleet drain evidence is stale.")
    return digest


@transaction.atomic
def authorize_disconnection(*, brand_id, actor_id, connection_id, expected_revision, challenge_id, reason,
                            drain_reference="", fleet_pause=None, archive_open_orders=False):
    """Seal a settled-work snapshot and its mocked connector drain evidence."""
    if not reason.strip():
        raise ValidationError("A retirement reason is required.")
    brand, actor = _locked_admin(brand_id, actor_id)
    monitored = getattr(settings, "TALLY_SYNTHETIC_FLEET_ENABLED", False) or fleet.monitor_exists(brand_id)
    if not monitored and not drain_reference.strip():
        raise ValidationError("A retirement reason and synthetic drain evidence reference are required.")
    source, _, readiness = _ready_source(
        brand, connection_id=connection_id, revision=expected_revision, challenge_id=challenge_id,
        archive_open_orders=archive_open_orders,
    )
    digest = _require_fleet(source, fleet_pause) if monitored else None
    return _grant(
        "DISCONNECT", brand, actor, source_connection_id=source.pk, source_dataset_id=source.dataset_id,
        previous_revision=expected_revision, challenge_id=str(challenge_id), reason=reason.strip(),
        synthetic_drain_reference=drain_reference.strip(), readiness_fingerprint=readiness["fingerprint"],
        fleet_pause=str(fleet_pause) if fleet_pause else None, fleet_digest=digest,
        archive_open_orders=archive_open_orders, retained_open_order_ids=readiness.get("retained_open_order_ids", []),
        production_findings=[finding["code"] for finding in readiness["production"]],
    )


@transaction.atomic
def authorize_standalone_retirement(*, brand_id, actor_id, dataset_id, expected_revision, reason, archive_open_orders=False):
    if not reason.strip():
        raise ValidationError("A standalone retirement reason is required.")
    brand, actor = _locked_admin(brand_id, actor_id)
    readiness = _standalone_source(brand, dataset_id, expected_revision, None, archive_open_orders=archive_open_orders)
    return _grant(STANDALONE_RETIREMENT, brand, actor, source_dataset_id=dataset_id, source_connection_id=None,
                  previous_revision=expected_revision, reason=reason.strip(),
                  readiness_fingerprint=readiness["fingerprint"],
                  archive_open_orders=archive_open_orders, retained_open_order_ids=readiness.get("retained_open_order_ids", []),
                  production_findings=[finding["code"] for finding in readiness["production"]])


@transaction.atomic
def pause_disconnection(*, authorization, actor_id, purpose="DISCONNECT"):
    grant, brand, _ = _open_grant(authorization, actor_id, purpose)
    if purpose not in {"DISCONNECT", STANDALONE_RETIREMENT}:
        raise ValidationError("An explicit retirement purpose is required.")
    operation_id = UUID(grant["operation_id"])
    if _outcome(brand, operation_id, RETIRED) or _outcome(brand, operation_id, CANCELLED):
        raise ValidationError("The pause operation is already closed.")
    _retirement_source(grant, brand, paused=brand.commercial_pause_id == operation_id)
    if brand.commercial_pause_id is None:
        Brand.objects.filter(pk=brand.pk).update(commercial_pause_id=operation_id)
    return operation_id


@transaction.atomic
def cancel_disconnection(*, authorization, actor_id, purpose="DISCONNECT"):
    """Release only this operation's still-uncommitted pause, including after expiry."""
    grant, brand, actor = _open_grant(authorization, actor_id, purpose, expired=True)
    if purpose not in {"DISCONNECT", STANDALONE_RETIREMENT}:
        raise ValidationError("An explicit retirement purpose is required.")
    if brand.commercial_pause_id != UUID(grant["operation_id"]):
        raise ValidationError("This operation does not own the current pause.")
    source = (TallyCompanyConnection.objects.get(company=brand, pk=grant["source_connection_id"])
              if purpose == "DISCONNECT" else None)
    Brand.objects.filter(pk=brand.pk).update(commercial_pause_id=None)
    return _record(brand, actor, source, CANCELLED, grant, outcome="CANCELLED")


@transaction.atomic
def retire_connection(*, authorization, actor_id, purpose="DISCONNECT"):
    grant, brand, actor = _open_grant(authorization, actor_id, purpose)
    if purpose not in {"DISCONNECT", STANDALONE_RETIREMENT}:
        raise ValidationError("An explicit retirement purpose is required.")
    prior = _outcome(brand, grant["operation_id"], RETIRED)
    if prior:
        return prior.details
    if _outcome(brand, grant["operation_id"], CANCELLED):
        raise ValidationError("The pause operation was cancelled.")
    source, connector = _retirement_source(grant, brand, paused=True)
    retired_at = timezone.now()
    credential_result = {"credential_disposition": "STANDALONE"}
    if source is not None:
        source.retired_at = retired_at
        source.is_enabled = False
        source.save(update_fields=["retired_at", "is_enabled", "updated_at"])
        connector.revoke()
        connector.registration_key_hash = ""
        connector.save(update_fields=["revoked_at", "is_active", "token_hash", "token_prefix", "registration_key_hash"])
        credential_result = {"revoked_connector": str(connector.identifier),
                             "credential_disposition": "REGISTERED_ACCESS_REVOKED_BRAND_KEYS_RETAINED"}
    CommercialDataset.objects.filter(brand=brand, pk=grant["source_dataset_id"]).update(
        status=CommercialDataset.Status.ARCHIVED, archived_at=retired_at,
    )
    brand.refresh_from_db(fields=["workspace_revision"])
    if brand.workspace_revision != grant["previous_revision"] + 1:
        raise ValidationError("Source archival did not advance the workspace exactly once.")
    Brand.objects.filter(pk=brand.pk).update(commercial_pause_id=None)
    return _record(
        brand, actor, source, RETIRED, grant, outcome="ARCHIVED_CLOSED", retired_at=retired_at.isoformat(),
        workspace_revision=brand.workspace_revision, **credential_result,
    )


def _closed_source(brand, retirement_operation_id, expected_revision):
    retirement = _outcome(brand, retirement_operation_id, RETIRED)
    if (retirement is None or retirement.details["workspace_revision"] != expected_revision
            or brand.workspace_revision != expected_revision or brand.commercial_pause_id is not None
            or operating_context(brand.pk).available):
        raise ValidationError("A completed retirement and its exact closed workspace revision are required.")
    return retirement


@transaction.atomic
def authorize_preparation(*, brand_id, actor_id, retirement_operation_id, expected_revision, mode, name="",
                          expected_guid=None, standalone_dataset_id=None):
    brand, actor = _locked_admin(brand_id, actor_id)
    retirement = _closed_source(brand, retirement_operation_id, expected_revision)
    if standalone_dataset_id is not None:
        if (mode != "STANDALONE" or expected_guid is not None or name
                or not CommercialDataset.objects.filter(brand=brand, pk=standalone_dataset_id,
                                                        mode="STANDALONE", status="ARCHIVED").exists()):
            raise ValidationError("An exact archived standalone dataset of this Brand is required.")
    elif (mode not in {"STANDALONE", "TALLY"} or (mode == "TALLY" and not guid(expected_guid))
          or (mode == "STANDALONE" and expected_guid is not None) or not 0 < len(name.strip()) <= 200):
        raise ValidationError("An explicit destination name, mode and expected Tally GUID when applicable are required.")
    return _grant(
        "PREPARE", brand, actor, retirement_operation_id=str(retirement_operation_id),
        source_connection_id=retirement.connection_id, source_dataset_id=retirement.details["source_dataset_id"],
        readiness_fingerprint=retirement.details["readiness_fingerprint"], workspace_revision=expected_revision,
        destination_mode=mode, destination_name=name.strip(), expected_guid=str(guid(expected_guid)) if expected_guid else None,
        standalone_dataset_id=standalone_dataset_id,
    )


@transaction.atomic
def begin_preparation(*, authorization, actor_id):
    grant, brand, actor = _open_grant(authorization, actor_id, "PREPARE")
    completed = _outcome(brand, grant["operation_id"], PREPARED)
    if completed:
        return completed.details
    retirement = _closed_source(brand, grant["retirement_operation_id"], grant["workspace_revision"])
    prior = _outcome(brand, grant["operation_id"], ENROLLED)
    if prior:
        return prior.details
    list(CommercialDataset.objects.select_for_update().filter(brand=brand).order_by("pk"))
    if grant["destination_mode"] == "STANDALONE":
        target_id = grant.get("standalone_dataset_id")
        if target_id is None:
            dataset = prepare_standalone_dataset(tenant=brand, name=grant["destination_name"])
        else:
            dataset = CommercialDataset.objects.filter(brand=brand, pk=target_id, mode="STANDALONE", status="ARCHIVED").first()
            if dataset is None:
                raise ValidationError("The exact archived standalone destination changed.")
        return _record(brand, actor, retirement.connection, PREPARED, grant,
                       destination_dataset_id=dataset.pk, outcome=dataset.status)

    expected = grant["expected_guid"]
    existing = [row for row in TallyCompanyConnection.objects.select_for_update().filter(
        company=brand, retired_at__isnull=True,
    ).order_by("pk") if matches_identifier(row, expected)]
    token = None
    if existing:
        if (len(existing) != 1 or existing[0].name.casefold() != grant["destination_name"].casefold()
                or not TallyManagementAudit.objects.filter(
                    company=brand, connection=retirement.connection, action=ENROLLED,
                    details__retirement_operation_id=grant["retirement_operation_id"],
                    details__destination_connection_id=existing[0].pk,
                ).exists()):
            raise ValidationError("A different technical registration already holds this company identity.")
        technical = existing[0]
        if not TallyAgent.objects.filter(connection=technical, is_preparation_only=True).exists():
            raise ValidationError("The destination does not have a restricted preparation credential.")
    else:
        technical = TallyCompanyConnection.objects.create(
            company=brand, external_id=expected, name=grant["destination_name"],
        )
        connector = TallyAgent.objects.create(connection=technical, is_preparation_only=True)
        token = connector.issue_token()
        connector.save()
    challenge = issue_challenge(company=brand, connection_id=technical.pk, actor=actor)
    result = _record(
        brand, actor, retirement.connection, ENROLLED, grant, destination_connection_id=technical.pk,
        challenge_id=str(challenge.pk), outcome="AWAITING_VERIFICATION",
    )
    return {**result, "connector_token": token} if token else result


@transaction.atomic
def finish_preparation(*, authorization, actor_id):
    grant, brand, actor = _open_grant(authorization, actor_id, "PREPARE")
    prior = _outcome(brand, grant["operation_id"], PREPARED)
    if prior:
        return prior.details
    retirement = _closed_source(brand, grant["retirement_operation_id"], grant["workspace_revision"])
    enrolled = _outcome(brand, grant["operation_id"], ENROLLED)
    if enrolled is None:
        raise ValidationError("There is no authorized destination verification to complete.")
    list(CommercialDataset.objects.select_for_update().filter(brand=brand).order_by("pk"))
    technical = TallyCompanyConnection.objects.select_for_update().get(
        company=brand, pk=enrolled.details["destination_connection_id"], retired_at__isnull=True,
    )
    connector = TallyAgent.objects.select_for_update().get(connection=technical, is_preparation_only=True)
    challenge_id = enrolled.details["challenge_id"]
    resolution, proof = _current_proof(brand, challenge_id, technical, connector, grant["workspace_revision"])
    if str(proof.observed_guid) != grant["expected_guid"] or resolution["resolution"] == "ACTIVE":
        raise ValidationError("The observation is outside the authorized destination scope.")
    identity = VerifiedTallyCompanyIdentity(brand.pk, proof.observed_guid, proof.observed_at)
    if destination_id := resolution.get("dataset_id"):
        dataset = CommercialDataset.objects.get(pk=destination_id, brand=brand, mode="TALLY")
    else:
        dataset, _ = prepare_tally_dataset(tenant=brand, identity=identity, name=grant["destination_name"])
    if dataset.status == CommercialDataset.Status.PREPARING:
        bind_verified_connection(
            tenant=brand, connection_id=technical.pk, dataset_id=dataset.pk,
            observation=verified_observation(company=brand, connection_id=technical.pk, challenge_id=challenge_id),
        )
    return _record(
        brand, actor, retirement.connection, PREPARED, grant, destination_connection_id=technical.pk,
        destination_dataset_id=dataset.pk, challenge_id=challenge_id,
        outcome=dataset.status, requires_activation_revalidation=True,
    )


@transaction.atomic
def historical_job_evidence(*, brand_id, actor_id, connection_id, kind, job_id, reason):
    """Read an exact archived job, recording access without changing the job."""
    brand, actor = _locked_admin(brand_id, actor_id)
    if kind not in {"INVOICE", "LEDGER"} or not reason.strip():
        raise ValidationError("An exact job kind and historical review reason are required.")
    source = TallyCompanyConnection.objects.filter(
        company=brand, pk=connection_id, retired_at__isnull=False, dataset__brand=brand,
    ).first()
    model = TallyInvoiceSyncJob if kind == "INVOICE" else TallyLedgerSyncJob
    job = model.objects.filter(company=brand, connection_id=connection_id, pk=job_id).first()
    if source is None or job is None:
        raise PermissionDenied("No such retained job for this Brand and connection.")
    evidence = {
        "job_id": job.pk, "kind": kind, "status": job.status, "workspace_revision": job.workspace_revision,
        "attempt_count": job.attempt_count, "error_code": job.error_code, "connection_id": source.pk,
        "external_identifier": job.tally_voucher_identifier if kind == "INVOICE" else job.tally_ledger_identifier,
    }
    _record(brand, actor, source, RECONCILED_READ, {}, kind=kind, job_id=job.pk, reason=reason.strip())
    return evidence
