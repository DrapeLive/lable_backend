from importlib import import_module

from django.db import migrations

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

FORWARD = """
CREATE FUNCTION sf_tally_customer_continuity() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    previous tally_tallyledger%ROWTYPE;
    fresh tally_tallyledger%ROWTYPE;
    stable_identity boolean;
BEGIN
    IF OLD.dataset_id IS NULL OR OLD.tally_ledger_id IS NULL
        OR OLD.tally_ledger_id IS NOT DISTINCT FROM NEW.tally_ledger_id THEN RETURN NEW; END IF;
    SELECT * INTO previous FROM tally_tallyledger WHERE id = OLD.tally_ledger_id FOR SHARE;
    SELECT * INTO fresh FROM tally_tallyledger WHERE id = NEW.tally_ledger_id FOR SHARE;
    IF previous.connection_id = fresh.connection_id THEN RETURN NEW; END IF;
    PERFORM sf_dataset_read_committed();
    BEGIN
        stable_identity := previous.external_id::uuid <> '00000000-0000-0000-0000-000000000000'::uuid
                           AND previous.external_id::uuid = fresh.external_id::uuid;
    EXCEPTION WHEN invalid_text_representation THEN
        stable_identity := false;
    END;
    PERFORM sf_dataset_require(
        NEW.dataset_id = OLD.dataset_id AND NEW.company_id = OLD.company_id AND NEW.source = OLD.source
        AND (to_jsonb(NEW) - ARRAY['tally_ledger_id', 'tally_ancestry', 'agent_id', 'updated_at'])
            = (to_jsonb(OLD) - ARRAY['tally_ledger_id', 'tally_ancestry', 'agent_id', 'updated_at'])
        AND previous.company_id = OLD.company_id AND fresh.company_id = OLD.company_id
        AND (previous.customer_id IS NULL OR previous.customer_id = OLD.id)
        AND fresh.customer_id = OLD.id AND fresh.is_customer
        AND stable_identity
        AND EXISTS (
            SELECT 1 FROM business_commercialdataset d
            JOIN business_brand b ON b.id = d.brand_id
            JOIN tally_tallycompanyconnection retired ON retired.id = previous.connection_id
            JOIN tally_tallycompanyconnection dest ON dest.id = fresh.connection_id
            JOIN tally_tallyagent a ON a.connection_id = dest.id
            JOIN tally_companyidentitychallenge ch ON ch.connection_id = dest.id AND ch.connector_id = a.id
            JOIN tally_companyidentityevidence e ON e.challenge_id = ch.id
            WHERE d.id = OLD.dataset_id AND d.mode = 'TALLY' AND d.status = 'PREPARING'
              AND d.brand_id = OLD.company_id AND retired.company_id = d.brand_id AND dest.company_id = d.brand_id
              AND retired.dataset_id = d.id AND dest.dataset_id = d.id AND retired.retired_at IS NOT NULL
              AND dest.retired_at IS NULL AND dest.is_enabled AND b.first_managed_at IS NOT NULL
              AND NOT EXISTS (SELECT 1 FROM business_commercialdataset active
                              WHERE active.brand_id = b.id AND active.status = 'ACTIVE')
              AND retired.dataset_observed_guid = d.verified_tally_company_guid
              AND dest.dataset_observed_guid = d.verified_tally_company_guid
              AND a.is_preparation_only AND a.is_active AND a.revoked_at IS NULL
              AND ch.brand_id = b.id AND ch.workspace_revision = b.workspace_revision
              AND ch.credential_fingerprint = encode(sha256(convert_to(a.token_hash, 'UTF8')), 'hex')
              AND ch.expected_guid = d.verified_tally_company_guid AND e.observed_guid = ch.expected_guid
              AND e.decision = 'VERIFIED' AND e.observed_at = ch.consumed_at
              AND e.observed_at BETWEEN statement_timestamp() - interval '10 minutes' AND clock_timestamp()
              AND NOT EXISTS (
                  SELECT 1 FROM tally_companyidentitychallenge newer
                  JOIN tally_companyidentityevidence mismatch ON mismatch.challenge_id = newer.id
                  WHERE newer.brand_id = b.id AND newer.connection_id = dest.id
                    AND mismatch.decision = 'MISMATCH' AND mismatch.observed_at >= e.observed_at
              )
            FOR SHARE OF d, b, retired, dest, a, ch, e
        ), 'customer ledger changes between connections require verified closed-workspace continuity');
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_tally_customer_continuity_guard BEFORE UPDATE OF tally_ledger_id ON customers_customer
FOR EACH ROW EXECUTE FUNCTION sf_tally_customer_continuity();
"""

REVERSE = """
DROP TRIGGER sf_tally_customer_continuity_guard ON customers_customer;
DROP FUNCTION sf_tally_customer_continuity();
"""


class Migration(migrations.Migration):
    dependencies = [("tally", "0043_lifecycle_preparation")]
    operations = [PostgresSQL(FORWARD, REVERSE)]
