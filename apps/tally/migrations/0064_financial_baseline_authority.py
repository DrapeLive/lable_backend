from importlib import import_module

from django.db import migrations

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

FORWARD = """
CREATE FUNCTION public.sf_tally_financial_baseline_authority() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE
    revision bigint;
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM public.sf_dataset_require(OLD.action <> 'FINANCIAL_BASELINE_REVIEW',
            'financial baseline reviews are retained');
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    END IF;
    IF NEW.action <> 'FINANCIAL_BASELINE_REVIEW' THEN RETURN NEW; END IF;

    SELECT workspace_revision INTO revision FROM public.business_brand
        WHERE id = NEW.company_id AND is_active FOR UPDATE;
    PERFORM public.sf_dataset_require(TG_OP = 'INSERT'
        AND pg_has_role(session_user, to_regrole('stockflow_tally_authority'), 'MEMBER')
        AND revision::text = NEW.details->'binding'->>'workspace_revision'
        AND EXISTS (SELECT 1 FROM public.accounts_user WHERE id = NEW.actor_id AND brand_id = NEW.company_id
                    AND is_active AND role = 'ADMIN' AND is_staff AND is_superuser)
        AND EXISTS (
            SELECT 1 FROM public.tally_tallycompanyconnection c
            JOIN public.business_commercialdataset d ON d.id = c.dataset_id
            JOIN public.tally_tallymanagementaudit a ON a.connection_id = c.id AND a.company_id = c.company_id
            JOIN public.tally_tallymanagementaudit p ON p.id::text = a.details->>'preparation'
                AND p.action = 'YEAR_AUTH_PREPARE' AND p.connection_id = c.id AND p.company_id = c.company_id
            JOIN public.tally_tallymanagementaudit r ON r.id::text = a.details->>'request'
                AND r.action = 'YEAR_AUTH_REQUEST' AND r.connection_id = c.id AND r.company_id = c.company_id
            WHERE c.id = NEW.connection_id AND c.company_id = NEW.company_id AND c.is_enabled
              AND d.brand_id = NEW.company_id AND d.status = 'ACTIVE' AND d.mode = 'TALLY'
              AND a.id::text = NEW.details->'binding'->>'onboarding' AND a.action = 'YEAR_AUTH_ACTIVATE'
              AND a.details->>'target_revision' = revision::text AND r.actor_id <> NEW.actor_id
              AND p.details->'scope'->>'epoch' = NEW.details->'binding'->>'epoch'
              AND p.details->'scope'->>'credential' = NEW.details->'binding'->>'credential'
        ), 'financial baseline reviews require the independent authority and current company');
    NEW.details := NEW.details || jsonb_build_object('review_login', session_user);
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_tally_financial_baseline_authority BEFORE INSERT OR UPDATE OR DELETE
ON public.tally_tallymanagementaudit FOR EACH ROW EXECUTE FUNCTION public.sf_tally_financial_baseline_authority();
CREATE UNIQUE INDEX sf_tally_financial_baseline_run ON public.tally_tallymanagementaudit
    (connection_id, (details->>'run')) WHERE action = 'FINANCIAL_BASELINE_REVIEW';

CREATE FUNCTION public.sf_tally_record_financial_baseline(brand bigint, technical bigint, reviewer bigint, evidence jsonb)
RETURNS void LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    INSERT INTO public.tally_tallymanagementaudit (company_id, connection_id, actor_id, action, details, created_at)
    VALUES (brand, technical, reviewer, 'FINANCIAL_BASELINE_REVIEW', evidence, statement_timestamp());
END;
$$;
REVOKE EXECUTE ON FUNCTION public.sf_tally_record_financial_baseline(bigint,bigint,bigint,jsonb) FROM PUBLIC;
DO $$ BEGIN
    IF to_regrole('stockflow_tally_authority') IS NOT NULL THEN
        GRANT EXECUTE ON FUNCTION public.sf_tally_record_financial_baseline(bigint,bigint,bigint,jsonb)
            TO stockflow_tally_authority;
    END IF;
END $$;
"""

REVERSE = """
DO $$ BEGIN
    PERFORM public.sf_dataset_require(NOT EXISTS (
        SELECT 1 FROM public.tally_tallymanagementaudit WHERE action = 'FINANCIAL_BASELINE_REVIEW'
    ), 'financial baseline reviews must be retained');
END $$;
DROP TRIGGER sf_tally_financial_baseline_authority ON public.tally_tallymanagementaudit;
DROP INDEX public.sf_tally_financial_baseline_run;
DROP FUNCTION public.sf_tally_financial_baseline_authority();
DROP FUNCTION public.sf_tally_record_financial_baseline(bigint,bigint,bigint,jsonb);
"""


class Migration(migrations.Migration):
    dependencies = [("tally", "0063_sales_rules")]
    operations = [PostgresSQL(FORWARD, REVERSE)]
