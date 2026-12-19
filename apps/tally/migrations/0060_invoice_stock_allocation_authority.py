from importlib import import_module

from django.db import migrations

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

FORWARD = """
CREATE FUNCTION public.sf_tally_invoice_allocation_authority() RETURNS trigger
LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM public.sf_dataset_require(OLD.action <> 'INVOICE_STOCK_ALLOCATION_REVIEW',
            'invoice stock allocation reviews are retained');
        IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    END IF;
    IF NEW.action <> 'INVOICE_STOCK_ALLOCATION_REVIEW' THEN RETURN NEW; END IF;
    PERFORM public.sf_dataset_require(TG_OP = 'INSERT'
        AND pg_has_role(session_user, to_regrole('stockflow_tally_authority'), 'MEMBER')
        AND EXISTS (SELECT 1 FROM public.accounts_user WHERE id = NEW.actor_id AND brand_id = NEW.company_id
                    AND is_active AND role = 'ADMIN' AND is_staff AND is_superuser)
        AND EXISTS (SELECT 1 FROM public.tally_tallycompanyconnection
                    WHERE id = NEW.connection_id AND company_id = NEW.company_id AND is_enabled),
        'invoice stock allocation reviews require the independent authority login and exact company');
    NEW.details := NEW.details || jsonb_build_object('review_login', session_user);
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_tally_invoice_allocation_authority BEFORE INSERT OR UPDATE OR DELETE
ON public.tally_tallymanagementaudit FOR EACH ROW EXECUTE FUNCTION public.sf_tally_invoice_allocation_authority();

CREATE FUNCTION public.sf_tally_record_invoice_allocation(brand bigint, technical bigint, reviewer bigint, evidence jsonb)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public AS $$
DECLARE inserted_id bigint;
BEGIN
    INSERT INTO public.tally_tallymanagementaudit (company_id, connection_id, actor_id, action, details, created_at)
    VALUES (brand, technical, reviewer, 'INVOICE_STOCK_ALLOCATION_REVIEW', evidence, statement_timestamp())
    RETURNING id INTO inserted_id;
    RETURN inserted_id;
END;
$$;
REVOKE EXECUTE ON FUNCTION public.sf_tally_record_invoice_allocation(bigint,bigint,bigint,jsonb) FROM PUBLIC;
DO $$ BEGIN
    IF to_regrole('stockflow_tally_authority') IS NOT NULL THEN
        GRANT EXECUTE ON FUNCTION public.sf_tally_record_invoice_allocation(bigint,bigint,bigint,jsonb)
            TO stockflow_tally_authority;
    END IF;
END $$;
"""

REVERSE = """
DO $$ BEGIN
    PERFORM public.sf_dataset_require(NOT EXISTS (
        SELECT 1 FROM public.tally_tallymanagementaudit WHERE action = 'INVOICE_STOCK_ALLOCATION_REVIEW'
    ), 'invoice stock allocation reviews must be retained');
END $$;
DROP TRIGGER sf_tally_invoice_allocation_authority ON public.tally_tallymanagementaudit;
DROP FUNCTION public.sf_tally_invoice_allocation_authority();
DROP FUNCTION public.sf_tally_record_invoice_allocation(bigint,bigint,bigint,jsonb);
"""


class Migration(migrations.Migration):
    dependencies = [("tally", "0059_invoice_class_authority")]
    operations = [PostgresSQL(FORWARD, REVERSE)]
