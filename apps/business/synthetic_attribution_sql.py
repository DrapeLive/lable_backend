"""SQL for the opt-in Phase 2B disposable PostgreSQL installation."""

from importlib import import_module

from django.apps import apps

from .historical_ownership import ANALYZER_VERSION, SCHEMA_VERSION
from .historical_sources import CONNECTION, CUSTOMER, FIELDS, INVOICE, ORDER, PERMANENT


ROOT_TABLES = {
    CONNECTION: "tally_tallycompanyconnection", CUSTOMER: "customers_customer",
    ORDER: "orders_order", INVOICE: "orders_dispatchinvoice",
}
EVIDENCE_FIELDS = ("dataset_observed_guid", "dataset_verified_at",
                   "dataset_verification_connector", "dataset_verification_source")
PATH = "SET search_path = pg_catalog, public, pg_temp SET TimeZone = 'UTC' SET DateStyle = 'ISO, YMD'"


def source_tables():
    labels = set(FIELDS) | set(PERMANENT) | {
        "business.Brand", "business.CommercialDataset", "items.ItemCategory", "transports.Transport",
    }
    return sorted(apps.get_model(label)._meta.db_table for label in labels)


def control_schema(tables, *, initial_cutover=False):
    fingerprints = []
    for table in tables:
        expression = "to_jsonb(r)"
        if table in ROOT_TABLES.values():
            fields = ("dataset_id", *EVIDENCE_FIELDS) if table == ROOT_TABLES[CONNECTION] else ("dataset_id",)
            keys = ", ".join(f"'{field}'" for field in fields)
            expression = f"""CASE WHEN omit_approved_fields AND EXISTS (
                SELECT 1 FROM phase2b_private.stage s WHERE s.tx = pg_current_xact_id()
                  AND s.pid = pg_backend_pid() AND s.login = session_user AND s.root_table = '{table}' AND s.root_id = r.id
            ) THEN to_jsonb(r) - ARRAY[{keys}] ELSE to_jsonb(r) END"""
        elif table == "business_brand":
            expression = """CASE WHEN r.id = lifecycle_brand THEN to_jsonb(r)
                - ARRAY['first_managed_at','workspace_revision','commercial_pause_id']
                ELSE to_jsonb(r) END"""
        elif table == "business_commercialdataset":
            expression = """CASE WHEN r.id = ANY(lifecycle_datasets) THEN to_jsonb(r)
                - ARRAY['status','activated_at','archived_at'] ELSE to_jsonb(r) END"""
        fingerprints.append(
            f"SELECT '{table}' AS name, encode(sha256(convert_to(COALESCE(jsonb_agg("
            f"{expression} ORDER BY r.id), '[]')::text, 'UTF8')), 'hex') AS digest FROM public.{table} r"
        )
    locked = ", ".join(f"public.{table}" for table in tables)
    digests = "\nUNION ALL\n".join(fingerprints)
    cutover_vote = (
        "OR (proposed->>'purpose' = 'DISPOSABLE_SYNTHETIC_INITIAL_CUTOVER' "
        "AND jsonb_typeof(proposed->'cutover') = 'object')" if initial_cutover else ""
    )
    return f"""
CREATE SCHEMA phase2b_private AUTHORIZATION phase2b_core;
CREATE SCHEMA phase2b_api AUTHORIZATION phase2b_core;
REVOKE ALL ON SCHEMA phase2b_private, phase2b_api FROM PUBLIC;

CREATE TABLE phase2b_private.approval (
    id uuid PRIMARY KEY, execution_id uuid UNIQUE NOT NULL, contract jsonb NOT NULL,
    first_reviewer name NOT NULL, second_reviewer name, CHECK (first_reviewer <> second_reviewer)
);
ALTER TABLE phase2b_private.approval OWNER TO phase2b_core;
CREATE TABLE phase2b_private.stage (
    tx xid8 NOT NULL, pid integer NOT NULL, login name NOT NULL, execution_id uuid NOT NULL,
    brand bigint NOT NULL, root_table text NOT NULL, root_id bigint NOT NULL, target bigint NOT NULL,
    expected_evidence jsonb, PRIMARY KEY (tx, root_table, root_id)
);
ALTER TABLE phase2b_private.stage OWNER TO phase2b_core;
CREATE TABLE phase2b_private.audit (
    approval_id uuid PRIMARY KEY, execution_id uuid UNIQUE NOT NULL, brand bigint NOT NULL,
    completed_at timestamptz NOT NULL, result jsonb NOT NULL
);
ALTER TABLE phase2b_private.audit OWNER TO phase2b_auditor;
GRANT USAGE ON SCHEMA phase2b_private TO phase2b_auditor, phase2b_source;
GRANT SELECT, INSERT ON phase2b_private.audit TO phase2b_core;

CREATE FUNCTION phase2b_private.freeze() RETURNS void LANGUAGE plpgsql SECURITY DEFINER {PATH} AS $$
BEGIN
    IF current_setting('transaction_isolation') <> 'read committed' THEN
        RAISE EXCEPTION 'Synthetic attribution requires READ COMMITTED';
    END IF;
    LOCK TABLE {locked} IN SHARE ROW EXCLUSIVE MODE;
END
$$;
ALTER FUNCTION phase2b_private.freeze() OWNER TO phase2b_source;
REVOKE ALL ON FUNCTION phase2b_private.freeze() FROM PUBLIC;
GRANT EXECUTE ON FUNCTION phase2b_private.freeze() TO phase2b_core;

CREATE FUNCTION phase2b_private.fingerprint(
    omit_approved_fields boolean, lifecycle_brand bigint DEFAULT NULL, lifecycle_datasets bigint[] DEFAULT NULL
) RETURNS text
LANGUAGE sql VOLATILE {PATH} AS $$
    SELECT encode(sha256(convert_to(jsonb_object_agg(name, digest)::text, 'UTF8')), 'hex')
    FROM ({digests}) checksums
$$;
ALTER FUNCTION phase2b_private.fingerprint(boolean,bigint,bigint[]) OWNER TO phase2b_core;
REVOKE ALL ON FUNCTION phase2b_private.fingerprint(boolean,bigint,bigint[]) FROM PUBLIC;

CREATE FUNCTION phase2b_api.checkpoint() RETURNS text LANGUAGE plpgsql SECURITY DEFINER {PATH} AS $$
BEGIN
    PERFORM phase2b_private.freeze();
    RETURN phase2b_private.fingerprint(false);
END
$$;
ALTER FUNCTION phase2b_api.checkpoint() OWNER TO phase2b_core;
REVOKE ALL ON FUNCTION phase2b_api.checkpoint() FROM PUBLIC;

CREATE FUNCTION phase2b_api.vote(proposed jsonb) RETURNS text LANGUAGE plpgsql SECURITY DEFINER {PATH} AS $$
DECLARE
    approval phase2b_private.approval%ROWTYPE;
    approval_id uuid := (proposed->>'approval_id')::uuid;
    execution_id uuid := (proposed->>'execution_id')::uuid;
BEGIN
    IF session_user NOT IN ('phase2b_reviewer_a', 'phase2b_reviewer_b') THEN
        RAISE EXCEPTION 'A dedicated reviewer login is required';
    END IF;
    IF ((proposed->>'purpose' = 'DISPOSABLE_SYNTHETIC_ATTRIBUTION' {cutover_vote})
        AND proposed->>'executor' = 'phase2b_executor'
        AND proposed->>'manifest_schema_version' = '{SCHEMA_VERSION}' AND proposed->>'analyzer_version' = '{ANALYZER_VERSION}'
        AND proposed->>'manifest_digest' ~ '^[a-f0-9]{{64}}$'
        AND proposed->>'preservation_digest' ~ '^[a-f0-9]{{64}}$'
        AND jsonb_typeof(proposed->'roots') = 'array'
        AND (jsonb_array_length(proposed->'roots') > 0 OR proposed->>'purpose' = 'DISPOSABLE_SYNTHETIC_INITIAL_CUTOVER')
        AND (proposed->>'expires_at')::timestamptz BETWEEN clock_timestamp() AND clock_timestamp()+interval '10 minutes'
        AND (proposed->>'brand_id')::bigint > 0 AND (proposed->>'workspace_revision')::bigint >= 0
        AND approval_id IS NOT NULL AND execution_id IS NOT NULL) IS DISTINCT FROM TRUE THEN
        RAISE EXCEPTION 'Invalid synthetic approval contract';
    END IF;
    IF phase2b_api.checkpoint() IS DISTINCT FROM proposed->>'database_checkpoint' THEN
        RAISE EXCEPTION 'Approval source checkpoint changed';
    END IF;
    SELECT * INTO approval FROM phase2b_private.approval a WHERE a.id = approval_id FOR UPDATE;
    IF NOT FOUND THEN
        INSERT INTO phase2b_private.approval VALUES (approval_id, execution_id, proposed, session_user, NULL);
        RETURN 'FIRST_REVIEW';
    END IF;
    IF approval.contract IS DISTINCT FROM proposed OR approval.first_reviewer = session_user
       OR approval.second_reviewer IS NOT NULL THEN
        RAISE EXCEPTION 'Distinct reviewers must approve the same sealed contract';
    END IF;
    UPDATE phase2b_private.approval a SET second_reviewer = session_user WHERE a.id = approval_id;
    RETURN 'APPROVED';
END
$$;
ALTER FUNCTION phase2b_api.vote(jsonb) OWNER TO phase2b_core;
REVOKE ALL ON FUNCTION phase2b_api.vote(jsonb) FROM PUBLIC;
"""


