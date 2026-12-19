from datetime import timedelta
from secrets import compare_digest, token_urlsafe
from uuid import uuid4

from django.utils import timezone
from rest_framework.exceptions import PermissionDenied
from rest_framework.response import Response

from apps.business.datasets import VerifiedTallyCompanyIdentity, commercial_operation, prepare_tally_dataset
from apps.business.models import CommercialDataset

from . import fleet
from .company_observations import consume_challenge, issue_challenge, verified_observation
from .connection_lifecycle import matches_identifier
from .dataset_identity import bind_verified_connection
from .models import (
    CompanyIdentityEvidence, TallyAgent, TallyCompanyConnection, TallyFleetState, TallyManagementAudit,
    TallySyncRequest, TallySyncRun,
)
from .observation_views import IdentityChallengeResponse
from .operating_scope import operational_connections
from .scheduling import active_request_administrator
from .source_reviews import qualified_successor, successor_for_invitation


ISSUED = "SETUP_PAIRING_ISSUED"
REDEEMED = "SETUP_PAIRING_REDEEMED"
YEAR_ENROLLED = "FINANCIAL_YEAR_DEVICE_ENROLLED"
LIFETIME = timedelta(minutes=5)
PRIVATE = {"Cache-Control": "private, no-store"}


def issue_setup_code(brand, actor, device, context, *, company_guid=None, successor=None):
    secret = token_urlsafe(32)
    invitation = TallyManagementAudit.objects.create(company=brand, actor=actor, action=ISSUED,
        details={"device": str(device), "digest": fleet.digest(secret), "workspace": context.event_scope,
                 "company_guid": str(company_guid) if company_guid else None,
                 **({"successor_review": successor.pk, "company_name": qualified_successor(successor)["company"]}
                    if successor else {})})
    return Response({"code": f"sfp2.{invitation.pk}.{secret}", "invitation": str(invitation.pk),
                     "expires_at": invitation.created_at + LIFETIME}, status=201, headers=PRIVATE)


