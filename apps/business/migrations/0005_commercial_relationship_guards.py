from django.db import migrations


class PostgresSQL(migrations.RunSQL):
    def database_forwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            super().database_forwards(app_label, schema_editor, from_state, to_state)

    def database_backwards(self, app_label, schema_editor, from_state, to_state):
        if schema_editor.connection.vendor == "postgresql":
            super().database_backwards(app_label, schema_editor, from_state, to_state)


# Share-lock parents on forward checks. Reverse guards run after PostgreSQL
# locks the changing parent, and their volatile reads see newly committed
# dependents under READ COMMITTED.
HELPERS = """
CREATE FUNCTION sf_dataset_require(ok boolean, reason text) RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    IF ok IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION 'Commercial dataset: %', reason
            USING ERRCODE = '23514', CONSTRAINT = 'commercial_dataset_relationship';
    END IF;
END;
$$;

CREATE FUNCTION sf_dataset_read_committed() RETURNS void LANGUAGE plpgsql AS $$
BEGIN
    PERFORM sf_dataset_require(
        current_setting('transaction_isolation') IN ('read committed', 'read uncommitted'),
        'relationship writes require a current committed snapshot');
END;
$$;

CREATE FUNCTION sf_dataset_agent_in_brand(agent_pk bigint, brand_pk bigint)
RETURNS boolean LANGUAGE sql VOLATILE AS $$
    SELECT agent_pk IS NULL OR EXISTS (
        SELECT 1 FROM agents_agent a JOIN accounts_user u ON u.id = a.user_id
        WHERE a.id = agent_pk AND u.brand_id = brand_pk FOR SHARE OF a, u
    );
$$;
"""

# Every direct historical connection child except the technical registered
# agent. Indirect history is represented by at least one of these parent rows.
HISTORY = (
    "tallyledgergroup", "tallyledger", "tallystockgroup", "tallyunitofmeasure",
    "tallyvouchertype", "tallygstregistration", "tallystockmaster",
    "tallystockmasterconfiguration", "tallymappingrule", "tallytaxledgerrule",
    "tallygstrate", "tallystockdeductionauthorization", "tallymanagementaudit",
    "tallyoutstandingsnapshot", "tallyvoucher", "tallysyncrun", "tallysyncrequest",
    "tallyinvoicesyncjob", "tallyinvoicesyncaction", "tallyledgersyncjob", "tallyledgersyncaction",
)

CONNECTION = """
DECLARE
    books business_commercialdataset%ROWTYPE;
    expected uuid;
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM sf_dataset_require(OLD.dataset_id IS NULL, 'a bound connection must be retained');
        RETURN OLD;
    END IF;
    IF TG_OP = 'UPDATE' THEN
        IF ROW(OLD.dataset_id, OLD.company_id, OLD.external_id, OLD.dataset_observed_guid,
               OLD.dataset_verified_at, OLD.dataset_verification_connector, OLD.dataset_verification_source)
               IS NOT DISTINCT FROM
           ROW(NEW.dataset_id, NEW.company_id, NEW.external_id, NEW.dataset_observed_guid,
               NEW.dataset_verified_at, NEW.dataset_verification_connector, NEW.dataset_verification_source) THEN
            RETURN NEW;
        END IF;
        PERFORM sf_dataset_require(OLD.dataset_id IS NULL, 'bound connection identity is immutable');
    END IF;
    IF NEW.dataset_id IS NULL THEN
        PERFORM sf_dataset_require(
            ROW(NEW.dataset_observed_guid, NEW.dataset_verified_at, NEW.dataset_verification_connector,
                NEW.dataset_verification_source) IS NULL,
            'unbound connections cannot store dataset evidence');
        RETURN NEW;
    END IF;
    PERFORM sf_dataset_read_committed();
    PERFORM sf_dataset_require(TG_OP = 'UPDATE', 'register and verify the connection before binding');
    SELECT * INTO books FROM business_commercialdataset WHERE id = NEW.dataset_id FOR SHARE;
    BEGIN
        expected := NEW.external_id::uuid;
    EXCEPTION WHEN invalid_text_representation THEN
        PERFORM sf_dataset_require(false, 'a verified GUID binding requires a UUID external identifier');
    END;
    PERFORM sf_dataset_require(
        books.brand_id = NEW.company_id AND books.mode = 'TALLY' AND books.status <> 'ARCHIVED'
        AND books.verified_tally_company_guid = NEW.dataset_observed_guid
        AND expected = NEW.dataset_observed_guid
        AND NEW.dataset_verification_source = 'CONNECTOR_XML'
        AND NEW.dataset_verified_at BETWEEN statement_timestamp() - interval '10 minutes' AND clock_timestamp()
        AND EXISTS (SELECT 1 FROM tally_tallyagent WHERE connection_id = NEW.id
                    AND identifier = NEW.dataset_verification_connector AND is_active AND revoked_at IS NULL FOR SHARE),
        'fresh, scoped connector evidence must match the dataset and connection');
    PERFORM sf_dataset_require(NOT (
""" + "\n        OR ".join(
    f"EXISTS (SELECT 1 FROM tally_{table} WHERE connection_id = NEW.id)" for table in HISTORY
) + """
    ), 'initial binding of retained accounting history is deferred');
    RETURN NEW;
END;
"""

