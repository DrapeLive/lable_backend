from importlib import import_module

from django.db import migrations

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

TABLES = ("tallysyncrun", "tallysyncrequest", "tallyinvoicesyncjob", "tallyledgersyncjob")

FORWARD = [
    """
CREATE FUNCTION sf_workspace_brand() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        PERFORM sf_dataset_require(OLD.first_managed_at IS NULL, 'managed workspace history must be retained');
        RETURN OLD;
    END IF;
    PERFORM sf_dataset_require(
        (NEW.first_managed_at IS NULL AND NEW.workspace_revision = 0)
        OR (NEW.first_managed_at IS NOT NULL AND NEW.workspace_revision > 0),
        'managed workspace marker and revision must agree');
    IF TG_OP = 'UPDATE' THEN
        PERFORM sf_dataset_require(
            OLD.first_managed_at IS NULL OR NEW.first_managed_at IS NOT DISTINCT FROM OLD.first_managed_at,
            'the first managed timestamp is immutable');
        PERFORM sf_dataset_require(
            NEW.workspace_revision >= OLD.workspace_revision AND NEW.workspace_revision - OLD.workspace_revision <= 1,
            'workspace revision must be consecutive and cannot decrease');
        IF OLD.first_managed_at IS NOT NULL AND OLD.is_active IS DISTINCT FROM NEW.is_active
            AND OLD.workspace_revision = NEW.workspace_revision THEN
            NEW.workspace_revision := OLD.workspace_revision + 1;
        END IF;
    ELSE
        PERFORM sf_dataset_require(NEW.workspace_revision <= 1, 'new workspace starts at the first revision');
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_workspace_brand_guard BEFORE INSERT OR UPDATE OF first_managed_at, workspace_revision, is_active OR DELETE
ON business_brand FOR EACH ROW EXECUTE FUNCTION sf_workspace_brand();

CREATE FUNCTION sf_workspace_active_dataset() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    owner bigint;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        IF (OLD.status = 'ACTIVE') = (NEW.status = 'ACTIVE') THEN RETURN NEW; END IF;
        owner := NEW.brand_id;
    ELSIF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'ACTIVE' THEN RETURN NEW; END IF;
        owner := NEW.brand_id;
    ELSE
        IF OLD.status <> 'ACTIVE' THEN RETURN OLD; END IF;
        owner := OLD.brand_id;
    END IF;
    UPDATE business_brand SET workspace_revision = workspace_revision + 1
    WHERE id = owner AND first_managed_at IS NOT NULL;
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_workspace_active_guard AFTER INSERT OR UPDATE OF status OR DELETE
ON business_commercialdataset FOR EACH ROW EXECUTE FUNCTION sf_workspace_active_dataset();

CREATE FUNCTION sf_workspace_draft() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    owner bigint;
    revision bigint;
    stamped bigint;
BEGIN
    IF TG_OP = 'INSERT' THEN
        IF NEW.status <> 'DRAFT' THEN RETURN NEW; END IF;
        owner := NEW.customer_id;
        stamped := NEW.draft_workspace_revision;
    ELSE
        IF TG_OP = 'UPDATE' THEN
            PERFORM sf_dataset_require(
                NEW.draft_workspace_revision IS NOT DISTINCT FROM OLD.draft_workspace_revision,
                'draft workspace provenance is immutable');
        END IF;
        IF OLD.status <> 'DRAFT' THEN
            IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
            RETURN NEW;
        END IF;
        owner := OLD.customer_id;
        stamped := OLD.draft_workspace_revision;
    END IF;
    SELECT NULLIF(b.workspace_revision, 0) INTO revision
    FROM customers_customer c
    LEFT JOIN agents_agent a ON a.id = c.agent_id
    LEFT JOIN accounts_user u ON u.id = a.user_id
    JOIN business_brand b ON b.id = COALESCE(c.company_id, u.brand_id)
    WHERE c.id = owner FOR SHARE OF b;
    PERFORM sf_dataset_require(stamped IS NOT DISTINCT FROM revision,
        'an old draft requires explicit workspace review');
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_workspace_draft_guard BEFORE INSERT OR UPDATE OR DELETE
ON orders_order FOR EACH ROW EXECUTE FUNCTION sf_workspace_draft();

CREATE FUNCTION sf_workspace_draft_item() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    previous_order bigint;
    next_order bigint;
BEGIN
    IF TG_OP <> 'INSERT' THEN previous_order := OLD.order_id; END IF;
    IF TG_OP <> 'DELETE' THEN next_order := NEW.order_id; END IF;
    PERFORM sf_dataset_require(NOT EXISTS (
        SELECT 1 FROM orders_order o
        JOIN customers_customer c ON c.id = o.customer_id
        LEFT JOIN agents_agent a ON a.id = c.agent_id
        LEFT JOIN accounts_user u ON u.id = a.user_id
        JOIN business_brand b ON b.id = COALESCE(c.company_id, u.brand_id)
        WHERE o.id IN (previous_order, next_order) AND o.status = 'DRAFT'
        AND o.draft_workspace_revision IS DISTINCT FROM NULLIF(b.workspace_revision, 0)
        FOR SHARE OF o, b
    ), 'an old draft line requires explicit workspace review');
    IF TG_OP = 'DELETE' THEN RETURN OLD; END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_workspace_draft_item_guard BEFORE INSERT OR UPDATE OR DELETE
ON orders_orderitem FOR EACH ROW EXECUTE FUNCTION sf_workspace_draft_item();

CREATE FUNCTION sf_workspace_job() RETURNS trigger LANGUAGE plpgsql AS $$
DECLARE
    revision bigint;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        PERFORM sf_dataset_require(NEW.workspace_revision IS NOT DISTINCT FROM OLD.workspace_revision,
            'queued work workspace revision is immutable');
        IF OLD.status = NEW.status THEN RETURN NEW; END IF;
    END IF;
    SELECT NULLIF(workspace_revision, 0) INTO revision FROM business_brand WHERE id = NEW.company_id FOR SHARE;
    PERFORM sf_dataset_require(FOUND AND revision IS NOT DISTINCT FROM NEW.workspace_revision,
        'queued work cannot change operational state in another workspace revision');
    RETURN NEW;
END;
$$;

CREATE FUNCTION sf_observation_challenge() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        PERFORM sf_dataset_require(
            OLD.consumed_at IS NULL AND NEW.consumed_at IS NOT NULL
            AND (to_jsonb(NEW) - 'consumed_at') = (to_jsonb(OLD) - 'consumed_at')
            AND EXISTS (SELECT 1 FROM tally_companyidentityevidence e
                WHERE e.challenge_id = OLD.id AND e.observed_at = NEW.consumed_at),
            'challenge can only be consumed once with its recorded evidence');
        RETURN NEW;
    ELSIF TG_OP = 'DELETE' THEN
        PERFORM sf_dataset_require(false, 'identity challenge is retained for audit');
        RETURN OLD;
    END IF;
    PERFORM sf_dataset_require(
        NEW.consumed_at IS NULL AND NEW.expires_at > NEW.created_at
        AND NEW.expires_at <= NEW.created_at + interval '3 minutes'
        AND EXISTS (SELECT 1 FROM tally_tallyagent a JOIN tally_tallycompanyconnection c ON c.id = a.connection_id
            WHERE a.id = NEW.connector_id AND a.identifier = NEW.connector_identifier
            AND c.id = NEW.connection_id AND c.company_id = NEW.brand_id FOR SHARE OF a, c),
        'challenge must have a bounded lifetime and exact connector ownership');
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_identity_challenge_guard BEFORE INSERT OR UPDATE OR DELETE
ON tally_companyidentitychallenge FOR EACH ROW EXECUTE FUNCTION sf_observation_challenge();

CREATE FUNCTION sf_observation_evidence() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    IF TG_OP <> 'INSERT' THEN
        PERFORM sf_dataset_require(false, 'company observation evidence is immutable');
    END IF;
    PERFORM sf_dataset_require(
        NEW.observed_guid <> '00000000-0000-0000-0000-000000000000'::uuid
        AND NEW.payload_sha256 ~ '^[0-9a-f]{64}$' AND NEW.source = 'COMPANY_XML_EXPORT'
        AND NEW.decision IN ('VERIFIED', 'REVIEW', 'MISMATCH')
        AND EXISTS (SELECT 1 FROM tally_companyidentitychallenge c WHERE c.id = NEW.challenge_id
            AND c.consumed_at IS NULL AND NEW.observed_at BETWEEN c.created_at AND c.expires_at
            AND NEW.decision = CASE
                WHEN lower(NEW.observed_company) <> lower(c.company_selector)
                    OR (c.expected_guid IS NOT NULL AND c.expected_guid <> NEW.observed_guid) THEN 'MISMATCH'
                WHEN c.expected_guid IS NULL THEN 'REVIEW'
                ELSE 'VERIFIED'
            END FOR SHARE),
        'company observation requires valid challenge provenance');
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_identity_evidence_guard BEFORE INSERT OR UPDATE OR DELETE
ON tally_companyidentityevidence FOR EACH ROW EXECUTE FUNCTION sf_observation_evidence();
""",
    *(
        f"CREATE TRIGGER sf_workspace_job_guard BEFORE INSERT OR UPDATE OF workspace_revision, status "
        f"ON tally_{table} FOR EACH ROW EXECUTE FUNCTION sf_workspace_job();"
        for table in TABLES
    ),
]

