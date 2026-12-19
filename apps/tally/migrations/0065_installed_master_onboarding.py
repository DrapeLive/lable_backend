from importlib import import_module

from django.db import migrations


previous = import_module("apps.tally.migrations.0056_company_onboarding_authority")
ORIGINAL = previous.FORWARD.split("CREATE TRIGGER", 1)[0].replace("CREATE FUNCTION", "CREATE OR REPLACE FUNCTION", 1)
FORWARD = ORIGINAL.replace(
    "    target_revision bigint;",
    "    target_revision bigint;\n    trusted_installed boolean;",
).replace(
    "    IF NEW.action = 'YEAR_AUTH_REQUEST' THEN RETURN NEW; END IF;",
    """    IF NEW.action = 'YEAR_AUTH_REQUEST' THEN RETURN NEW; END IF;
    SELECT (CASE NEW.action
        WHEN 'YEAR_AUTH_PREPARE' THEN NEW.details->'scope'->>'automatic_contract'
        WHEN 'YEAR_AUTH_ACTIVATE' THEN (
            SELECT a.details->'scope'->>'automatic_contract' FROM public.tally_tallymanagementaudit a
            WHERE a.id::text = NEW.details->>'preparation' AND a.action = 'YEAR_AUTH_PREPARE'
              AND a.company_id = NEW.company_id AND a.connection_id = NEW.connection_id AND a.actor_id = NEW.actor_id
        ) END = 'TALLY_XML_INITIAL_MASTERS_V1')
        AND NEW.actor_id = (SELECT a.actor_id FROM public.tally_tallymanagementaudit a
                            WHERE a.company_id = NEW.company_id AND a.connection_id = NEW.connection_id
                              AND a.action = 'SETUP_PAIRING_REDEEMED' ORDER BY a.id DESC LIMIT 1)
      INTO trusted_installed;
    trusted_installed := coalesce(trusted_installed, false);
""",
).replace(
    "AND EXISTS (SELECT 1 FROM public.accounts_user WHERE id = NEW.actor_id AND is_staff AND is_superuser),",
    "AND (trusted_installed OR EXISTS (SELECT 1 FROM public.accounts_user WHERE id = NEW.actor_id AND is_staff AND is_superuser)),",
).replace(
    "request_actor <> NEW.actor_id",
    "(request_actor <> NEW.actor_id OR trusted_installed AND request_actor = NEW.actor_id)",
)


class Migration(migrations.Migration):
    dependencies = [("tally", "0064_financial_baseline_authority")]
    operations = [previous.PostgresSQL(FORWARD, ORIGINAL)]
