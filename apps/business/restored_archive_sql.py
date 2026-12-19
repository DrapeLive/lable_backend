"""Install the one-time archive contract on an explicitly reviewed test restore."""

from importlib import import_module


def relationship_guards():
    baseline = import_module("apps.business.migrations.0005_commercial_relationship_guards")
    for root, fields in (("customer", "ARRAY['company_id','dataset_id']"), ("order", "ARRAY['dataset_id']")):
        body = baseline.FUNCTIONS[root]
        invariant = "OLD.dataset_id IS NOT DISTINCT FROM NEW.dataset_id"
        condition = f"""(
            current_user = 'stockflow_restore_archive_executor'
            AND OLD.dataset_id IS NULL AND NEW.dataset_id IS NOT NULL
            AND to_jsonb(OLD) - {fields} = to_jsonb(NEW) - {fields}
        )"""
        body = body.replace("    IF TG_OP = 'UPDATE' THEN",
                            f"    IF TG_OP = 'UPDATE' THEN\n        archive_move := {condition};", 1)
        body = body.replace("DECLARE", "DECLARE\n    archive_move boolean := false;", 1)
        body = body.replace(f"{invariant},", f"{invariant} OR archive_move,", 1)
        body = body.replace("        IF ROW(OLD.", "        IF NOT archive_move AND ROW(OLD.", 1)
        if root == "order":
            body = body.replace("SELECT dataset_id INTO parent_books",
                                "SELECT CASE WHEN archive_move AND dataset_id IS NULL THEN NEW.dataset_id ELSE dataset_id END INTO parent_books")
        yield f"""CREATE OR REPLACE FUNCTION public.sf_dataset_{root}() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public, pg_temp AS $$ {body} $$;"""


