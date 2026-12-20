import json
from itertools import batched
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.business.models import Brand
from apps.items.models import Item, ItemCategory
from apps.sync.events import defer_publication_changes


class Command(BaseCommand):
    help = "Export categories from a backup database or recover them for one company. Imports default to a dry run."

    def add_arguments(self, parser):
        parser.add_argument("--company", type=int, required=True)
        mode = parser.add_mutually_exclusive_group(required=True)
        mode.add_argument("--export", action="store_true")
        mode.add_argument("--input", type=Path)
        parser.add_argument("--apply", action="store_true")

    def handle(self, *args, company, export, input, apply, **options):
        if not Brand.objects.filter(pk=company).exists():
            raise CommandError("Company not found.")
        if export:
            if apply:
                raise CommandError("Use --apply only when importing a file.")
            self._export(company)
            return
        categories, assignments = self._read_file(input, company)
        self._restore(company, categories, assignments, apply)

    def _export(self, company):
        categories = ItemCategory.objects.filter(brand_id=company).values_list("name", flat=True)
        products = Item.objects.filter(brand_id=company).exclude(category="").order_by("pk")
        self.stdout.write(json.dumps({
            "company_id": company,
            "categories": list(categories),
            "assignments": [
                {"id": item_id, "category": name}
                for item_id, name in products.values_list("pk", "category")
            ],
        }, ensure_ascii=False))

    def _read_file(self, path, company):
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as error:
            raise CommandError(f"Could not read the category export: {error}") from error
        if not isinstance(payload, dict) or type(payload.get("company_id")) is not int or payload["company_id"] != company:
            raise CommandError("The category export belongs to a different company or has no company ID.")
        categories = payload.get("categories")
        assignments = payload.get("assignments")
        if not isinstance(categories, list) or not isinstance(assignments, list):
            raise CommandError("The export must contain category and assignment lists.")
        if any(not self._valid_label(name) for name in categories):
            raise CommandError("Category names must contain 1 to 100 characters.")

        by_item = {}
        for assignment in assignments:
            if not isinstance(assignment, dict):
                raise CommandError("Invalid category assignment.")
            item_id = assignment.get("id")
            name = assignment.get("category")
            if type(item_id) is not int or item_id < 1 or item_id in by_item or not self._valid_label(name):
                raise CommandError("Invalid or duplicate category assignment.")
            by_item[item_id] = name
        return set(categories), by_item

    @staticmethod
    def _valid_label(name):
        return isinstance(name, str) and bool(name.strip()) and len(name) <= 100

    @transaction.atomic
    def _restore(self, company, categories, assignments, apply):
        if apply:
            Brand.objects.select_for_update().get(pk=company)
        definitions = ItemCategory.objects.filter(brand_id=company)
        missing_categories = categories - set(definitions.values_list("name", flat=True))
        missing_products = set(assignments)
        retained_products = []
        restored = 0
        now = timezone.now()

        with defer_publication_changes(company):
            if apply:
                for name in sorted(missing_categories):
                    definitions.get_or_create(name=name, defaults={"brand_id": company})
            for batch in batched(sorted(assignments), 500):
                products = Item.objects.filter(brand_id=company, pk__in=batch).only("pk", "category", "brand_id")
                if apply:
                    products = products.order_by("pk").select_for_update()
                for product in products:
                    missing_products.remove(product.pk)
                    category = assignments[product.pk]
                    if product.category:
                        if product.category != category:
                            retained_products.append(product.pk)
                        continue
                    if apply:
                        product.category = category
                        product.catalog_updated_at = now
                        product.save(update_fields=["category", "catalog_updated_at"])
                    restored += 1

        prefix = "Applied" if apply else "Dry run"
        self.stdout.write(f"{prefix}. Category definitions to restore: {len(missing_categories)}. Product assignments: {restored}.")
        if missing_products:
            self.stdout.write(f"Products missing from company {company}: {', '.join(map(str, sorted(missing_products)))}")
        if retained_products:
            self.stdout.write(f"Products with a newer category kept: {', '.join(map(str, sorted(retained_products)))}")
