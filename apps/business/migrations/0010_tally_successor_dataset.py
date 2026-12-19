from importlib import import_module

from django.db import migrations, models
from django.db.models import Q

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

FORWARD = """
CREATE FUNCTION public.sf_tally_successor_review(approval bigint, brand bigint, native_guid uuid)
RETURNS jsonb LANGUAGE sql SET search_path = pg_catalog, public AS $$
    SELECT review.details->'successor'
    FROM public.tally_tallymanagementaudit review
    JOIN public.tally_tallymanagementaudit request
      ON request.id::text = review.details->>'request' AND request.action = 'TALLY_SOURCE_REQUEST'
    JOIN public.tally_tallycompanyconnection predecessor ON predecessor.id = review.connection_id
    JOIN public.business_commercialdataset books ON books.id = predecessor.dataset_id
    WHERE review.id = approval AND review.action = 'TALLY_SOURCE_REVIEW'
      AND review.company_id = brand AND request.company_id = brand AND predecessor.company_id = brand
      AND request.connection_id = predecessor.id AND request.actor_id <> review.actor_id
      AND review.details->>'finding' = 'split_verified'
      AND review.details->'successor'->>'contract' = 'TALLY_XML_SPLIT_SUCCESSOR_V1'
      AND request.details->'source_candidate'->>'purpose' = 'successor'
      AND request.details->'source_candidate'->>'company_guid' = native_guid::text
      AND predecessor.dataset_observed_guid = native_guid AND books.brand_id = brand
      AND review.details->'successor'->>'company' = request.details->'source_candidate'->>'name'
      AND review.details->'successor'->>'data_directory' = request.details->'source_candidate'->>'data_directory'
      AND review.details->'successor'->>'books_from' = request.details->'source_candidate'->>'books_from'
$$;

CREATE FUNCTION public.sf_tally_successor_dataset_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
DECLARE
    approval jsonb;
BEGIN
    IF TG_OP = 'UPDATE' THEN
        PERFORM public.sf_dataset_require(NEW.tally_successor_review_id
            IS NOT DISTINCT FROM OLD.tally_successor_review_id, 'Tally successor lineage is immutable');
        RETURN NEW;
    END IF;
    IF NEW.tally_successor_review_id IS NULL THEN RETURN NEW; END IF;
    PERFORM public.sf_dataset_read_committed();
    PERFORM 1 FROM public.business_brand WHERE id = NEW.brand_id FOR UPDATE;
    approval := public.sf_tally_successor_review(NEW.tally_successor_review_id, NEW.brand_id,
                                                NEW.verified_tally_company_guid);
    PERFORM public.sf_dataset_require(approval IS NOT NULL AND NEW.mode = 'TALLY'
        AND NEW.status = 'PREPARING' AND NEW.name = approval->>'company'
        AND EXISTS (
            SELECT 1 FROM public.tally_tallymanagementaudit r
            JOIN public.tally_tallycompanyconnection c ON c.id = r.connection_id
            JOIN public.business_commercialdataset d ON d.id = c.dataset_id
            JOIN public.business_brand b ON b.id = d.brand_id
            WHERE r.id = NEW.tally_successor_review_id AND d.status = 'ACTIVE'
              AND r.details->>'source_revision' = b.workspace_revision::text
        ) AND NOT EXISTS (
            SELECT 1 FROM public.business_commercialdataset d
            JOIN public.tally_tallymanagementaudit r ON r.id = d.tally_successor_review_id
            WHERE d.brand_id = NEW.brand_id AND d.verified_tally_company_guid = NEW.verified_tally_company_guid
              AND (lower(r.details->'successor'->>'data_directory') = lower(approval->>'data_directory')
                   OR r.details->'successor'->>'books_from' = approval->>'books_from')
        ), 'a same-GUID dataset requires a new, independently verified successor of the current workspace');
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_tally_successor_guard BEFORE INSERT OR UPDATE OF tally_successor_review_id
ON public.business_commercialdataset FOR EACH ROW EXECUTE FUNCTION public.sf_tally_successor_dataset_guard();
"""

REVERSE = """
SELECT public.sf_dataset_require(NOT EXISTS (
    SELECT 1 FROM public.business_commercialdataset WHERE tally_successor_review_id IS NOT NULL
), 'registered Tally successor datasets must be retained');
DROP TRIGGER sf_tally_successor_guard ON public.business_commercialdataset;
DROP FUNCTION public.sf_tally_successor_dataset_guard();
DROP FUNCTION public.sf_tally_successor_review(bigint,bigint,uuid);
"""


class Migration(migrations.Migration):
    dependencies = [("business", "0009_brand_commercial_pause"), ("tally", "0057_same_guid_source_reviews")]
    operations = [
        migrations.AddField("commercialdataset", "tally_successor_review",
            models.OneToOneField("tally.tallymanagementaudit", on_delete=models.PROTECT, null=True,
                                 editable=False, related_name="+")),
        migrations.RemoveConstraint("commercialdataset", "dataset_unique_guid_per_brand"),
        migrations.AddConstraint("commercialdataset", models.UniqueConstraint(
            fields=["brand", "verified_tally_company_guid"], name="dataset_unique_guid_per_brand",
            condition=Q(verified_tally_company_guid__isnull=False, tally_successor_review__isnull=True))),
        PostgresSQL(FORWARD, REVERSE),
    ]