GUARD_ACCESS = f"""
CREATE FUNCTION phase2b_api.exact_transition(tab text, old_row jsonb, new_row jsonb) RETURNS boolean
LANGUAGE sql SECURITY DEFINER VOLATILE {PATH} AS $$
    SELECT session_user = 'phase2b_executor'
      AND EXISTS (
        SELECT 1 FROM phase2b_private.stage s
        WHERE s.tx = pg_current_xact_id_if_assigned() AND s.pid = pg_backend_pid()
          AND s.login = session_user AND s.root_table = tab AND s.root_id = (old_row->>'id')::bigint
          AND old_row->>'dataset_id' IS NULL AND (new_row->>'dataset_id')::bigint = s.target
          AND CASE WHEN tab = 'tally_tallycompanyconnection' THEN
             new_row @> s.expected_evidence
             AND (old_row - ARRAY['dataset_id', 'dataset_observed_guid', 'dataset_verified_at',
                                  'dataset_verification_connector', 'dataset_verification_source'])
                = (new_row - ARRAY['dataset_id', 'dataset_observed_guid', 'dataset_verified_at',
                                  'dataset_verification_connector', 'dataset_verification_source'])
          ELSE old_row - 'dataset_id' = new_row - 'dataset_id' END
    )
$$;
ALTER FUNCTION phase2b_api.exact_transition(text,jsonb,jsonb) OWNER TO phase2b_core;
REVOKE ALL ON FUNCTION phase2b_api.exact_transition(text,jsonb,jsonb) FROM PUBLIC;

CREATE FUNCTION phase2b_api.effective_dataset(tab text, pk bigint, current_dataset bigint) RETURNS bigint
LANGUAGE sql SECURITY DEFINER VOLATILE {PATH} AS $$
    SELECT COALESCE(current_dataset, (
        SELECT s.target FROM phase2b_private.stage s
        WHERE s.tx = pg_current_xact_id_if_assigned() AND s.pid = pg_backend_pid()
          AND s.login = session_user AND s.root_table = tab AND s.root_id = pk
    ))
$$;
ALTER FUNCTION phase2b_api.effective_dataset(text,bigint,bigint) OWNER TO phase2b_core;
REVOKE ALL ON FUNCTION phase2b_api.effective_dataset(text,bigint,bigint) FROM PUBLIC;
"""