SQL = r"""
BEGIN;
SELECT public.sf_dataset_require(current_database() = :'archive_database', 'incorrect test database');
CREATE ROLE stockflow_restore_archive_executor NOLOGIN;
CREATE SCHEMA stockflow_restore_archive;
REVOKE ALL ON SCHEMA stockflow_restore_archive FROM PUBLIC;
CREATE TABLE stockflow_restore_archive.scope (
    brand_id bigint NOT NULL, actor_id bigint NOT NULL, destination_id bigint NOT NULL,
    connection_id bigint NOT NULL, agent_ids bigint[] NOT NULL, web_role name NOT NULL
);
CREATE TABLE stockflow_restore_archive.receipt (
    archive_id bigint PRIMARY KEY, scope_fingerprint text NOT NULL, applied_at timestamptz NOT NULL
);
INSERT INTO stockflow_restore_archive.scope VALUES (
    :'archive_brand'::bigint, :'archive_actor'::bigint, :'archive_destination'::bigint,
    :'archive_connection'::bigint, :'archive_agents'::bigint[], :'archive_web_role'
);

GRANT USAGE ON SCHEMA public, stockflow_restore_archive TO stockflow_restore_archive_executor;
GRANT SELECT ON stockflow_restore_archive.scope TO stockflow_restore_archive_executor;
GRANT INSERT ON stockflow_restore_archive.receipt TO stockflow_restore_archive_executor;
GRANT SELECT ON public.business_brand, public.business_commercialdataset,
    public.customers_customer, public.orders_order, public.accounts_user, public.agents_agent,
    public.orders_dispatchinvoice, public.orders_orderitem, public.items_item, public.items_itemvariant,
    public.tally_tallycompanyconnection, public.tally_tallyledger,
    public.tally_tallyinvoicesyncjob, public.tally_tallyledgersyncjob,
    public.tally_tallyfleetstate, public.tally_tallysyncrequest TO stockflow_restore_archive_executor;
GRANT UPDATE (first_managed_at, workspace_revision) ON public.business_brand TO stockflow_restore_archive_executor;
GRANT INSERT (brand_id,name,mode,status,created_at,updated_at,archived_at),
    UPDATE (status,activated_at,archived_at) ON public.business_commercialdataset TO stockflow_restore_archive_executor;
GRANT USAGE ON SEQUENCE public.business_commercialdataset_id_seq TO stockflow_restore_archive_executor;
GRANT UPDATE (id) ON public.accounts_user, public.agents_agent TO stockflow_restore_archive_executor;
GRANT UPDATE (dataset_id, company_id) ON public.customers_customer TO stockflow_restore_archive_executor;
GRANT UPDATE (dataset_id) ON public.orders_order TO stockflow_restore_archive_executor;

CREATE FUNCTION stockflow_restore_archive.census(brand bigint, actor bigint, destination bigint)
RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $census$
DECLARE
    approved stockflow_restore_archive.scope%ROWTYPE;
    cust_ids bigint[];
    order_ids bigint[];
    evidence jsonb;
BEGIN
    SELECT * INTO approved FROM stockflow_restore_archive.scope s
      WHERE s.brand_id=brand AND s.actor_id=actor AND s.destination_id=destination AND s.web_role=session_user;
    IF NOT FOUND OR NOT EXISTS (
      SELECT 1 FROM public.business_brand b JOIN public.accounts_user u ON u.brand_id=b.id
       WHERE b.id=brand AND b.is_active AND b.workspace_revision=0 AND b.first_managed_at IS NULL
         AND b.commercial_pause_id IS NULL AND u.id=actor AND u.is_active AND u.role='ADMIN'
    ) OR NOT EXISTS (
      SELECT 1 FROM public.business_commercialdataset d JOIN public.tally_tallycompanyconnection t ON t.dataset_id=d.id
       WHERE d.id=destination AND d.brand_id=brand AND d.mode='TALLY' AND d.status='PREPARING'
         AND t.id=approved.connection_id AND t.company_id=brand AND t.is_enabled AND t.retired_at IS NULL
         AND t.dataset_observed_guid=d.verified_tally_company_guid AND t.dataset_verified_at IS NOT NULL
         AND t.dataset_verification_source='CONNECTOR_XML'
    ) OR EXISTS (
      SELECT 1 FROM public.business_commercialdataset d WHERE d.brand_id=brand AND d.status IN ('ACTIVE','ARCHIVED')
    ) OR EXISTS (
      SELECT 1 FROM public.tally_tallycompanyconnection t WHERE t.company_id=brand AND t.dataset_id IS NULL
    ) OR EXISTS (
      SELECT 1 FROM public.tally_tallyfleetstate f JOIN public.tally_tallycompanyconnection t ON t.id=f.connection_id
       WHERE t.company_id=brand
    ) OR EXISTS (
      SELECT 1 FROM public.tally_tallysyncrequest s WHERE s.company_id=brand AND s.status IN ('QUEUED','CLAIMED')
    ) THEN
        RETURN NULL;
    END IF;

    SELECT ARRAY(SELECT c.id FROM public.customers_customer c LEFT JOIN public.agents_agent a ON a.id=c.agent_id
      LEFT JOIN public.accounts_user u ON u.id=a.user_id WHERE c.company_id=brand OR u.brand_id=brand
      EXCEPT SELECT c.id FROM public.customers_customer c WHERE c.dataset_id=destination) INTO cust_ids;
    SELECT ARRAY(SELECT o.id FROM public.orders_order o WHERE o.customer_id=ANY(cust_ids)) INTO order_ids;
    IF EXISTS (
      SELECT 1 FROM public.customers_customer c LEFT JOIN public.agents_agent a ON a.id=c.agent_id
      LEFT JOIN public.accounts_user u ON u.id=a.user_id WHERE c.id=ANY(cust_ids) AND (
        c.dataset_id IS NOT NULL OR c.source<>'LEGACY' OR c.tally_ledger_id IS NOT NULL OR c.tally_synced_at IS NOT NULL
        OR (c.company_id IS NOT NULL AND c.company_id<>brand)
        OR (c.company_id IS NULL AND c.agent_id IS NULL)
        OR (c.agent_id IS NOT NULL AND (u.brand_id IS DISTINCT FROM brand OR NOT c.agent_id=ANY(approved.agent_ids)))
      )
    ) OR EXISTS (
      SELECT 1 FROM public.orders_order o JOIN public.customers_customer c ON c.id=o.customer_id
      LEFT JOIN public.accounts_user creator ON creator.id=o.created_by_id
      LEFT JOIN public.orders_order parent ON parent.id=o.split_from_id
      WHERE o.id=ANY(order_ids) AND (
        o.dataset_id IS NOT NULL OR o.draft_workspace_revision IS NOT NULL
        OR o.status NOT IN ('DRAFT','PENDING','EDITING','PACKED','DISPATCHED')
        OR (o.agent_id IS NOT NULL AND o.agent_id IS DISTINCT FROM c.agent_id)
        OR (creator.brand_id IS NOT NULL AND creator.brand_id<>brand)
        OR (parent.id IS NOT NULL AND (NOT parent.id=ANY(order_ids) OR parent.customer_id<>o.customer_id))
      )
    ) OR EXISTS (
      SELECT 1 FROM public.orders_order o WHERE o.split_from_id=ANY(order_ids) AND NOT o.id=ANY(order_ids)
    ) OR EXISTS (
      SELECT 1 FROM public.orders_orderitem l LEFT JOIN public.items_itemvariant v ON v.id=l.variant_id
      LEFT JOIN public.items_item i ON i.id=coalesce(v.item_id,l.item_id) WHERE l.order_id=ANY(order_ids) AND (
        (i.id IS NOT NULL AND i.brand_id IS DISTINCT FROM brand)
        OR (v.id IS NOT NULL AND l.item_id IS NOT NULL AND v.item_id<>l.item_id)
      )
    ) OR EXISTS (
      SELECT 1 FROM public.orders_dispatchinvoice i WHERE i.customer_id=ANY(cust_ids)
        OR i.original_order_id=ANY(order_ids) OR i.dispatch_order_id=ANY(order_ids)
    ) OR EXISTS (
      SELECT 1 FROM public.tally_tallyledger l WHERE l.customer_id=ANY(cust_ids)
    ) OR EXISTS (
      SELECT 1 FROM public.tally_tallyinvoicesyncjob j WHERE j.customer_id=ANY(cust_ids) OR j.order_id=ANY(order_ids)
    ) OR EXISTS (
      SELECT 1 FROM public.tally_tallyledgersyncjob j WHERE j.customer_id=ANY(cust_ids)
    ) THEN
        RETURN NULL;
    END IF;

    evidence := jsonb_build_object(
      'customers', (SELECT jsonb_agg(to_jsonb(c) ORDER BY c.id) FROM public.customers_customer c WHERE c.id=ANY(cust_ids)),
      'orders', (SELECT jsonb_agg(to_jsonb(o) ORDER BY o.id) FROM public.orders_order o WHERE o.id=ANY(order_ids)),
      'lines', (SELECT jsonb_agg(to_jsonb(l) ORDER BY l.id) FROM public.orders_orderitem l WHERE l.order_id=ANY(order_ids))
    );
    RETURN jsonb_build_object('fingerprint', encode(sha256(convert_to(evidence::text,'UTF8')),'hex'),
      'customers',cardinality(cust_ids),'orders',cardinality(order_ids),
      'open_orders',(SELECT count(*) FROM public.orders_order o WHERE o.id=ANY(order_ids) AND o.status<>'DISPATCHED'));
END
$census$;

CREATE FUNCTION stockflow_restore_archive.apply(brand bigint, actor bigint, destination bigint, expected text)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, public, pg_temp AS $apply$
DECLARE
    proof jsonb;
    archived bigint;
    affected bigint;
    boundary timestamptz := clock_timestamp();
    target_connection bigint;
BEGIN
    PERFORM 1 FROM public.business_brand b WHERE b.id=brand FOR UPDATE;
    proof := stockflow_restore_archive.census(brand, actor, destination);
    IF proof IS NULL OR expected IS NULL OR expected <> proof->>'fingerprint' THEN
        RAISE EXCEPTION 'Restored archive preview changed' USING ERRCODE='23514';
    END IF;
    SELECT s.connection_id INTO STRICT target_connection FROM stockflow_restore_archive.scope s
      WHERE s.brand_id=brand AND s.actor_id=actor AND s.destination_id=destination;
    IF NOT EXISTS (SELECT 1 FROM public.tally_tallyledger l WHERE l.connection_id=target_connection AND l.is_customer)
       OR EXISTS (SELECT 1 FROM public.tally_tallyledger l LEFT JOIN public.customers_customer c ON c.id=l.customer_id
          WHERE l.connection_id=target_connection AND l.is_customer AND
             (c.dataset_id IS DISTINCT FROM destination OR c.company_id IS DISTINCT FROM brand
              OR c.tally_ledger_id IS DISTINCT FROM l.id OR c.source IS DISTINCT FROM 'TALLY')) THEN
        RAISE EXCEPTION 'Restored archive requires verified destination customers' USING ERRCODE='23514';
    END IF;

    INSERT INTO public.business_commercialdataset(brand_id,name,mode,status,created_at,updated_at,archived_at)
      VALUES(brand,'Existing StockFlow data','STANDALONE','ARCHIVED',boundary,boundary,boundary) RETURNING id INTO archived;
    UPDATE public.customers_customer c SET dataset_id=archived, company_id=brand
      WHERE c.dataset_id IS NULL AND (c.company_id=brand OR EXISTS (
        SELECT 1 FROM public.agents_agent a JOIN public.accounts_user u ON u.id=a.user_id
         WHERE a.id=c.agent_id AND u.brand_id=brand));
    GET DIAGNOSTICS affected=ROW_COUNT;
    PERFORM public.sf_dataset_require(affected=(proof->>'customers')::bigint, 'customer archive coverage changed');
    UPDATE public.orders_order o SET dataset_id=archived
      WHERE o.dataset_id IS NULL AND EXISTS (SELECT 1 FROM public.customers_customer c
                                               WHERE c.id=o.customer_id AND c.dataset_id=archived);
    GET DIAGNOSTICS affected=ROW_COUNT;
    PERFORM public.sf_dataset_require(affected=(proof->>'orders')::bigint, 'order archive coverage changed');
    UPDATE public.business_commercialdataset SET status='ACTIVE', activated_at=boundary WHERE id=destination AND brand_id=brand;
    UPDATE public.business_brand SET first_managed_at=boundary, workspace_revision=1 WHERE id=brand;
    INSERT INTO stockflow_restore_archive.receipt VALUES(archived,expected,boundary);
    RETURN archived;
END
$apply$;

ALTER FUNCTION stockflow_restore_archive.census(bigint,bigint,bigint) OWNER TO stockflow_restore_archive_executor;
ALTER FUNCTION stockflow_restore_archive.apply(bigint,bigint,bigint,text) OWNER TO stockflow_restore_archive_executor;
REVOKE ALL ON FUNCTION stockflow_restore_archive.census(bigint,bigint,bigint),
    stockflow_restore_archive.apply(bigint,bigint,bigint,text) FROM PUBLIC;
GRANT USAGE ON SCHEMA stockflow_restore_archive TO :"archive_web_role";
GRANT EXECUTE ON FUNCTION stockflow_restore_archive.census(bigint,bigint,bigint),
    stockflow_restore_archive.apply(bigint,bigint,bigint,text) TO :"archive_web_role";
"""


def installation_sql():
    return "\n".join([SQL, *relationship_guards(), "COMMIT;"])
