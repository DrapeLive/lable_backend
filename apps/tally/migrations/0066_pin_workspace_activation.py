from importlib import import_module

from django.db import migrations


previous = import_module("apps.tally.migrations.0065_installed_master_onboarding")
request_guard = "    IF NEW.action = 'YEAR_AUTH_REQUEST' THEN RETURN NEW; END IF;"
FORWARD = previous.FORWARD.replace(request_guard, request_guard + """

    -- The application verifies the PIN against the signed switch preview in the
    -- same transaction that archives the current company and activates the next.
    IF NEW.action = 'YEAR_AUTH_ACTIVATE' AND NEW.details ? 'pin_preview_sha256' THEN
        PERFORM public.sf_dataset_require(
            revision > 0 AND NEW.details->>'target_revision' = (revision + 2)::text
            AND NEW.details->>'adopt_active' = 'false'
            AND NEW.details->>'pin_preview_sha256' ~ '^[0-9a-f]{64}$'
            AND EXISTS (
                SELECT 1 FROM public.tally_tallymanagementaudit r
                WHERE r.id::text = NEW.details->>'request' AND r.action = 'YEAR_AUTH_REQUEST'
                  AND r.company_id = NEW.company_id AND r.connection_id = NEW.connection_id
                  AND r.actor_id = NEW.actor_id AND r.details->>'source_revision' = revision::text
            ) AND EXISTS (
                SELECT 1 FROM public.tally_tallycompanyconnection c
                JOIN public.business_commercialdataset d ON d.id = c.dataset_id
                JOIN public.business_commercialdataset s ON s.id::text = NEW.details->>'source_dataset'
                JOIN public.tally_tallycompanyconnection outgoing ON outgoing.dataset_id = s.id
                JOIN public.tally_tallyfleetstate fleet ON fleet.connection_id = outgoing.id
                JOIN LATERAL (
                    SELECT a.id, a.action, a.details FROM public.tally_tallymanagementaudit a
                    WHERE a.connection_id = c.id AND a.company_id = NEW.company_id
                      AND a.action IN ('YEAR_AUTH_PREPARE', 'YEAR_AUTH_REVOKE')
                    ORDER BY a.id DESC LIMIT 1
                ) p ON p.id::text = NEW.details->>'preparation' AND p.action = 'YEAR_AUTH_PREPARE'
                WHERE c.id = NEW.connection_id AND c.company_id = NEW.company_id
                  AND c.is_enabled AND c.retired_at IS NULL AND c.successor_review_id IS NULL
                  AND c.dataset_verification_source = 'CONNECTOR_XML' AND c.dataset_verified_at IS NOT NULL
                  AND c.dataset_observed_guid = d.verified_tally_company_guid
                  AND p.details->'scope'->>'company_guid' = d.verified_tally_company_guid::text
                  AND s.brand_id = NEW.company_id AND d.brand_id = NEW.company_id
                  AND s.mode = 'TALLY' AND d.mode = 'TALLY' AND s.status = 'ACTIVE'
                  AND d.status IN ('PREPARING', 'ARCHIVED')
                  AND (d.status = 'ARCHIVED' OR p.details->>'source_revision' = revision::text)
                  AND s.tally_successor_review_id IS NULL AND d.tally_successor_review_id IS NULL
                  AND s.verified_tally_company_guid <> d.verified_tally_company_guid
                  AND outgoing.company_id = NEW.company_id AND outgoing.is_enabled
                  AND outgoing.retired_at IS NULL AND outgoing.successor_review_id IS NULL
                  AND fleet.workspace_revision = revision AND fleet.pause->>'purpose' = 'RETIREMENT'
                  AND NOT EXISTS (
                      SELECT 1 FROM public.business_commercialdataset alias
                      WHERE alias.brand_id = NEW.company_id AND alias.id NOT IN (s.id, d.id)
                        AND alias.verified_tally_company_guid IN (s.verified_tally_company_guid, d.verified_tally_company_guid)
                  )
            ), 'PIN approval requires the current drained workspace and a verified independent company');
        RETURN NEW;
    END IF;
""")


class Migration(migrations.Migration):
    dependencies = [("tally", "0065_installed_master_onboarding")]
    operations = [previous.previous.PostgresSQL(FORWARD, previous.FORWARD)]