def root_guards():
    baseline = import_module("apps.business.migrations.0005_commercial_relationship_guards")
    exact = "phase2b_api.exact_transition(TG_TABLE_NAME, to_jsonb(OLD), to_jsonb(NEW))"

    def replace_once(body, old, new):
        if body.count(old) != 1:
            raise RuntimeError("Phase 1B guard shape changed. Review synthetic integration.")
        return body.replace(old, new)

    for root in ("customer", "order", "invoice", "connection"):
        body = baseline.FUNCTIONS[root]
        if root != "connection":
            body = replace_once(body, "OLD.dataset_id IS NOT DISTINCT FROM NEW.dataset_id,",
                                f"OLD.dataset_id IS NOT DISTINCT FROM NEW.dataset_id OR {exact},")
            if root == "invoice":
                needle = "IF ROW(OLD.original_order_id, OLD.dispatch_order_id, OLD.customer_id)"
            else:
                needle = "IF ROW(OLD.company_id," if root == "customer" else "IF ROW(OLD.customer_id,"
            body = replace_once(body, needle, "IF OLD.dataset_id IS NOT DISTINCT FROM NEW.dataset_id AND " + needle[3:])
        if root == "connection":
            body = replace_once(body, "), 'initial binding of retained accounting history is deferred');",
                                f") OR {exact}, 'initial binding of retained accounting history is deferred');")
        elif root == "order":
            body = replace_once(body, "SELECT dataset_id INTO parent_books",
                                "SELECT phase2b_api.effective_dataset('orders_order', id, dataset_id) INTO parent_books")
        yield f"CREATE OR REPLACE FUNCTION public.sf_dataset_{root}() RETURNS trigger LANGUAGE plpgsql {PATH} AS $$ {body} $$;"