REVERSE = [
    *(f"DROP TRIGGER sf_workspace_job_guard ON tally_{table};" for table in TABLES),
    "DROP TRIGGER sf_identity_evidence_guard ON tally_companyidentityevidence;",
    "DROP TRIGGER sf_identity_challenge_guard ON tally_companyidentitychallenge;",
    "DROP TRIGGER sf_workspace_active_guard ON business_commercialdataset;",
    "DROP TRIGGER sf_workspace_draft_item_guard ON orders_orderitem;",
    "DROP TRIGGER sf_workspace_draft_guard ON orders_order;",
    "DROP TRIGGER sf_workspace_brand_guard ON business_brand;",
    "DROP FUNCTION sf_observation_evidence();",
    "DROP FUNCTION sf_observation_challenge();",
    "DROP FUNCTION sf_workspace_job();",
    "DROP FUNCTION sf_workspace_active_dataset();",
    "DROP FUNCTION sf_workspace_draft_item();",
    "DROP FUNCTION sf_workspace_draft();",
    "DROP FUNCTION sf_workspace_brand();",
]


class Migration(migrations.Migration):
    dependencies = [
        ("business", "0007_workspace_provenance"), ("tally", "0041_workspace_provenance"),
        ("orders", "0025_draft_workspace_provenance"),
    ]
    operations = [PostgresSQL(FORWARD, REVERSE)]
