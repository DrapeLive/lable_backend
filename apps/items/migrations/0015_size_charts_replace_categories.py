from collections import defaultdict

from django.db import migrations


def tally_chart_updates(apps, alias):
    items = apps.get_model("items", "Item").objects.using(alias)
    charts = apps.get_model("items", "ItemType").objects.using(alias)
    configs = apps.get_model("tally", "TallyStockMasterConfiguration").objects.using(alias)
    rules = apps.get_model("tally", "TallyMappingRule").objects.using(alias)
    by_category = defaultdict(set)
    by_chart = defaultdict(set)
    for brand, category, chart in items.values_list("brand_id", "category", "item_type_id").distinct():
        by_category[brand, category].add(chart)
        by_chart[brand, chart].add(category)
    eligible = set(charts.filter(is_active=True).values_list("brand_id", "pk"))
    errors = []

    def chart_key(company, category, reference):
        if not isinstance(category, str) or not category:
            errors.append(f"{reference} has a category condition that needs review")
            return None
        if not by_category[company, category] and category.startswith("size-chart:") and category[11:].isdigit():
            if (company, int(category[11:])) in eligible:
                return category
        matches = by_category[company, category]
        if len(matches) == 1:
            chart = next(iter(matches))
            if (company, chart) in eligible and by_chart[company, chart] == {category}:
                return f"size-chart:{chart}"
        errors.append(f"{reference} for company {company}")
        return category

    staged_configs = []
    keys = set()
    for config in configs.filter(is_active=True, item_id__isnull=True).exclude(category="").iterator():
        key = chart_key(config.company_id, config.category, f"stock mapping {config.pk}")
        identity = (config.connection_id, key)
        if identity in keys:
            errors.append(f"conflicting stock mapping {config.pk} for connection {config.connection_id}")
        keys.add(identity)
        if key != config.category:
            config.category = key
            staged_configs.append(config)

    staged_rules = []
    for rule in rules.filter(is_active=True).iterator():
        reference = f"mapping rule {rule.pk}"
        key = chart_key(rule.company_id, rule.category_filter, reference) if rule.category_filter else ""
        condition = dict(rule.match_condition or {})
        matched_charts = {
            chart_key(rule.company_id, condition[field], reference)
            for field in ("category", "item_category") if field in condition
        }
        if len(matched_charts) > 1 or (key and matched_charts and key not in matched_charts):
            errors.append(f"{reference} has conflicting chart conditions")
        elif matched_charts:
            condition.pop("item_category", None)
            condition["category"] = next(iter(matched_charts))
        if key != rule.category_filter or condition != rule.match_condition:
            rule.category_filter = key
            rule.match_condition = condition
            staged_rules.append(rule)

    if errors:
        raise RuntimeError("Review Tally category mappings before dropping product categories: " + ", ".join(errors))
    return staged_configs, staged_rules


def migrate_tally_references(apps, schema_editor):
    alias = schema_editor.connection.alias
    configs, rules = tally_chart_updates(apps, alias)
    apps.get_model("tally", "TallyStockMasterConfiguration").objects.using(alias).bulk_update(configs, ["category"])
    apps.get_model("tally", "TallyMappingRule").objects.using(alias).bulk_update(rules, ["category_filter", "match_condition"])


class Migration(migrations.Migration):
    dependencies = [("items", "0014_prepare_category_retirement")]

    operations = [
        # The schema can step back for migration rehearsals. Recover original
        # category labels and Tally selectors from the pre-cutover backup.
        migrations.RunPython(migrate_tally_references, migrations.RunPython.noop),
        migrations.RemoveField(model_name="item", name="category"),
        migrations.DeleteModel(name="ItemCategory"),
    ]
