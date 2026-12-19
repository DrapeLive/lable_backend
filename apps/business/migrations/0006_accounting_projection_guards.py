from importlib import import_module

from django.db import migrations

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

# References on accounting roots must identify the same provider company and
# connection. Forward checks apply to new or changed edges, preserving old rows.
REFERENCES = {
    "tallyledgergroup": {"parent_id": "tallyledgergroup"},
    "tallyledger": {"parent_group_id": "tallyledgergroup"},
    "tallyoutstandingsnapshot": {"sync_run_id": "tallysyncrun"},
    "tallyvoucher": {"sync_run_id": "tallysyncrun"},
    "tallysyncrequest": {"sync_run_id": "tallysyncrun"},
    "tallystockmasterconfiguration": {"verified_stock_master_id": "tallystockmaster"},
    "tallygstrate": {"stock_master_id": "tallystockmaster", "stock_group_id": "tallystockgroup"},
    "tallymappingrule": {
        "ledger_id": "tallyledger", "inventory_group_id": "tallystockgroup", "stock_master_id": "tallystockmaster",
    },
    "tallytaxledgerrule": {"ledger_id": "tallyledger"},
    "tallyinvoicesyncaction": {"job_id": "tallyinvoicesyncjob"},
    "tallyledgersyncaction": {"job_id": "tallyledgersyncjob"},
}

INHERITED = {
    "tallyvoucherentry": ("voucher_id", "tallyvoucher", False),
    "tallycustomeroutstanding": ("snapshot_id", "tallyoutstandingsnapshot", True),
    "tallybilloutstanding": ("snapshot_id", "tallyoutstandingsnapshot", False),
}


def unchanged(columns):
    old = ", ".join(f"OLD.{column}" for column in columns)
    new = ", ".join(f"NEW.{column}" for column in columns)
    return f"ROW({old}) IS NOT DISTINCT FROM ROW({new})"


def same_owner(field, target, company, owner_connection):
    return f"""
        PERFORM sf_dataset_require(NEW.{field} IS NULL OR EXISTS (
            SELECT 1 FROM tally_{target} p WHERE p.id = NEW.{field}
            AND p.company_id = {company} AND p.connection_id = {owner_connection} FOR SHARE
        ), '{field} must belong to the same accounting company and connection');
    """


def preserve_parent(field):
    return f"""
        IF TG_OP = 'UPDATE' THEN
            PERFORM sf_dataset_require(OLD.{field} IS NOT DISTINCT FROM NEW.{field},
                '{field} on retained accounting records is immutable');
        END IF;
    """


def forward_guard(function, table, columns, body):
    return [
        f"""
        CREATE FUNCTION {function}() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            parent_company bigint;
            parent_connection bigint;
        BEGIN
            IF TG_OP = 'UPDATE' AND {unchanged(columns)} THEN RETURN NEW; END IF;
            PERFORM sf_dataset_read_committed();
            {body}
            RETURN NEW;
        END;
        $$;
        """,
        f"CREATE TRIGGER sf_tally_projection_guard BEFORE INSERT OR UPDATE OF {', '.join(columns)} "
        f"ON tally_{table} FOR EACH ROW EXECUTE FUNCTION {function}();",
    ]


FORWARD, REVERSE = [], []


def register(table, columns, body):
    function = f"sf_projection_{table}"
    FORWARD.extend(forward_guard(function, table, columns, body))
    REVERSE.extend([
        f"DROP TRIGGER sf_tally_projection_guard ON tally_{table};",
        f"DROP FUNCTION {function}();",
    ])


for table, references in REFERENCES.items():
    register(table, ("company_id", "connection_id", *references), "".join(
        same_owner(field, target, "NEW.company_id", "NEW.connection_id") for field, target in references.items()
    ))

for table, (parent_field, parent_table, has_company) in INHERITED.items():
    fields = (parent_field, "ledger_id", "company_id") if has_company else (parent_field, "ledger_id")
    register(table, fields, preserve_parent(parent_field) + f"""
        SELECT p.company_id, p.connection_id INTO parent_company, parent_connection
        FROM tally_{parent_table} p WHERE p.id = NEW.{parent_field} FOR SHARE;
        PERFORM sf_dataset_require(FOUND, 'the accounting parent must already exist');
    """ + (
        "PERFORM sf_dataset_require(NEW.company_id = parent_company, 'outstanding line Brand must match its snapshot');"
        if has_company else ""
    ) + same_owner("ledger_id", "tallyledger", "parent_company", "parent_connection"))

register("tallyvoucherbillallocation", ("entry_id",), preserve_parent("entry_id") + """
    PERFORM sf_dataset_require(EXISTS (
        SELECT 1 FROM tally_tallyvoucherentry WHERE id = NEW.entry_id FOR SHARE
    ), 'the voucher entry must already exist');
""")

register("tallysyncrun", ("company_id", "connection_id", "agent_id"), """
    PERFORM sf_dataset_require(NEW.agent_id IS NULL OR EXISTS (
        SELECT 1 FROM tally_tallyagent a WHERE a.id = NEW.agent_id AND a.connection_id = NEW.connection_id FOR SHARE
    ), 'sync agent must belong to the run connection');
""")

register("tallyagent", ("connection_id",), preserve_parent("connection_id"))


class Migration(migrations.Migration):
    dependencies = [("business", "0005_commercial_relationship_guards")]
    operations = [PostgresSQL(FORWARD, REVERSE)]
