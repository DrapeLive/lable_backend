from importlib import import_module

from django.db import migrations

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

FORWARD = """
CREATE FUNCTION public.sf_tally_source_review_guard() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    revision bigint;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM public.sf_dataset_require(OLD.action NOT IN ('TALLY_SOURCE_REQUEST', 'TALLY_SOURCE_REVIEW'),
            'Tally source review evidence is retained');
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
        PERFORM public.sf_dataset_require(NEW.action NOT IN ('TALLY_SOURCE_REQUEST', 'TALLY_SOURCE_REVIEW'),
            'Tally source review evidence must be appended');
        RETURN NEW;
    END IF;
    IF NEW.action NOT IN ('TALLY_SOURCE_REQUEST', 'TALLY_SOURCE_REVIEW') THEN RETURN NEW; END IF;

    SELECT workspace_revision INTO revision FROM public.business_brand
        WHERE id = NEW.company_id AND is_active FOR UPDATE;
    PERFORM public.sf_dataset_require(
        revision::text = NEW.details->>'source_revision'
        AND EXISTS (SELECT 1 FROM public.accounts_user
            WHERE id = NEW.actor_id AND brand_id = NEW.company_id AND is_active AND role = 'ADMIN')
        AND EXISTS (SELECT 1 FROM public.tally_tallycompanyconnection
            WHERE id = NEW.connection_id AND company_id = NEW.company_id AND dataset_observed_guid IS NOT NULL),
        'Tally source review requires the current workspace and exact company owner');
    IF NEW.action = 'TALLY_SOURCE_REQUEST' THEN
        PERFORM public.sf_dataset_require(EXISTS (
            SELECT 1 FROM public.tally_tallycompanyconnection
            WHERE id = NEW.connection_id
              AND dataset_observed_guid::text = NEW.details->'source_candidate'->>'company_guid'),
            'Tally source review requires the registered company GUID');
        RETURN NEW;
    END IF;
    PERFORM public.sf_dataset_require(
        pg_has_role(session_user, to_regrole('stockflow_tally_authority'), 'MEMBER')
        AND NEW.details->>'finding' IN ('split_verified', 'restore_verified', 'duplicate_verified', 'unresolved')
        AND NEW.details->>'evidence_digest' ~ '^[0-9a-f]{64}$'
        AND length(btrim(NEW.details->>'note')) BETWEEN 1 AND 500
        AND EXISTS (SELECT 1 FROM public.accounts_user
            WHERE id = NEW.actor_id AND brand_id = NEW.company_id AND is_active AND role = 'ADMIN'
              AND is_staff AND is_superuser)
        AND EXISTS (
            SELECT 1 FROM public.tally_tallymanagementaudit r
            JOIN public.tally_tallycompanyconnection c ON c.id = r.connection_id AND c.company_id = r.company_id
            WHERE r.id::text = NEW.details->>'request' AND r.action = 'TALLY_SOURCE_REQUEST'
              AND r.company_id = NEW.company_id AND r.connection_id = NEW.connection_id
              AND r.details->>'source_revision' = revision::text
              AND r.details->'source_candidate'->>'company_guid' = c.dataset_observed_guid::text
              AND r.actor_id <> NEW.actor_id
        )
        AND NOT EXISTS (SELECT 1 FROM public.tally_tallymanagementaudit existing
            WHERE existing.action = 'TALLY_SOURCE_REVIEW'
              AND existing.company_id = NEW.company_id AND existing.connection_id = NEW.connection_id
              AND existing.details->>'request' = NEW.details->>'request'),
        'Tally source review requires an independent decision on the current scoped request');
    NEW.details := NEW.details || jsonb_build_object('review_login', session_user);
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_tally_source_review_guard BEFORE INSERT OR UPDATE OR DELETE
ON public.tally_tallymanagementaudit FOR EACH ROW EXECUTE FUNCTION public.sf_tally_source_review_guard();

CREATE FUNCTION public.sf_tally_record_source_review(
    brand bigint, technical bigint, reviewer bigint, evidence jsonb
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    INSERT INTO public.tally_tallymanagementaudit (company_id, connection_id, actor_id, action, details, created_at)
        VALUES (brand, technical, reviewer, 'TALLY_SOURCE_REVIEW', evidence, statement_timestamp());
END;
$$;
REVOKE EXECUTE ON FUNCTION public.sf_tally_record_source_review(bigint,bigint,bigint,jsonb) FROM PUBLIC;
DO $$ BEGIN
    IF to_regrole('stockflow_tally_authority') IS NOT NULL THEN
        GRANT EXECUTE ON FUNCTION public.sf_tally_record_source_review(bigint,bigint,bigint,jsonb)
            TO stockflow_tally_authority;
    END IF;
END $$;
"""

REVERSE = """
DO $$ BEGIN
    PERFORM public.sf_dataset_require(NOT EXISTS (
        SELECT 1 FROM public.tally_tallymanagementaudit WHERE action IN ('TALLY_SOURCE_REQUEST', 'TALLY_SOURCE_REVIEW')
    ), 'Tally source review decisions must be retained before reversing this migration');
END $$;
DROP TRIGGER sf_tally_source_review_guard ON public.tally_tallymanagementaudit;
DROP FUNCTION public.sf_tally_source_review_guard();
DROP FUNCTION public.sf_tally_record_source_review(bigint,bigint,bigint,jsonb);
"""


class Migration(migrations.Migration):
    dependencies = [("tally", "0056_company_onboarding_authority")]
    operations = [PostgresSQL(FORWARD, REVERSE)]
