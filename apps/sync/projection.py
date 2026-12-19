from datetime import timedelta

from django.core import signing
from django.db.models import Max
from django.utils import timezone
from django.utils.cache import add_never_cache_headers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from .events import pruned_through, tail_cursor
from .models import SyncChange


DELTA_LIMIT = 100


def projection_page(request, queryset, *, company, scope, limit, serialize, visible,
                    affected, minutes, salt, row_key, removal_key, metadata=None, initial=None,
                    reset_on=None, reset_entities=(), delta_limit=DELTA_LIMIT):
    """Use the same commit boundary for snapshot continuations and catch-up."""
    query = request.query_params
    now = timezone.now()
    boundary = tail_cursor(company)
    pruned = pruned_through(company)

    def respond(**values):
        response = Response({
            "schema": 2, "scope": scope, "server_time": now.isoformat(),
            "authorized_until": (now + timedelta(minutes=minutes)).isoformat(),
            **(metadata or {}), **values,
        })
        add_never_cache_headers(response)
        return response

    if token := query.get("snapshot"):
        try:
            original_scope, start, upper, after = signing.loads(token, salt=salt, max_age=3600)
        except (signing.BadSignature, ValueError):
            return respond(mode="reset")
        if original_scope != scope or not pruned <= start <= boundary:
            return respond(mode="reset")
    elif "since" in query:
        try:
            since = int(query["since"])
        except (ValueError, TypeError) as error:
            raise ValidationError({"since": "Use a durable synchronization cursor."}) from error
        if query.get("scope") != scope or not pruned <= since <= boundary:
            return respond(mode="reset")
        window = list(visible(SyncChange.objects.filter(company_id=company, seq__gt=since, seq__lte=boundary))
                      .order_by("seq").values_list("seq", "entity", "entity_id")[:delta_limit + 1])
        if since < pruned_through(company):
            return respond(mode="reset")
        more = len(window) > delta_limit
        changes = window[:delta_limit]
        if any((entity, key) == reset_on or entity in reset_entities for _, entity, key in changes):
            return respond(mode="reset")
        ids, possible_removals = affected(changes)
        if len(ids) > delta_limit:
            # A single dependency event can affect more rows than the event window.
            # Rebuild through signed snapshot pages instead of acknowledging a partial delta.
            return respond(mode="reset")
        rows = serialize(queryset.filter(pk__in=ids), delta_limit) if ids else []
        return respond(mode="delta", cursor=str(changes[-1][0] if more else boundary), has_more=more,
                       **{row_key: rows, removal_key: sorted(possible_removals - {row["id"] for row in rows})})
    else:
        start, after = boundary, 0
        upper = queryset.aggregate(upper=Max("pk"))["upper"] or 0

    page = serialize(queryset.filter(pk__gt=after, pk__lte=upper), limit + 1)
    rows = page[:limit]
    continuation = signing.dumps([scope, start, upper, rows[-1]["id"]], salt=salt) if len(page) > limit else None
    return respond(mode="snapshot", cursor=str(start), next_snapshot=continuation,
                   **{row_key: rows}, **(initial if after == 0 and initial else {}))


def numeric_targets(changes):
    return [(kind, int(key)) for _, kind, key in changes
            if key.isascii() and key.isdecimal() and len(key) <= 18]
