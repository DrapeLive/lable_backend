import hashlib
from datetime import timedelta
from uuid import UUID

from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.business.datasets import commercial_operation, operating_context

from .dataset_identity import VerifiedConnectionObservation
from .connection_lifecycle import eligible_technical_rows
from .models import CompanyIdentityChallenge, CompanyIdentityEvidence, TallyAgent, TallyCompanyConnection


def credential_fingerprint(agent):
    return hashlib.sha256(agent.token_hash.encode("utf-8")).hexdigest()


def _expected_guid(connection):
    if connection.dataset_id:
        return connection.dataset.verified_tally_company_guid
    try:
        value = UUID(connection.external_id)
        return value if value.int else None
    except ValueError:
        return None


def issue_challenge(*, company, connection_id, actor):
    with commercial_operation(company.pk) as context:
        connection = eligible_technical_rows(TallyCompanyConnection.objects.filter(
            pk=connection_id, company=company,
        )).first()
        if connection is None:
            raise NotFound("Connection unavailable.")
        from .fleet import prevent_new

        prevent_new(connection)
        connector = TallyAgent.objects.select_for_update().filter(
            connection=connection, is_active=True, revoked_at__isnull=True,
        ).first()
        if not connector or not connector.token_hash or not connection.name.strip():
            raise ValidationError("The connection needs a paired connector and explicit company selector.")
        return CompanyIdentityChallenge.objects.create(
            brand=company, connection=connection, connector=connector,
            connector_identifier=connector.identifier, company_selector=connection.name.strip(),
            credential_fingerprint=credential_fingerprint(connector), expected_guid=_expected_guid(connection),
            requested_by=actor, expires_at=timezone.now() + timedelta(minutes=3),
            workspace_revision=context.provenance,
        )


def _pending_for(agent):
    return CompanyIdentityChallenge.objects.filter(
        brand_id=agent.company.pk, connection_id=agent.connection_id, connector_id=agent.pk,
        connector_identifier=agent.identifier, credential_fingerprint=credential_fingerprint(agent),
        consumed_at__isnull=True, expires_at__gt=timezone.now(),
    )


def next_challenge(agent):
    return _pending_for(agent).filter(
        workspace_revision=operating_context(agent.company.pk).provenance,
    ).order_by("created_at").first()


def consume_challenge(agent, challenge_id, *, observed_guid, observed_company, payload_sha256):
    if not isinstance(observed_guid, UUID) or not observed_guid.int:
        raise ValidationError("A nonzero observed company GUID is required.")
    with commercial_operation(agent.company.pk) as context:
        current = TallyAgent.objects.select_for_update().filter(
            pk=agent.pk, connection_id=agent.connection_id, connection__company_id=agent.company.pk,
            connection__is_enabled=True, is_active=True, revoked_at__isnull=True,
            connection__retired_at__isnull=True,
            identifier=agent.identifier, token_hash=agent.token_hash,
        ).exclude(connection__status="DISABLED").first()
        if current is None:
            raise PermissionDenied("The connector credential changed.")
        challenge = _pending_for(current).select_for_update().filter(pk=challenge_id).first()
        now = timezone.now()
        if not challenge or challenge.expires_at <= now or challenge.workspace_revision != context.provenance:
            raise NotFound("No current unconsumed challenge for this connector.")
        if (
            observed_company.strip().casefold() != challenge.company_selector.casefold()
            or (challenge.expected_guid and observed_guid != challenge.expected_guid)
        ):
            decision = CompanyIdentityEvidence.Decision.MISMATCH
        elif challenge.expected_guid is None:
            decision = CompanyIdentityEvidence.Decision.REVIEW
        else:
            decision = CompanyIdentityEvidence.Decision.VERIFIED
        evidence = CompanyIdentityEvidence.objects.create(
            challenge=challenge, observed_guid=observed_guid, observed_company=observed_company.strip(),
            payload_sha256=payload_sha256, observed_at=now, decision=decision,
        )
        challenge.consumed_at = now
        challenge.save(update_fields=["consumed_at"])
        return evidence


def verified_observation(*, company, connection_id, challenge_id):
    evidence = CompanyIdentityEvidence.objects.select_related("challenge").get(
        challenge_id=challenge_id, challenge__brand=company,
        challenge__connection_id=connection_id, challenge__connection__company=company,
        decision=CompanyIdentityEvidence.Decision.VERIFIED,
        challenge__consumed_at__isnull=False,
    )
    return VerifiedConnectionObservation(
        company.pk, connection_id, evidence.observed_guid, evidence.observed_at,
        "CONNECTOR_XML", evidence.challenge.connector_identifier,
    )
