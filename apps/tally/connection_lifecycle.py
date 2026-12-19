"""Identity and provisioning rules shared by ordinary pairing entry points."""

import re
from uuid import UUID

from django.db.models import Value
from django.db.models.functions import Lower, Replace
from rest_framework.exceptions import PermissionDenied, ValidationError

from apps.business.datasets import operating_context

from .models import TallyCompanyConnection


def guid(value):
    try:
        parsed = UUID(str(value))
    except (TypeError, ValueError):
        return None
    return parsed if parsed.int else None


def master_record_id(value, company_guid=None):
    if key := guid(value):
        return str(key)
    if isinstance(value, str) and company_guid:
        key = value.lower()
        prefix = f"{company_guid}-"
        if key.startswith(prefix) and re.fullmatch(r"[0-9a-f]{8}", key[len(prefix):]):
            return key
    return None


def normalized_guid(field):
    """Match persisted UUID spellings without depending on database collation."""
    value = Lower(field)
    for part in ("urn:uuid:", "{", "}", "-"):
        value = Replace(value, Value(part), Value(""))
    return value


def matches_identifier(connection, supplied):
    """Compare the registered identifier. Company labels are only display data."""
    expected = connection.external_id
    expected_guid = guid(expected)
    return expected_guid == guid(supplied) if expected_guid else expected == supplied


def eligible_technical_rows(queryset):
    return queryset.filter(is_enabled=True, retired_at__isnull=True).exclude(status="DISABLED")


def pairing_connection(company, identifier):
    """Resolve inside the caller's Brand-locked commercial operation."""
    from .operating_scope import operational_connections

    identifier = identifier.strip()
    if not identifier or len(identifier) > 200:
        raise ValidationError({"external_id": "A stable company identifier is required."})
    context = operating_context(company.pk)
    if not context.available:
        raise PermissionDenied("An operational business workspace is required for pairing.")
    if not context.legacy:
        candidate = operational_connections(company.pk).first()
        if candidate and matches_identifier(candidate, identifier):
            return candidate
        raise PermissionDenied("Use the approved company lifecycle for a different company.")
    registered = TallyCompanyConnection.objects.filter(company=company)
    retained_identity = any(matches_identifier(row, identifier) for row in
                            registered.filter(retired_at__isnull=False).only("external_id"))
    if retained_identity:
        raise PermissionDenied("A retired connection requires verified restoration.")
    candidates = list(registered.filter(retired_at__isnull=True).order_by("pk")[:2])
    if not candidates:
        return TallyCompanyConnection.objects.create(company=company, external_id=identifier)
    candidate = candidates[0]
    if (len(candidates) == 1 and candidate.dataset_id is None and candidate.is_enabled
            and candidate.status != "DISABLED" and matches_identifier(candidate, identifier)):
        return candidate
    raise PermissionDenied("Resolve the existing company through the approved lifecycle before pairing another.")
