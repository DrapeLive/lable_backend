from importlib import import_module

from django.db import migrations, models
from django.db.models import Q

PostgresSQL = import_module("apps.business.migrations.0005_commercial_relationship_guards").PostgresSQL

FORWARD = """
CREATE FUNCTION public.sf_tally_successor_connection_guard() RETURNS trigger
LANGUAGE plpgsql SET search_path = pg_catalog, public AS $$
BEGIN
    IF TG_OP = 'UPDATE' THEN
        PERFORM public.sf_dataset_require(NEW.successor_review_id IS NOT DISTINCT FROM OLD.successor_review_id,
            'Tally successor connection lineage is immutable');
    END IF;
    IF NEW.successor_review_id IS NOT NULL THEN
        PERFORM public.sf_dataset_require(EXISTS (
            SELECT 1 FROM public.business_commercialdataset d
            JOIN public.tally_tallymanagementaudit r ON r.id = d.tally_successor_review_id
            WHERE d.tally_successor_review_id = NEW.successor_review_id AND d.brand_id = NEW.company_id
              AND d.verified_tally_company_guid::text = NEW.external_id
              AND r.details->'successor'->>'company' = NEW.name
        ), 'a Tally successor connection must match its verified dataset and source');
    END IF;
    IF NEW.dataset_id IS NOT NULL THEN
        PERFORM public.sf_dataset_require(EXISTS (
            SELECT 1 FROM public.business_commercialdataset d WHERE d.id = NEW.dataset_id
              AND d.tally_successor_review_id IS NOT DISTINCT FROM NEW.successor_review_id
        ), 'the Tally connection and dataset must have the same source generation');
    END IF;
    RETURN NEW;
END;
$$;
CREATE TRIGGER sf_tally_successor_guard BEFORE INSERT OR UPDATE OF successor_review_id, dataset_id, name, external_id
ON public.tally_tallycompanyconnection FOR EACH ROW EXECUTE FUNCTION public.sf_tally_successor_connection_guard();
"""

REVERSE = """
SELECT public.sf_dataset_require(NOT EXISTS (
    SELECT 1 FROM public.tally_tallycompanyconnection WHERE successor_review_id IS NOT NULL
), 'registered Tally successor connections must be retained');
DROP TRIGGER sf_tally_successor_guard ON public.tally_tallycompanyconnection;
DROP FUNCTION public.sf_tally_successor_connection_guard();
"""


class Migration(migrations.Migration):
    dependencies = [("tally", "0057_same_guid_source_reviews"), ("business", "0010_tally_successor_dataset")]
    operations = [
        migrations.AddField("tallycompanyconnection", "successor_review",
            models.OneToOneField("tally.tallymanagementaudit", on_delete=models.PROTECT, null=True,
                                 editable=False, related_name="+")),
        migrations.RemoveConstraint("tallycompanyconnection", "uniq_tally_unretired_company_external"),
        migrations.AddConstraint("tallycompanyconnection", models.UniqueConstraint(
            fields=["company", "external_id"], name="uniq_tally_unretired_company_external",
            condition=Q(retired_at__isnull=True, successor_review__isnull=True))),
        PostgresSQL(FORWARD, REVERSE),
    ]
