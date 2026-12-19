"""Lifecycle SQL composed with the existing disposable executor, never installed by a migration."""


def lifecycle_sql(enabled):
    if not enabled:
        return dict(routine="execute", purpose="DISPOSABLE_SYNTHETIC_ATTRIBUTION",
                    variables="", fingerprint_args="", transition="", result="", preflight="""
    IF EXISTS (SELECT 1 FROM public.business_brand b WHERE b.id=brand_pk AND b.commercial_pause_id IS NOT NULL)
    THEN RAISE EXCEPTION 'Attribution-only execution cannot change a paused Brand'; END IF;
""")
    return {
        "routine": "execute_initial_cutover",
        "purpose": "DISPOSABLE_SYNTHETIC_INITIAL_CUTOVER",
        "variables": """
    lifecycle jsonb;
    operation_id uuid;
    active_id bigint;
    archives bigint[];
    lifecycle_ids bigint[];
    boundary_time timestamptz;
""",
        "preflight": """
    lifecycle := approval.contract->'cutover';
    operation_id := (lifecycle->>'operation_id')::uuid;
    active_id := (lifecycle->>'active_id')::bigint;
    archives := ARRAY(SELECT value::bigint FROM jsonb_array_elements_text(lifecycle->'archive_ids'));
    lifecycle_ids := array_append(archives, active_id);
    IF revision <> 0 OR active_id IS NULL OR active_id = ANY(archives)
       OR lifecycle->>'source_workspace' IS DISTINCT FROM 'legacy'
       OR lifecycle->>'client_protocol' IS DISTINCT FROM '2'
       OR NOT EXISTS (SELECT 1 FROM public.business_brand b WHERE b.id=brand_pk AND b.is_active
                      AND b.first_managed_at IS NULL AND b.commercial_pause_id=operation_id)
       OR cardinality(lifecycle_ids) <> (SELECT count(*) FROM public.business_commercialdataset d
                                        WHERE d.brand_id=brand_pk AND d.status='PREPARING' AND d.id=ANY(lifecycle_ids)
                                          AND d.activated_at IS NULL AND d.archived_at IS NULL)
       OR cardinality(lifecycle_ids) <> (SELECT count(*) FROM public.business_commercialdataset d WHERE d.brand_id=brand_pk)
    THEN RAISE EXCEPTION 'Initial cutover scope, pause or lifecycle changed'; END IF;
""",
        "fingerprint_args": ", brand_pk, lifecycle_ids",
        "transition": """
    IF EXISTS (SELECT 1 FROM public.customers_customer c LEFT JOIN public.agents_agent a ON a.id=c.agent_id
               LEFT JOIN public.accounts_user u ON u.id=a.user_id
               WHERE (c.company_id=brand_pk OR u.brand_id=brand_pk) AND c.dataset_id IS NULL)
       OR EXISTS (SELECT 1 FROM public.tally_tallycompanyconnection t
                  WHERE t.company_id=brand_pk AND t.dataset_id IS NULL)
       OR EXISTS (SELECT 1 FROM public.orders_order o JOIN public.customers_customer c ON c.id=o.customer_id
                  WHERE c.company_id=brand_pk AND o.dataset_id IS DISTINCT FROM c.dataset_id)
       OR EXISTS (SELECT 1 FROM public.orders_dispatchinvoice i JOIN public.customers_customer c ON c.id=i.customer_id
                  WHERE c.company_id=brand_pk AND i.dataset_id IS DISTINCT FROM c.dataset_id)
    THEN RAISE EXCEPTION 'Initial cutover would hide unassigned or inconsistent commercial roots'; END IF;
    IF EXISTS (SELECT 1 FROM jsonb_array_elements_text(lifecycle->'readiness'->'retained_open_order_ids') AS saved(id)
               WHERE NOT EXISTS (SELECT 1 FROM public.orders_order o JOIN public.customers_customer c ON c.id=o.customer_id
                                 WHERE o.id=saved.id::bigint AND c.company_id=brand_pk AND o.dataset_id=ANY(archives)
                                   AND o.status IN ('DRAFT', 'PENDING', 'EDITING', 'PACKED')))
    THEN RAISE EXCEPTION 'Retained orders must belong to the archived source workspaces'; END IF;
    IF EXISTS (SELECT 1 FROM public.business_commercialdataset d WHERE d.id=active_id AND d.mode='TALLY')
       AND 1 <> (SELECT count(*) FROM public.tally_tallycompanyconnection t
                 JOIN public.business_commercialdataset d ON d.id=t.dataset_id
                 JOIN public.tally_tallyagent a ON a.connection_id=t.id
                 WHERE d.id=active_id AND t.company_id=brand_pk AND t.is_enabled
                   AND t.dataset_observed_guid=d.verified_tally_company_guid AND a.is_active AND a.revoked_at IS NULL
                   AND t.dataset_verification_connector=a.identifier)
    THEN RAISE EXCEPTION 'Active Tally destination requires one verified registered connection'; END IF;
    boundary_time := clock_timestamp();
    UPDATE public.business_commercialdataset SET status='ARCHIVED', archived_at=boundary_time
      WHERE brand_id=brand_pk AND id=ANY(archives);
    UPDATE public.business_commercialdataset SET status='ACTIVE', activated_at=boundary_time
      WHERE brand_id=brand_pk AND id=active_id;
    -- Enter managed mode after crossing the ACTIVE boundary. The lifecycle
    -- trigger sees an untouched Brand on this initial transition.
    UPDATE public.business_brand SET first_managed_at=boundary_time, workspace_revision=1, commercial_pause_id=NULL
      WHERE id=brand_pk;
    IF NOT EXISTS (SELECT 1 FROM public.business_brand WHERE id=brand_pk AND first_managed_at=boundary_time
                   AND workspace_revision=1 AND commercial_pause_id IS NULL)
       OR EXISTS (SELECT 1 FROM public.business_commercialdataset
                  WHERE brand_id=brand_pk AND
                  ((id=active_id AND (status<>'ACTIVE' OR activated_at IS DISTINCT FROM boundary_time OR archived_at IS NOT NULL))
                  OR (id<>active_id AND (status<>'ARCHIVED' OR archived_at IS DISTINCT FROM boundary_time OR activated_at IS NOT NULL))))
    THEN RAISE EXCEPTION 'Initial cutover final visibility verification failed'; END IF;
""",
        "result": """|| jsonb_build_object('cutover', lifecycle, 'current_workspace_revision', 1,
            'active_dataset_id', active_id, 'archived_dataset_ids', archives)""",
    }
