"""Bridge explicitly verified observations to commercial dataset identity."""

from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID

from django.core.exceptions import ValidationError
from django.utils import timezone

from apps.business.datasets import (
    VerifiedTallyCompanyIdentity, commercial_operation, commercial_relationship_write, persisted_brand_id,
)
from apps.business.models import CommercialDataset

from .models import TallyAgent, TallyCompanyConnection


@dataclass(frozen=True)
class VerifiedConnectionObservation:
    """An internal attestation from a trusted, authenticated XML verifier.

    A caller must establish provenance independently before creating this value.
    Existing connector and admin endpoints do not issue these attestations.
    """

    brand_id: int
    connection_id: int
    guid: UUID
    observed_at: datetime
    source: str
    connector_identifier: UUID


def identity_from_verified_connection(*, tenant, connection_id, observed_guid, verified_at):
    """Accept a trusted fresh verification of the GUID bound to this connection.

    This function does not query Tally. A caller must verify the observation
    independently before invoking it. Legacy name-based mappings are ineligible.
    """
    brand_id = persisted_brand_id(tenant)
    connection = TallyCompanyConnection.objects.only("external_id").get(
        company_id=brand_id, pk=connection_id,
    )
    try:
        expected = UUID(connection.external_id)
        observed = UUID(str(observed_guid))
    except (TypeError, ValueError) as exc:
        raise ValidationError("The connection and verified observation must identify a Tally company by GUID.") from exc
    if expected != observed:
        raise ValidationError("The verified Tally company GUID does not match the connection.")
    return VerifiedTallyCompanyIdentity(brand_id, observed, verified_at)


def bind_verified_connection(*, tenant, connection_id, dataset_id, observation):
    brand_id = persisted_brand_id(tenant)
    if (
        not isinstance(observation, VerifiedConnectionObservation)
        or observation.brand_id != brand_id
        or observation.connection_id != connection_id
        or observation.source != "CONNECTOR_XML"
        or not isinstance(observation.connector_identifier, UUID)
    ):
        raise ValidationError("Scoped connector XML evidence is required.")
    identity = VerifiedTallyCompanyIdentity(brand_id, observation.guid, observation.observed_at)
    now = timezone.now()
    if not now - timedelta(minutes=10) <= identity.verified_at <= now:
        raise ValidationError("Connector verification has expired or is dated in the future.")

    with commercial_relationship_write(), commercial_operation(brand_id):
        connection = TallyCompanyConnection.objects.select_for_update().get(
            company_id=brand_id, pk=connection_id,
        )
        if connection.retired_at is not None:
            raise ValidationError("A retired technical connection requires the approved restoration lifecycle.")
        dataset = CommercialDataset.objects.select_for_update(no_key=True).get(
            brand_id=brand_id, pk=dataset_id,
        )
        if (
            dataset.mode != CommercialDataset.Mode.TALLY
            or dataset.status == CommercialDataset.Status.ARCHIVED
            or dataset.verified_tally_company_guid != identity.guid
            or dataset.tally_successor_review_id != connection.successor_review_id
        ):
            raise ValidationError("The dataset is not an eligible match for the observed company.")
        identity_from_verified_connection(
            tenant=tenant, connection_id=connection_id, observed_guid=identity.guid,
            verified_at=identity.verified_at,
        )
        if not TallyAgent.objects.select_for_update(no_key=True).filter(
            connection=connection, identifier=observation.connector_identifier,
            is_active=True, revoked_at__isnull=True,
        ).exists():
            raise ValidationError("The observation must come from this connection's active connector.")
        if connection.dataset_id == dataset.pk:
            return connection
        connection.dataset = dataset
        connection.dataset_observed_guid = identity.guid
        connection.dataset_verified_at = identity.verified_at
        connection.dataset_verification_connector = observation.connector_identifier
        connection.dataset_verification_source = observation.source
        connection.save(update_fields=[
            "dataset", "dataset_observed_guid", "dataset_verified_at",
            "dataset_verification_connector", "dataset_verification_source", "updated_at",
        ])
        return connection