CUSTOMER = """
DECLARE
    brand_pk bigint;
    books_mode varchar;
    ledger_brand bigint;
    ledger_dataset bigint;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        PERFORM sf_dataset_require(OLD.dataset_id IS NOT DISTINCT FROM NEW.dataset_id,
            'customer dataset is immutable');
        IF ROW(OLD.company_id, OLD.agent_id, OLD.tally_ledger_id, OLD.source) IS NOT DISTINCT FROM
           ROW(NEW.company_id, NEW.agent_id, NEW.tally_ledger_id, NEW.source) THEN RETURN NEW; END IF;
    END IF;
    IF NEW.dataset_id IS NULL AND NEW.tally_ledger_id IS NULL THEN RETURN NEW; END IF;
    PERFORM sf_dataset_read_committed();
    IF NEW.tally_ledger_id IS NOT NULL THEN
        SELECT l.company_id, c.dataset_id INTO ledger_brand, ledger_dataset
        FROM tally_tallyledger l JOIN tally_tallycompanyconnection c ON c.id = l.connection_id
        WHERE l.id = NEW.tally_ledger_id FOR SHARE OF l, c;
        PERFORM sf_dataset_require(FOUND AND ledger_dataset IS NOT DISTINCT FROM NEW.dataset_id,
            'customer and linked ledger must have the same dataset');
    END IF;
    IF NEW.dataset_id IS NULL THEN RETURN NEW; END IF;
    SELECT brand_id, mode INTO brand_pk, books_mode FROM business_commercialdataset
    WHERE id = NEW.dataset_id FOR SHARE;
    PERFORM sf_dataset_require(NEW.company_id = brand_pk AND sf_dataset_agent_in_brand(NEW.agent_id, brand_pk),
        'customer and agent must belong to the dataset Brand');
    PERFORM sf_dataset_require(
        (NEW.tally_ledger_id IS NULL OR (books_mode = 'TALLY' AND ledger_brand = brand_pk))
        AND (NEW.source <> 'TALLY' OR (books_mode = 'TALLY' AND NEW.tally_ledger_id IS NOT NULL)),
        'customer accounting relationship is incompatible with its dataset');
    RETURN NEW;
END;
"""

ORDER = """
DECLARE
    customer_books bigint;
    parent_books bigint;
    brand_pk bigint;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        PERFORM sf_dataset_require(OLD.dataset_id IS NOT DISTINCT FROM NEW.dataset_id,
            'order dataset is immutable');
        IF ROW(OLD.customer_id, OLD.agent_id, OLD.split_from_id) IS NOT DISTINCT FROM
           ROW(NEW.customer_id, NEW.agent_id, NEW.split_from_id) THEN RETURN NEW; END IF;
        IF OLD.dataset_id IS NOT NULL THEN
            PERFORM sf_dataset_require(
                ROW(OLD.customer_id, OLD.split_from_id) IS NOT DISTINCT FROM
                ROW(NEW.customer_id, NEW.split_from_id),
                'bound order customer and split ancestry are immutable');
        END IF;
    END IF;
    PERFORM sf_dataset_read_committed();
    SELECT dataset_id, company_id INTO customer_books, brand_pk
    FROM customers_customer WHERE id = NEW.customer_id FOR SHARE;
    PERFORM sf_dataset_require(FOUND AND customer_books IS NOT DISTINCT FROM NEW.dataset_id,
        'order and customer must have the same dataset');
    IF NEW.split_from_id IS NOT NULL THEN
        SELECT dataset_id INTO parent_books FROM orders_order WHERE id = NEW.split_from_id FOR SHARE;
        PERFORM sf_dataset_require(FOUND AND parent_books IS NOT DISTINCT FROM NEW.dataset_id,
            'a split must retain the parent dataset');
    END IF;
    IF NEW.dataset_id IS NOT NULL THEN
        PERFORM sf_dataset_require(brand_pk IS NOT NULL AND sf_dataset_agent_in_brand(NEW.agent_id, brand_pk),
            'order agent must belong to the dataset Brand');
    END IF;
    RETURN NEW;
END;
"""

