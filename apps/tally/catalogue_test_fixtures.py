from django.utils.text import slugify

from apps.items.models import ItemType


def size_chart(company, name):
    if not name:
        return None
    return ItemType.objects.get_or_create(
        brand=company, code=slugify(name)[:60], defaults={"name": name},
    )[0]


def size_chart_key(company, name):
    chart = size_chart(company, name)
    return f"size-chart:{chart.pk}" if chart else ""