def execution_sql(*, initial_cutover=False):
    baseline = import_module("apps.business.migrations.0005_commercial_relationship_guards")
    model_cases = " ".join(f"WHEN '{model}' THEN '{table}'" for model, table in ROOT_TABLES.items())
    unsupported = " OR ".join(
        f"EXISTS (SELECT 1 FROM public.tally_{table} WHERE connection_id = pk)"
        for table in baseline.HISTORY if table not in ("tallyledger", "tallyinvoicesyncjob")
    )
    updates = []
    actual_targets = []
    for model, table in ROOT_TABLES.items():
        assignment = ""
        if model == CONNECTION:
            assignment = """,
                dataset_observed_guid = (s.expected_evidence->>'dataset_observed_guid')::uuid,
                dataset_verified_at = (s.expected_evidence->>'dataset_verified_at')::timestamptz,
                dataset_verification_connector = (s.expected_evidence->>'dataset_verification_connector')::uuid,
                dataset_verification_source = s.expected_evidence->>'dataset_verification_source'"""
        evidence_check = "OR NOT to_jsonb(r) @> s.expected_evidence" if model == CONNECTION else ""
        actual_targets.append(f"""SELECT 1 FROM phase2b_private.stage s
            LEFT JOIN public.{table} r ON r.id = s.root_id
            WHERE s.tx = tx_id AND s.root_table = '{table}'
              AND (r.dataset_id IS DISTINCT FROM s.target {evidence_check})""")
        updates.append(f"""
        UPDATE public.{table} r SET dataset_id = s.target {assignment}
        FROM phase2b_private.stage s
        WHERE s.tx = tx_id AND s.pid = pg_backend_pid() AND s.login = session_user
          AND s.root_table = '{table}' AND s.root_id = r.id AND r.dataset_id IS NULL;
        GET DIAGNOSTICS changed = ROW_COUNT;
        IF changed <> (SELECT count(*) FROM phase2b_private.stage s
                       WHERE s.tx = tx_id AND s.root_table = '{table}') THEN
            RAISE EXCEPTION 'Root ownership differs from approved null-to-target scope';
        END IF;
        """)
    from .synthetic_cutover_sql import lifecycle_sql

    lifecycle = lifecycle_sql(initial_cutover)
    routine = lifecycle["routine"]
    return f"""
CREATE OR REPLACE FUNCTION phase2b_private.validate_final(tx_id xid8) RETURNS void
LANGUAGE plpgsql {PATH} AS $$
BEGIN
    IF EXISTS ({" UNION ALL ".join(actual_targets)}) THEN
        RAISE EXCEPTION 'Final ownership differs from the exact approved target';
    END IF;
    IF EXISTS (
        SELECT 1 FROM public.orders_order o JOIN public.customers_customer c ON c.id = o.customer_id
        LEFT JOIN public.orders_order p ON p.id = o.split_from_id
        WHERE EXISTS (SELECT 1 FROM phase2b_private.stage s WHERE s.tx = tx_id AND (
            (s.root_table = 'customers_customer' AND s.root_id = c.id)
            OR (s.root_table = 'orders_order' AND s.root_id IN (o.id, p.id))))
          AND (o.dataset_id IS DISTINCT FROM c.dataset_id OR
               (p.id IS NOT NULL AND (p.customer_id <> o.customer_id OR p.dataset_id IS DISTINCT FROM o.dataset_id)))
    ) OR EXISTS (
        SELECT 1 FROM public.orders_dispatchinvoice i
        JOIN public.orders_order o ON o.id = i.original_order_id
        JOIN public.orders_order d ON d.id = i.dispatch_order_id
        JOIN public.customers_customer c ON c.id = i.customer_id
        WHERE EXISTS (SELECT 1 FROM phase2b_private.stage s WHERE s.tx = tx_id AND (
            (s.root_table = 'customers_customer' AND s.root_id = c.id)
            OR (s.root_table = 'orders_order' AND s.root_id IN (o.id, d.id))
            OR (s.root_table = 'orders_dispatchinvoice' AND s.root_id = i.id)))
          AND (i.dataset_id IS DISTINCT FROM c.dataset_id OR i.dataset_id IS DISTINCT FROM o.dataset_id
               OR i.dataset_id IS DISTINCT FROM d.dataset_id OR o.customer_id <> c.id OR d.customer_id <> c.id)
    ) OR EXISTS (
        SELECT 1 FROM public.tally_tallyledger l JOIN public.tally_tallycompanyconnection t ON t.id = l.connection_id
        JOIN public.customers_customer c ON c.id = l.customer_id OR c.tally_ledger_id = l.id
        WHERE EXISTS (SELECT 1 FROM phase2b_private.stage s WHERE s.tx = tx_id AND (
            (s.root_table = 'customers_customer' AND s.root_id = c.id)
            OR (s.root_table = 'tally_tallycompanyconnection' AND s.root_id = t.id)))
          AND (t.dataset_id IS DISTINCT FROM c.dataset_id OR t.company_id <> c.company_id OR l.company_id <> t.company_id)
    ) OR EXISTS (
        SELECT 1 FROM public.tally_tallyinvoicesyncjob j
        JOIN public.tally_tallycompanyconnection t ON t.id = j.connection_id
        JOIN public.customers_customer c ON c.id = j.customer_id
        JOIN public.orders_order o ON o.id = j.order_id
        LEFT JOIN public.orders_dispatchinvoice i ON i.id = j.invoice_id
        WHERE EXISTS (SELECT 1 FROM phase2b_private.stage s WHERE s.tx = tx_id AND (
            (s.root_table = 'tally_tallycompanyconnection' AND s.root_id = t.id)
            OR (s.root_table = 'customers_customer' AND s.root_id = c.id)
            OR (s.root_table = 'orders_order' AND s.root_id = o.id)
            OR (s.root_table = 'orders_dispatchinvoice' AND s.root_id = i.id)))
          AND (t.dataset_id IS DISTINCT FROM c.dataset_id OR t.dataset_id IS DISTINCT FROM o.dataset_id
               OR (i.id IS NOT NULL AND t.dataset_id IS DISTINCT FROM i.dataset_id))
    ) OR EXISTS (
        SELECT 1 FROM public.tally_tallyledgersyncjob j
        JOIN public.tally_tallycompanyconnection t ON t.id = j.connection_id
        JOIN public.customers_customer c ON c.id = j.customer_id
        WHERE EXISTS (SELECT 1 FROM phase2b_private.stage s WHERE s.tx = tx_id AND (
            (s.root_table = 'tally_tallycompanyconnection' AND s.root_id = t.id)
            OR (s.root_table = 'customers_customer' AND s.root_id = c.id)))
          AND t.dataset_id IS DISTINCT FROM c.dataset_id
    ) THEN
        RAISE EXCEPTION 'Final graph does not have consistent inherited ownership';
    END IF;
END
$$;
ALTER FUNCTION phase2b_private.validate_final(xid8) OWNER TO phase2b_core;
REVOKE ALL ON FUNCTION phase2b_private.validate_final(xid8) FROM PUBLIC;

CREATE FUNCTION phase2b_api.{routine}(approved uuid, requested_execution uuid) RETURNS jsonb
LANGUAGE plpgsql SECURITY DEFINER {PATH} AS $$
DECLARE
    approval phase2b_private.approval%ROWTYPE;
    brand_pk bigint;
    revision bigint;
    root jsonb;
    pk bigint;
    target bigint;
    tab text;
    evidence jsonb;
    approved_company_guid uuid;
    before_hash text;
    after_hash text;
    result jsonb;
    changed bigint;
    tx_id xid8 := pg_current_xact_id();
    started timestamptz := clock_timestamp();
    {lifecycle["variables"]}
BEGIN
    IF session_user <> 'phase2b_executor' THEN RAISE EXCEPTION 'Dedicated executor login required'; END IF;
    PERFORM phase2b_private.freeze();
    SELECT * INTO approval FROM phase2b_private.approval a WHERE a.id = approved FOR UPDATE;
    IF NOT FOUND OR approval.second_reviewer IS NULL
       OR requested_execution IS DISTINCT FROM approval.execution_id
       OR approval.contract->>'purpose' IS DISTINCT FROM '{lifecycle["purpose"]}'
       OR approval.contract->>'executor' IS DISTINCT FROM session_user::text THEN
        RAISE EXCEPTION 'Approved execution identity required';
    END IF;
    SELECT a.result INTO result FROM phase2b_private.audit a WHERE a.approval_id = approved;
    IF FOUND THEN RETURN result; END IF;
    IF clock_timestamp() > (approval.contract->>'expires_at')::timestamptz THEN
        RAISE EXCEPTION 'Approval expired';
    END IF;
    brand_pk := (approval.contract->>'brand_id')::bigint;
    SELECT b.workspace_revision INTO revision FROM public.business_brand b WHERE b.id = brand_pk FOR UPDATE;
    IF NOT FOUND OR revision IS DISTINCT FROM (approval.contract->>'workspace_revision')::bigint THEN
        RAISE EXCEPTION 'Workspace revision changed';
    END IF;
    IF phase2b_private.fingerprint(false) IS DISTINCT FROM approval.contract->>'database_checkpoint' THEN
        RAISE EXCEPTION 'Approved source or preservation checkpoint changed';
    END IF;
    {lifecycle["preflight"]}
    FOR root IN SELECT value FROM jsonb_array_elements(approval.contract->'roots') LOOP
        pk := (root->>'id')::bigint;
        target := (root->>'dataset_id')::bigint;
        tab := CASE root->>'model' {model_cases} END;
        approved_company_guid := (root->>'guid')::uuid;
        IF tab IS NULL OR pk IS NULL OR pk <= 0 OR NOT EXISTS (
            SELECT 1 FROM public.business_commercialdataset d WHERE d.id = target AND d.brand_id = brand_pk
              AND d.status = 'PREPARING' AND d.mode = root->>'mode'
              AND d.verified_tally_company_guid IS NOT DISTINCT FROM approved_company_guid FOR SHARE
        ) THEN RAISE EXCEPTION 'Approved destination no longer eligible'; END IF;
        IF (CASE tab
            WHEN 'customers_customer' THEN EXISTS (
                SELECT 1 FROM public.customers_customer c
                WHERE c.id = pk AND c.company_id = brand_pk AND c.dataset_id IS NULL)
            WHEN 'orders_order' THEN EXISTS (
                SELECT 1 FROM public.orders_order o JOIN public.customers_customer c ON c.id=o.customer_id
                WHERE o.id = pk AND c.company_id = brand_pk AND o.dataset_id IS NULL)
            WHEN 'orders_dispatchinvoice' THEN EXISTS (
                SELECT 1 FROM public.orders_dispatchinvoice i JOIN public.customers_customer c ON c.id=i.customer_id
                WHERE i.id = pk AND c.company_id = brand_pk AND i.dataset_id IS NULL)
            WHEN 'tally_tallycompanyconnection' THEN EXISTS (
                SELECT 1 FROM public.tally_tallycompanyconnection t
                WHERE t.id = pk AND t.company_id = brand_pk AND t.dataset_id IS NULL)
            END) IS DISTINCT FROM TRUE THEN
            RAISE EXCEPTION 'Root is absent, owned by another Brand, or already assigned';
        END IF;
        evidence := NULL;
        IF tab = 'tally_tallycompanyconnection' THEN
            IF approved_company_guid IS NULL OR ({unsupported}) OR NOT EXISTS (
                SELECT 1 FROM public.orders_dispatchinvoice i
                WHERE i.review_status = 'APPROVED' AND i.approved_at IS NOT NULL
                  AND i.approved_tally_snapshot->>'connection_id' = pk::text
                  AND i.approved_tally_snapshot->>'tally_company_guid' = approved_company_guid::text
            ) THEN RAISE EXCEPTION 'Historical connection lacks supported corroboration'; END IF;
            SELECT jsonb_build_object('dataset_observed_guid', e.observed_guid, 'dataset_verified_at', e.observed_at,
                     'dataset_verification_connector', a.identifier, 'dataset_verification_source', 'CONNECTOR_XML')
            INTO evidence
            FROM public.tally_companyidentityevidence e
            JOIN public.tally_companyidentitychallenge c ON c.id = e.challenge_id
            JOIN public.tally_tallyagent a ON a.id = c.connector_id
            JOIN public.tally_tallycompanyconnection t ON t.id = c.connection_id
            WHERE c.brand_id = brand_pk AND t.company_id = brand_pk AND c.connection_id = pk
              AND c.connector_identifier = a.identifier AND a.connection_id = pk AND a.is_active AND a.revoked_at IS NULL
              AND e.decision = 'VERIFIED' AND e.source = 'COMPANY_XML_EXPORT'
              AND e.observed_guid = approved_company_guid AND c.expected_guid = approved_company_guid
              AND c.consumed_at = e.observed_at AND e.observed_at BETWEEN c.created_at AND c.expires_at
              AND e.observed_at BETWEEN statement_timestamp() - interval '10 minutes' AND clock_timestamp()
              AND root->'evidence_ids' @> jsonb_build_array(e.id)
            ORDER BY e.observed_at DESC, e.id LIMIT 1;
            IF evidence IS NULL THEN RAISE EXCEPTION 'Fresh approved connector observation required'; END IF;
        END IF;
        INSERT INTO phase2b_private.stage VALUES
            (tx_id, pg_backend_pid(), session_user, requested_execution, brand_pk, tab, pk, target, evidence);
    END LOOP;
    before_hash := phase2b_private.fingerprint(true {lifecycle["fingerprint_args"]});
    {''.join(updates)}
    PERFORM phase2b_private.validate_final(tx_id);
    {lifecycle["transition"]}
    after_hash := phase2b_private.fingerprint(true {lifecycle["fingerprint_args"]});
    IF after_hash IS DISTINCT FROM before_hash THEN RAISE EXCEPTION 'Unexpected preservation difference'; END IF;
    result := jsonb_build_object(
        'approval_id', approved, 'execution_id', requested_execution, 'brand_id', brand_pk,
        'workspace_revision', revision, 'database_login', session_user, 'transaction', tx_id::text,
        'first_reviewer', approval.first_reviewer, 'second_reviewer', approval.second_reviewer,
        'manifest_digest', approval.contract->>'manifest_digest',
        'preservation_checkpoint_digest', approval.contract->>'preservation_digest',
        'before_preservation_digest', before_hash, 'after_preservation_digest', after_hash,
        'assignments', approval.contract->'roots', 'started_at', started, 'completed_at', clock_timestamp(),
        'outcome', 'SYNTHETIC_COMMITTED') {lifecycle["result"]};
    INSERT INTO phase2b_private.audit VALUES (approved, requested_execution, brand_pk, clock_timestamp(), result);
    DELETE FROM phase2b_private.stage WHERE tx = tx_id;
    RETURN result;
END
$$;
ALTER FUNCTION phase2b_api.{routine}(uuid,uuid) OWNER TO phase2b_core;
REVOKE ALL ON FUNCTION phase2b_api.{routine}(uuid,uuid) FROM PUBLIC;
"""