INVOICE = """
DECLARE
    order_links integer;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        PERFORM sf_dataset_require(OLD.dataset_id IS NOT DISTINCT FROM NEW.dataset_id,
            'invoice dataset is immutable');
        IF OLD.dataset_id IS NOT NULL THEN
            PERFORM sf_dataset_require(
                ROW(OLD.original_order_id, OLD.dispatch_order_id, OLD.customer_id) IS NOT DISTINCT FROM
                ROW(NEW.original_order_id, NEW.dispatch_order_id, NEW.customer_id),
                'bound invoice relationships are immutable');
        END IF;
        IF OLD.approved_tally_snapshot <> '{}'::jsonb OR
           (OLD.dataset_id IS NOT NULL AND OLD.review_status = 'APPROVED') THEN
            PERFORM sf_dataset_require(
                ROW(NEW.item_snapshot, NEW.approved_tally_snapshot, NEW.review_status) IS NOT DISTINCT FROM
                ROW(OLD.item_snapshot, OLD.approved_tally_snapshot, OLD.review_status),
                'approved invoice snapshots are immutable');
        END IF;
        IF ROW(OLD.original_order_id, OLD.dispatch_order_id, OLD.customer_id) IS NOT DISTINCT FROM
           ROW(NEW.original_order_id, NEW.dispatch_order_id, NEW.customer_id) THEN RETURN NEW; END IF;
    END IF;
    PERFORM sf_dataset_read_committed();
    SELECT count(*) INTO order_links FROM (
        SELECT id FROM orders_order WHERE id IN (NEW.original_order_id, NEW.dispatch_order_id)
        AND dataset_id IS NOT DISTINCT FROM NEW.dataset_id
        AND (NEW.dataset_id IS NULL OR customer_id = NEW.customer_id)
        ORDER BY id FOR SHARE
    ) AS orders;
    PERFORM sf_dataset_require(
        order_links = CASE WHEN NEW.original_order_id = NEW.dispatch_order_id THEN 1 ELSE 2 END
        AND EXISTS (SELECT 1 FROM customers_customer WHERE id = NEW.customer_id
                    AND dataset_id IS NOT DISTINCT FROM NEW.dataset_id FOR SHARE),
        'invoice, customer and both orders must agree on the dataset');
    RETURN NEW;
END;
"""

ORDER_ITEM = """
DECLARE
    brand_pk bigint;
    variant_item bigint;
BEGIN
    IF TG_OP = 'UPDATE' AND ROW(NEW.order_id, NEW.item_id, NEW.variant_id) IS NOT DISTINCT FROM
                          ROW(OLD.order_id, OLD.item_id, OLD.variant_id) THEN RETURN NEW; END IF;
    PERFORM sf_dataset_read_committed();
    IF TG_OP = 'UPDATE' THEN
        PERFORM sf_dataset_require(NEW.order_id = OLD.order_id OR NOT EXISTS (
            SELECT 1 FROM orders_order WHERE id IN (OLD.order_id, NEW.order_id)
            AND dataset_id IS NOT NULL FOR SHARE
        ), 'bound order lines cannot be moved');
    END IF;
    SELECT d.brand_id INTO brand_pk FROM orders_order o JOIN business_commercialdataset d ON d.id = o.dataset_id
    WHERE o.id = NEW.order_id;
    IF brand_pk IS NULL THEN RETURN NEW; END IF;
    IF NEW.variant_id IS NOT NULL THEN
        SELECT item_id INTO variant_item FROM items_itemvariant WHERE id = NEW.variant_id FOR SHARE;
        PERFORM sf_dataset_require(NEW.item_id IS NULL OR variant_item = NEW.item_id,
            'the order line variant must match its item');
    END IF;
    PERFORM sf_dataset_require(
        (NEW.variant_id IS NULL AND NEW.item_id IS NULL) OR EXISTS (
            SELECT 1 FROM items_item WHERE id = COALESCE(variant_item, NEW.item_id)
            AND brand_id = brand_pk FOR SHARE
        ), 'order lines may reference only inventory owned by the dataset Brand');
    RETURN NEW;
END;
"""

