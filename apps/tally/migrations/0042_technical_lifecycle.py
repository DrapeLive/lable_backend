from importlib import import_module

from django.db import migrations, models


relationships = import_module("apps.business.migrations.0005_commercial_relationship_guards")
history = " OR ".join(
    f"EXISTS (SELECT 1 FROM tally_{table} WHERE connection_id = OLD.id)"
    for table in (*relationships.HISTORY, "tallyagent", "companyidentitychallenge")
)


FORWARD = f"""
CREATE FUNCTION sf_tally_guard_technical_identity() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM sf_dataset_read_committed();
        PERFORM sf_dataset_require(OLD.retired_at IS NULL AND NOT ({history}),
            'technical connection history must be retained');
        RETURN OLD;
    END IF;
    PERFORM sf_dataset_require(OLD.retired_at IS NULL OR NEW.retired_at IS NOT DISTINCT FROM OLD.retired_at,
        'a retired connection cannot be reopened');
    IF ROW(NEW.external_id, NEW.company_id) IS DISTINCT FROM ROW(OLD.external_id, OLD.company_id) THEN
        PERFORM sf_dataset_read_committed();
        PERFORM sf_dataset_require(OLD.retired_at IS NULL AND NOT ({history}),
            'the identity of an established connection cannot be changed');
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER sf_tally_technical_identity_guard BEFORE UPDATE OF retired_at, external_id, company_id OR DELETE
    ON tally_tallycompanyconnection FOR EACH ROW EXECUTE FUNCTION sf_tally_guard_technical_identity();

CREATE FUNCTION sf_tally_check_managed_connection(tenant bigint) RETURNS void LANGUAGE plpgsql AS $$
DECLARE
    managed boolean;
BEGIN
    SELECT first_managed_at IS NOT NULL INTO managed FROM business_brand WHERE id=tenant FOR NO KEY UPDATE;
    IF managed THEN
        PERFORM sf_dataset_read_committed();
        PERFORM sf_dataset_require(
            (SELECT count(*) FROM tally_tallycompanyconnection c JOIN business_commercialdataset d ON d.id=c.dataset_id
                WHERE c.company_id=tenant AND d.brand_id=tenant AND d.status='ACTIVE' AND d.mode='TALLY'
                AND c.is_enabled AND c.retired_at IS NULL AND c.status<>'DISABLED') <= 1,
            'managed workspace permits only one eligible Tally connection');
    END IF;
END
$$;

CREATE FUNCTION sf_tally_managed_connection_guard() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_TABLE_NAME='business_brand' THEN
        IF NEW.first_managed_at IS NOT NULL AND OLD.first_managed_at IS NULL THEN
            PERFORM sf_tally_check_managed_connection(NEW.id);
        END IF;
    ELSIF TG_TABLE_NAME='business_commercialdataset' THEN
        IF NEW.status='ACTIVE' AND NEW.mode='TALLY' THEN
            PERFORM sf_tally_check_managed_connection(NEW.brand_id);
        END IF;
    ELSIF NEW.dataset_id IS NOT NULL AND NEW.is_enabled AND NEW.retired_at IS NULL AND NEW.status<>'DISABLED' THEN
        IF TG_OP='INSERT' OR ROW(NEW.dataset_id, NEW.company_id, NEW.is_enabled, NEW.retired_at, NEW.status='DISABLED')
            IS DISTINCT FROM ROW(OLD.dataset_id, OLD.company_id, OLD.is_enabled, OLD.retired_at, OLD.status='DISABLED') THEN
            PERFORM sf_tally_check_managed_connection(NEW.company_id);
        END IF;
    END IF;
    RETURN NEW;
END
$$;
CREATE TRIGGER sf_tally_connection_boundary AFTER INSERT OR UPDATE OF dataset_id, company_id, is_enabled, retired_at, status
    ON tally_tallycompanyconnection FOR EACH ROW EXECUTE FUNCTION sf_tally_managed_connection_guard();
CREATE TRIGGER sf_tally_dataset_boundary AFTER INSERT OR UPDATE OF status
    ON business_commercialdataset FOR EACH ROW EXECUTE FUNCTION sf_tally_managed_connection_guard();
CREATE TRIGGER sf_tally_brand_boundary AFTER UPDATE OF first_managed_at
    ON business_brand FOR EACH ROW EXECUTE FUNCTION sf_tally_managed_connection_guard();
"""

REVERSE = """
DROP TRIGGER sf_tally_brand_boundary ON business_brand;
DROP TRIGGER sf_tally_dataset_boundary ON business_commercialdataset;
DROP TRIGGER sf_tally_connection_boundary ON tally_tallycompanyconnection;
DROP FUNCTION sf_tally_managed_connection_guard();
DROP FUNCTION sf_tally_check_managed_connection(bigint);
DROP TRIGGER sf_tally_technical_identity_guard ON tally_tallycompanyconnection;
DROP FUNCTION sf_tally_guard_technical_identity();
"""


class Migration(migrations.Migration):
    dependencies = [("tally", "0041_workspace_provenance"), ("business", "0009_brand_commercial_pause")]
    operations = [
        migrations.AddField(
            model_name="tallycompanyconnection", name="retired_at",
            field=models.DateTimeField(null=True, editable=False),
        ),
        migrations.AddConstraint(
            model_name="tallycompanyconnection",
            constraint=models.CheckConstraint(
                condition=models.Q(retired_at__isnull=True) | models.Q(is_enabled=False),
                name="tally_retired_connection_disabled",
            ),
        ),
        relationships.PostgresSQL(FORWARD, REVERSE),
    ]
