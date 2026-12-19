from importlib import import_module

from django.db import migrations

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

FORWARD = """
CREATE FUNCTION public.sf_tally_year_authority() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    revision bigint;
    request_actor bigint;
    valid_owner boolean;
    latest_preparation bigint;
    target_revision bigint;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM public.sf_dataset_require(
            left(OLD.action, 10) <> 'YEAR_AUTH_', 'company onboarding decisions are retained');
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
        PERFORM public.sf_dataset_require(
            left(NEW.action, 10) <> 'YEAR_AUTH_', 'company onboarding decisions must be appended');
        RETURN NEW;
    END IF;
    IF left(NEW.action, 10) <> 'YEAR_AUTH_' THEN RETURN NEW; END IF;

    SELECT workspace_revision INTO revision FROM public.business_brand
        WHERE id = NEW.company_id AND is_active FOR UPDATE;
    SELECT EXISTS (SELECT 1 FROM public.tally_tallycompanyconnection c
        WHERE c.id = NEW.connection_id AND c.company_id = NEW.company_id) INTO valid_owner;
    PERFORM public.sf_dataset_require(revision IS NOT NULL AND valid_owner
        AND (NEW.details->>'source_revision') = revision::text
        AND EXISTS (SELECT 1 FROM public.accounts_user WHERE id = NEW.actor_id
                    AND brand_id = NEW.company_id AND is_active AND role = 'ADMIN'),
        'company onboarding requires the current workspace and exact company owner');

    IF NEW.action = 'YEAR_AUTH_REQUEST' THEN RETURN NEW; END IF;
    PERFORM public.sf_dataset_require(
        pg_has_role(session_user, to_regrole('stockflow_tally_authority'), 'MEMBER')
        AND EXISTS (SELECT 1 FROM public.accounts_user WHERE id = NEW.actor_id AND is_staff AND is_superuser),
        'company onboarding decisions require the independent authority login');
    NEW.details := NEW.details || jsonb_build_object('review_login', session_user);
    SELECT CASE WHEN action = 'YEAR_AUTH_PREPARE' THEN id END
      INTO latest_preparation FROM public.tally_tallymanagementaudit
      WHERE company_id = NEW.company_id AND connection_id = NEW.connection_id
        AND action IN ('YEAR_AUTH_PREPARE', 'YEAR_AUTH_REVOKE')
      ORDER BY id DESC LIMIT 1;
    IF NEW.action = 'YEAR_AUTH_PREPARE' THEN
        SELECT actor_id INTO request_actor FROM public.tally_tallymanagementaudit
        WHERE id::text = NEW.details->>'request' AND action = 'YEAR_AUTH_REQUEST'
          AND company_id = NEW.company_id AND connection_id = NEW.connection_id
          AND details->>'source_revision' = revision::text;
        PERFORM public.sf_dataset_require(request_actor IS NOT NULL AND request_actor <> NEW.actor_id
            AND latest_preparation IS NULL AND NOT EXISTS (
                SELECT 1 FROM public.tally_tallymanagementaudit prior
                  WHERE prior.company_id = NEW.company_id AND prior.action = 'YEAR_AUTH_PREPARE'
                    AND prior.details->'scope'->>'epoch' = NEW.details->'scope'->>'epoch'
                    AND prior.details->'scope'->>'company_guid' <> NEW.details->'scope'->>'company_guid'
            ),
            'company preparation requires an independent review of the current request');
    ELSE
        PERFORM public.sf_dataset_require(NEW.action IN ('YEAR_AUTH_ACTIVATE', 'YEAR_AUTH_REVOKE')
            AND latest_preparation::text = NEW.details->>'preparation',
            'activation and revocation require a current independent preparation decision');
        IF NEW.action = 'YEAR_AUTH_ACTIVATE' THEN
            SELECT actor_id INTO request_actor FROM public.tally_tallymanagementaudit
              WHERE id::text = NEW.details->>'request' AND action = 'YEAR_AUTH_REQUEST'
                AND company_id = NEW.company_id AND connection_id = NEW.connection_id
                AND details->>'source_revision' = revision::text;
            target_revision := CASE WHEN revision = 0 THEN 1 ELSE revision + 2 END;
            IF NEW.details->>'adopt_active' = 'true' THEN
                PERFORM public.sf_dataset_require(EXISTS (
                    SELECT 1 FROM public.tally_tallycompanyconnection c
                    JOIN public.business_commercialdataset d ON d.id = c.dataset_id
                    WHERE c.id = NEW.connection_id AND d.brand_id = NEW.company_id
                      AND d.status = 'ACTIVE' AND d.mode = 'TALLY'
                ), 'existing company approval requires the active Tally dataset');
                target_revision := revision;
            END IF;
            PERFORM public.sf_dataset_require(request_actor IS NOT NULL AND request_actor <> NEW.actor_id
                AND NEW.details->>'target_revision' = target_revision::text,
                'activation requires independent review of the current request and next workspace');
        END IF;
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_tally_year_authority BEFORE INSERT OR UPDATE OR DELETE
ON public.tally_tallymanagementaudit FOR EACH ROW EXECUTE FUNCTION public.sf_tally_year_authority();

CREATE FUNCTION public.sf_tally_record_year_decision(
    brand bigint, technical bigint, reviewer bigint, decision text, evidence jsonb
) RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    PERFORM public.sf_dataset_require(decision IN ('YEAR_AUTH_PREPARE', 'YEAR_AUTH_ACTIVATE', 'YEAR_AUTH_REVOKE')
        AND pg_has_role(session_user, to_regrole('stockflow_tally_authority'), 'MEMBER'),
        'an independent reviewer must record the company decision');
    INSERT INTO public.tally_tallymanagementaudit (company_id, connection_id, actor_id, action, details, created_at)
        VALUES (brand, technical, reviewer, decision, evidence, statement_timestamp());
    IF decision = 'YEAR_AUTH_REVOKE' THEN
        UPDATE public.tally_tallysyncrequest
            SET status = 'FAILED', completed_at = statement_timestamp(),
                error_message = 'The company onboarding approval was revoked before work started.'
          WHERE connection_id = technical AND company_id = brand AND status = 'QUEUED'
            AND workspace_revision IS NOT DISTINCT FROM NULLIF((evidence->>'source_revision')::bigint, 0);
    END IF;
END;
$$;
REVOKE EXECUTE ON FUNCTION public.sf_tally_record_year_decision(bigint,bigint,bigint,text,jsonb) FROM PUBLIC;
"""

REVERSE = """
DO $$ BEGIN
    PERFORM public.sf_dataset_require(NOT EXISTS (
        SELECT 1 FROM public.tally_tallymanagementaudit WHERE left(action, 10) = 'YEAR_AUTH_'
    ), 'company onboarding decisions must be retained before reversing this migration');
END $$;
DROP TRIGGER sf_tally_year_authority ON public.tally_tallymanagementaudit;
DROP FUNCTION public.sf_tally_year_authority();
DROP FUNCTION public.sf_tally_record_year_decision(bigint,bigint,bigint,text,jsonb);
"""


class Migration(migrations.Migration):
    dependencies = [("tally", "0055_customer_dispatch_voucher_type")]
    operations = [PostgresSQL(FORWARD, REVERSE)]
