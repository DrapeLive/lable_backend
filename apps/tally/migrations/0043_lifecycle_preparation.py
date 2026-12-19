from importlib import import_module

from django.db import migrations, models


PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

FORWARD = """
CREATE FUNCTION sf_tally_retain_lifecycle_audit() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    PERFORM sf_dataset_require(left(OLD.action, 10) <> 'LIFECYCLE_',
        'lifecycle audit evidence is immutable');
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    PERFORM sf_dataset_require(left(NEW.action, 10) <> 'LIFECYCLE_',
        'lifecycle audit evidence must be appended');
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_tally_lifecycle_audit_guard BEFORE UPDATE OR DELETE
ON tally_tallymanagementaudit FOR EACH ROW EXECUTE FUNCTION sf_tally_retain_lifecycle_audit();
"""

REVERSE = """
DROP TRIGGER sf_tally_lifecycle_audit_guard ON tally_tallymanagementaudit;
DROP FUNCTION sf_tally_retain_lifecycle_audit();
"""


class Migration(migrations.Migration):
    dependencies = [("tally", "0042_technical_lifecycle")]

    operations = [
        migrations.AddField("tallyagent", "is_preparation_only", models.BooleanField(default=False, editable=False)),
        migrations.RemoveConstraint("tallycompanyconnection", "uniq_tally_connection_company_external"),
        migrations.AddConstraint(
            "tallycompanyconnection",
            models.UniqueConstraint(
                fields=["company", "external_id"],
                condition=models.Q(retired_at__isnull=True),
                name="uniq_tally_unretired_company_external",
            ),
        ),
        PostgresSQL(FORWARD, REVERSE),
    ]