TALLY_CHILD = """
DECLARE
    owner tally_tallycompanyconnection%ROWTYPE;
    previous_books bigint;
    customer_books bigint;
    changed boolean;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        changed := ROW(NEW.company_id, NEW.connection_id) IS DISTINCT FROM ROW(OLD.company_id, OLD.connection_id);
        IF TG_TABLE_NAME = 'tally_tallyledger' THEN
            changed := changed OR NEW.customer_id IS DISTINCT FROM OLD.customer_id;
        ELSIF TG_TABLE_NAME IN ('tally_tallyinvoicesyncjob', 'tally_tallyledgersyncjob') THEN
            changed := changed OR ROW(NEW.customer_id, NEW.ledger_id) IS DISTINCT FROM ROW(OLD.customer_id, OLD.ledger_id);
            IF TG_TABLE_NAME = 'tally_tallyinvoicesyncjob' THEN
                changed := changed OR ROW(NEW.order_id, NEW.invoice_id) IS DISTINCT FROM ROW(OLD.order_id, OLD.invoice_id);
            END IF;
        END IF;
        IF NOT changed THEN RETURN NEW; END IF;
    END IF;
    PERFORM sf_dataset_read_committed();
    IF TG_OP = 'UPDATE' AND OLD.connection_id IS DISTINCT FROM NEW.connection_id THEN
        SELECT dataset_id INTO previous_books FROM tally_tallycompanyconnection
        WHERE id = OLD.connection_id FOR SHARE;
    END IF;
    SELECT * INTO owner FROM tally_tallycompanyconnection WHERE id = NEW.connection_id FOR SHARE;
    PERFORM sf_dataset_require(FOUND OR NEW.connection_id IS NULL, 'the accounting connection must already exist');
    PERFORM sf_dataset_require(previous_books IS NULL AND (
        owner.dataset_id IS NULL OR (owner.company_id = NEW.company_id AND
            (TG_OP = 'INSERT' OR OLD.connection_id IS NOT DISTINCT FROM NEW.connection_id))
        ), 'bound accounting history must retain its connection and Brand');
    IF TG_TABLE_NAME = 'tally_tallyledger' THEN
        IF NEW.customer_id IS NOT NULL THEN
            SELECT dataset_id INTO customer_books FROM customers_customer WHERE id = NEW.customer_id FOR SHARE;
            PERFORM sf_dataset_require(FOUND AND customer_books IS NOT DISTINCT FROM owner.dataset_id,
                'reverse customer ledger link must match the connection dataset');
        END IF;
    END IF;
    IF TG_TABLE_NAME IN ('tally_tallyinvoicesyncjob', 'tally_tallyledgersyncjob') THEN
        SELECT dataset_id INTO customer_books FROM customers_customer WHERE id = NEW.customer_id FOR SHARE;
        PERFORM sf_dataset_require(FOUND AND customer_books IS NOT DISTINCT FROM owner.dataset_id,
            'job customer must match its connection dataset');
        IF NEW.ledger_id IS NOT NULL AND owner.dataset_id IS NOT NULL THEN
            PERFORM sf_dataset_require(EXISTS (
                SELECT 1 FROM tally_tallyledger WHERE id = NEW.ledger_id
                AND connection_id = NEW.connection_id AND company_id = NEW.company_id FOR SHARE
            ), 'job ledger must match its connection');
        END IF;
    END IF;
    IF TG_TABLE_NAME = 'tally_tallyinvoicesyncjob' THEN
        PERFORM sf_dataset_require(
            (NEW.invoice_id IS NULL OR EXISTS (SELECT 1 FROM orders_dispatchinvoice WHERE id = NEW.invoice_id
                AND dataset_id IS NOT DISTINCT FROM owner.dataset_id FOR SHARE))
            AND EXISTS (SELECT 1 FROM orders_order WHERE id = NEW.order_id
                AND dataset_id IS NOT DISTINCT FROM owner.dataset_id FOR SHARE),
            'job invoice and order must match their connection dataset');
    END IF;
    RETURN NEW;
END;
"""

