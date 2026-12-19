from importlib import import_module

from django.db import migrations

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

FORWARD = """
CREATE FUNCTION public.sf_tally_stamp_lifecycle_authority() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    IF left(NEW.action, 10) <> 'LIFECYCLE_' THEN RETURN NEW; END IF;
    PERFORM public.sf_dataset_require(
        pg_has_role(session_user, to_regrole('stockflow_lifecycle_rehearsal'), 'MEMBER'),
        'lifecycle audit requires an authorized rehearsal login');
    IF NEW.action = 'LIFECYCLE_CONTINUITY_AUTH' THEN
        NEW.details := NEW.details || jsonb_build_object(
            'transaction_id', pg_current_xact_id()::text, 'backend_pid', pg_backend_pid());
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_tally_lifecycle_authority BEFORE INSERT ON public.tally_tallymanagementaudit
FOR EACH ROW EXECUTE FUNCTION public.sf_tally_stamp_lifecycle_authority();

CREATE FUNCTION public.sf_tally_require_continuity_authority() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
DECLARE
    previous_conn bigint;
    fresh_conn bigint;
BEGIN
    IF OLD.dataset_id IS NULL OR OLD.tally_ledger_id IS NULL
        OR OLD.tally_ledger_id IS NOT DISTINCT FROM NEW.tally_ledger_id THEN RETURN NEW; END IF;
    SELECT connection_id INTO previous_conn FROM public.tally_tallyledger
        WHERE id = OLD.tally_ledger_id FOR SHARE;
    SELECT connection_id INTO fresh_conn FROM public.tally_tallyledger
        WHERE id = NEW.tally_ledger_id FOR SHARE;
    IF previous_conn = fresh_conn THEN RETURN NEW; END IF;
    PERFORM public.sf_dataset_require(
        pg_has_role(session_user, to_regrole('stockflow_lifecycle_rehearsal'), 'MEMBER')
        AND EXISTS (
            SELECT 1 FROM public.tally_tallymanagementaudit a
            JOIN public.business_brand b ON b.id = a.company_id
            WHERE a.company_id = OLD.company_id AND a.connection_id = fresh_conn
              AND a.action = 'LIFECYCLE_CONTINUITY_AUTH'
              AND a.details @> jsonb_build_object(
                'purpose', 'RESTORE', 'dataset_id', OLD.dataset_id,
                'customer_id', OLD.id, 'previous_ledger_id', OLD.tally_ledger_id,
                'operational_ledger_id', NEW.tally_ledger_id, 'revision', b.workspace_revision,
                'transaction_id', pg_current_xact_id()::text, 'backend_pid', pg_backend_pid())
        ), 'customer ledger transition requires transaction-scoped lifecycle authorization');
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_tally_continuity_authority BEFORE UPDATE OF tally_ledger_id ON public.customers_customer
FOR EACH ROW EXECUTE FUNCTION public.sf_tally_require_continuity_authority();
"""

REVERSE = """
DROP TRIGGER sf_tally_continuity_authority ON public.customers_customer;
DROP FUNCTION public.sf_tally_require_continuity_authority();
DROP TRIGGER sf_tally_lifecycle_authority ON public.tally_tallymanagementaudit;
DROP FUNCTION public.sf_tally_stamp_lifecycle_authority();
"""


class Migration(migrations.Migration):
    dependencies = [("tally", "0044_customer_continuity")]
    operations = [PostgresSQL(FORWARD, REVERSE)]