def redeem_setup_code(data, device, denied):
    code = data["code"]
    parts = code.split(".") if len(code) <= 120 else []
    if (len(parts) != 3 or not parts[1].isascii() or not parts[1].isdigit()
            or len(parts[1]) > 18 or len(parts[2]) != 43 or not device or not device.int):
        raise PermissionDenied(denied)
    invitation = TallyManagementAudit.objects.select_related("company", "actor").filter(
        pk=int(parts[1]), action=ISSUED,
    ).first()
    if (not invitation or invitation.details.get("device") != str(device)
            or not compare_digest(invitation.details.get("digest", ""), fleet.digest(parts[2]))):
        raise PermissionDenied(denied)

    brand = invitation.company
    with commercial_operation(brand.pk) as context:
        audit = TallyManagementAudit.objects.filter(company=brand)
        expected_guid = invitation.details.get("company_guid")
        if (timezone.now() >= invitation.created_at + LIFETIME
                or invitation.details["workspace"] != context.event_scope or not context.available
                or not active_request_administrator(invitation.actor_id, brand.pk)
                or (not expected_guid and operational_connections(brand.pk).exists())
                or audit.filter(action=REDEEMED, details__invitation=invitation.pk).exists()
                or audit.filter(action=ISSUED, details__device=str(device), pk__gt=invitation.pk).exists()):
            raise PermissionDenied(denied)

        successor, runtime = None, None
        if review_id := invitation.details.get("successor_review"):
            successor = successor_for_invitation(brand.pk, context, expected_guid,
                                                 invitation.details["company_name"], review_id)
            if not successor:
                raise PermissionDenied("The verified successor is unavailable for this workspace.")
            runtime = qualified_successor(successor)
        if data.get("inspect_successor") is True:
            return Response({"successor": runtime}, headers=PRIVATE)

        serializer = IdentityChallengeResponse(data=data)
        serializer.is_valid(raise_exception=True)
        observation = serializer.validated_data
        company_guid = observation["observed_guid"]
        name = observation["observed_company"]
        if not company_guid.int or (expected_guid and str(company_guid) != expected_guid):
            raise PermissionDenied("Tally did not return the selected company GUID.")
        if runtime and (name != runtime["company"] or data.get("successor_observation") != {
                key: runtime[key] for key in ("epoch", "endpoint", "data_directory", "provider_version",
                                              "starting_from", "books_from")}):
            raise PermissionDenied("The selected company runtime or fiscal period differs from the verified split.")

        # Only the same device can retry its own unfinished company setup.
        identity = str(company_guid)
        connections = TallyCompanyConnection.objects.filter(company=brand, retired_at__isnull=True)
        if successor:
            connections = connections.filter(successor_review=successor)
        existing = [row for row in connections
                    if matches_identifier(row, identity)]
        dataset = None
        if existing:
            if (len(existing) != 1 or existing[0].name.casefold() != name.casefold()
                    or existing[0].successor_review_id != (successor.pk if successor else None)
                    or not existing[0].dataset_id or existing[0].dataset.status != CommercialDataset.Status.PREPARING
                    or not audit.filter(action=REDEEMED, connection=existing[0], details__device=str(device)).exists()):
                raise PermissionDenied("This Tally company ID is already registered. Use the existing setup for the original company, "
                                       "or request source review in Tally Integration for a split, restore or copy.")
            technical = existing[0]
            agent = TallyAgent.objects.filter(connection=technical, is_preparation_only=True, is_active=True,
                                            revoked_at__isnull=True).first()
            if not agent:
                raise PermissionDenied("This Tally company needs connector recovery.")
        else:
            if successor:
                dataset, created = prepare_tally_dataset(tenant=brand,
                    identity=VerifiedTallyCompanyIdentity(brand.pk, company_guid, timezone.now()),
                    name=name, successor_review=successor)
                if not created:
                    raise PermissionDenied("Use recovery or the existing setup for this verified successor.")
            technical = TallyCompanyConnection.objects.create(company=brand, external_id=identity, name=name,
                                                              successor_review=successor)
            agent = TallyAgent.objects.create(connection=technical, is_preparation_only=True)

        token = agent.issue_token()
        agent.save()
        challenge = issue_challenge(company=brand, connection_id=technical.pk, actor=invitation.actor)
        result = consume_challenge(agent, challenge.pk, **observation)
        if result.decision != CompanyIdentityEvidence.Decision.VERIFIED:
            raise PermissionDenied("Tally returned a different company identity.")
        verified = verified_observation(company=brand, connection_id=technical.pk, challenge_id=challenge.pk)
        if dataset is None:
            dataset, _ = prepare_tally_dataset(tenant=brand,
                identity=VerifiedTallyCompanyIdentity(brand.pk, verified.guid, verified.observed_at),
                name=name[:200], successor_review=successor)
        if dataset.status != CommercialDataset.Status.PREPARING:
            raise PermissionDenied("This company requires the existing activation or restoration workflow.")
        bind_verified_connection(tenant=brand, connection_id=technical.pk, dataset_id=dataset.pk, observation=verified)
        TallyManagementAudit.objects.create(company=brand, actor=invitation.actor, connection=technical,
            action=REDEEMED, details={"invitation": invitation.pk, "device": str(device), "challenge": str(challenge.pk)})
        from .company_onboarding import enabled

        installed = _enroll_prepared_year(technical, agent, context, invitation.actor, device) if expected_guid or enabled() else {}
        return Response({"company_guid": identity, "company": name, "business": brand.name,
                         "token": token, "preparation_only": True, "successor": runtime, **installed}, status=201, headers=PRIVATE)


def _enroll_prepared_year(technical, agent, context, actor, device):
    from .company_onboarding import enabled
    from .master_sync import financial_year_switch_configured, require_actual_database

    if not financial_year_switch_configured(context.brand_id):
        return {}
    durable = enabled()
    if not durable:
        require_actual_database(database_anchor_only=True)
    source = operational_connections(context.brand_id, context=context).first()
    source_state = fleet.state_for(source) if source else None
    if (source and (not source_state or not fleet.current_credential(source_state))) or (not source and not durable):
        raise PermissionDenied("The current company needs a verified fleet before enrolling the next financial year.")

    technical.refresh_from_db()
    revision = context.revision if durable else context.provenance
    scope = fleet.scope_for(technical, agent, revision=revision)
    state, _ = TallyFleetState.objects.get_or_create(connection=technical, workspace_revision=revision,
                                                     defaults={"scope": scope})
    if (state.pause or any(entry.get("installation") != str(device) or entry.get("window") or entry.get("last_window")
                           for entry in state.installations.values())
            or TallySyncRequest.objects.filter(connection=technical, status="CLAIMED").exists()
            or TallySyncRun.objects.filter(connection=technical, status="RUNNING").exists()):
        raise PermissionDenied("Use the existing installation for this financial year.")
    secret, key = token_urlsafe(32), str(uuid4())
    state.scope = scope
    state.installations = {key: {"installation": str(device), "secret": fleet.digest(secret),
                                "protocol": fleet.PROTOCOL, "enrolled_at": timezone.now().isoformat()}}
    state.save(update_fields=["scope", "installations"])
    fleet.audit(state, YEAR_ENROLLED, actor, fleet_id=state.pk, enrollment=key, credential=scope["credential"])
    return {"installation": key, "secret": secret}