PARENT_GUARDS = {
    "business_commercialdataset": (
        "brand_id, mode, verified_tally_company_guid, tally_identity_verified_at",
        "ROW(OLD.brand_id, OLD.mode, OLD.verified_tally_company_guid, OLD.tally_identity_verified_at) "
        "IS NOT DISTINCT FROM ROW(NEW.brand_id, NEW.mode, NEW.verified_tally_company_guid, NEW.tally_identity_verified_at)",
        "false",
    ),
    "accounts_user": (
        "brand_id", "OLD.brand_id IS NOT DISTINCT FROM NEW.brand_id",
        """EXISTS (SELECT 1 FROM agents_agent a JOIN customers_customer c ON c.agent_id = a.id
                   WHERE a.user_id = OLD.id AND c.dataset_id IS NOT NULL)
        OR EXISTS (SELECT 1 FROM agents_agent a JOIN orders_order o ON o.agent_id = a.id
                   WHERE a.user_id = OLD.id AND o.dataset_id IS NOT NULL)""",
    ),
    "agents_agent": (
        "user_id", "OLD.user_id = NEW.user_id",
        """EXISTS (SELECT 1 FROM customers_customer WHERE agent_id = OLD.id AND dataset_id IS NOT NULL)
        OR EXISTS (SELECT 1 FROM orders_order WHERE agent_id = OLD.id AND dataset_id IS NOT NULL)""",
    ),
    "items_item": (
        "brand_id", "OLD.brand_id IS NOT DISTINCT FROM NEW.brand_id",
        """EXISTS (SELECT 1 FROM orders_orderitem l JOIN orders_order o ON o.id = l.order_id
                   LEFT JOIN items_itemvariant v ON v.id = l.variant_id
                   WHERE o.dataset_id IS NOT NULL AND (l.item_id = OLD.id OR v.item_id = OLD.id))""",
    ),
    "items_itemvariant": (
        "item_id", "OLD.item_id = NEW.item_id",
        """EXISTS (SELECT 1 FROM orders_orderitem l JOIN orders_order o ON o.id = l.order_id
                   WHERE o.dataset_id IS NOT NULL AND l.variant_id = OLD.id)""",
    ),
}

FUNCTIONS = {
    "connection": CONNECTION,
    "customer": CUSTOMER,
    "order": ORDER,
    "invoice": INVOICE,
    "line": ORDER_ITEM,
    "tally_child": TALLY_CHILD,
}
TRIGGERS = {
    "tally_tallycompanyconnection": ("connection", "INSERT OR UPDATE OR DELETE"),
    "customers_customer": ("customer", "INSERT OR UPDATE OF dataset_id, company_id, agent_id, tally_ledger_id, source"),
    "orders_order": ("order", "INSERT OR UPDATE OF dataset_id, customer_id, agent_id, split_from_id"),
    "orders_dispatchinvoice": (
        "invoice", "INSERT OR UPDATE OF dataset_id, customer_id, original_order_id, dispatch_order_id, "
        "item_snapshot, approved_tally_snapshot, review_status",
    ),
    "orders_orderitem": ("line", "INSERT OR UPDATE OF order_id, item_id, variant_id"),
}
for table in HISTORY:
    fields = "company_id, connection_id"
    if table == "tallyledger":
        fields += ", customer_id"
    elif table in ("tallyinvoicesyncjob", "tallyledgersyncjob"):
        fields += ", customer_id, ledger_id"
        if table == "tallyinvoicesyncjob":
            fields += ", order_id, invoice_id"
    TRIGGERS[f"tally_{table}"] = ("tally_child", f"INSERT OR UPDATE OF {fields}")

for table, (fields, unchanged, references) in PARENT_GUARDS.items():
    check = "false" if table == "business_commercialdataset" else f"NOT ({references})"
    FUNCTIONS[table] = f"""
BEGIN
    IF {unchanged} THEN RETURN NEW; END IF;
    PERFORM sf_dataset_read_committed();
    PERFORM sf_dataset_require({check}, 'an established dataset or related tenant owner is immutable');
    RETURN NEW;
END;
"""
    TRIGGERS[table] = (table, f"UPDATE OF {fields}")

FORWARD = [
    HELPERS,
    *(f"CREATE FUNCTION sf_dataset_{name}() RETURNS trigger LANGUAGE plpgsql AS $$ {body} $$;"
      for name, body in FUNCTIONS.items()),
    *(f"CREATE TRIGGER sf_dataset_guard BEFORE {events} ON {table} "
      f"FOR EACH ROW EXECUTE FUNCTION sf_dataset_{function}();"
      for table, (function, events) in TRIGGERS.items()),
]
REVERSE = [
    *(f"DROP TRIGGER sf_dataset_guard ON {table};" for table in TRIGGERS),
    *(f"DROP FUNCTION sf_dataset_{name}();" for name in FUNCTIONS),
    "DROP FUNCTION sf_dataset_agent_in_brand(bigint, bigint);",
    "DROP FUNCTION sf_dataset_read_committed();",
    "DROP FUNCTION sf_dataset_require(boolean, text);",
]


class Migration(migrations.Migration):
    dependencies = [
        ("business", "0004_commercialdataset"),
        ("customers", "0013_commercial_dataset"),
        ("orders", "0024_commercial_dataset"),
        ("tally", "0040_commercial_dataset"),
    ]
    operations = [PostgresSQL(FORWARD, REVERSE)]
