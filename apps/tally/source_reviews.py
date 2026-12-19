"""Record the independently reviewed origin of a same-GUID Tally source."""

from datetime import date, timedelta
from json import dumps
from pathlib import PureWindowsPath
from re import fullmatch
from uuid import uuid4

from django.conf import settings
from django.db import IntegrityError, connections
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.business.commercial_views import check_workspace
from apps.business.datasets import commercial_operation

from .connection_lifecycle import guid
from .models import TallyManagementAudit


REQUEST = "TALLY_SOURCE_REQUEST"
REVIEW = "TALLY_SOURCE_REVIEW"
PURPOSES = {"successor", "recovery", "duplicate", "uncertain"}
FINDINGS = {"split_verified", "restore_verified", "duplicate_verified", "unresolved"}
SPLIT_CONTRACT = "TALLY_XML_SPLIT_SUCCESSOR_V1"


def split_period(scope):
    """Only a reviewed fiscal boundary can label a split as a new financial year."""
    start = date.fromisoformat(scope["starting_from"])
    books = date.fromisoformat(scope["books_from"])
    anniversary = (start.replace(year=start.year + 1, day=28) if (start.month, start.day) == (2, 29)
                   else start.replace(year=start.year + 1))
    return {"fiscal_year_start": start.isoformat(), "fiscal_year_end": (anniversary - timedelta(days=1)).isoformat(),
            "books_from": books.isoformat(), "source_kind": "IN_YEAR_SPLIT" if books != start else
            "ANNUAL_SUCCESSOR" if scope.get("consecutive_year") else "VERIFIED_SPLIT"}


def qualified_successor(review):
    scope = review.details.get("successor") if review else None
    if (not isinstance(scope, dict) or scope.get("contract") != SPLIT_CONTRACT
            or review.details.get("finding") != "split_verified"):
        return None
    known = settings.TALLY_SPLIT_SUCCESSOR_QUALIFICATIONS.get(scope["provider_version"])
    if known != {"edition": scope["provider_edition"], "evidence_digest": scope["qualification_digest"]}:
        return None
    return scope


def successor_for_invitation(brand_id, context, company_guid, name, review_id=None):
    from .company_onboarding import active_scope, enabled

    if not enabled() or not context.managed or not isinstance(name, str) or not 0 < len(name) <= 200:
        return None
    reviews = TallyManagementAudit.objects.filter(
        company_id=brand_id, connection__dataset_id=context.dataset_id, action=REVIEW,
        connection__dataset_observed_guid=company_guid, details__source_revision=context.revision,
        details__finding="split_verified", details__successor__company=name,
    )
    if review_id is not None:
        reviews = reviews.filter(pk=review_id)
    matches = [review for review in reviews.select_related("connection") if qualified_successor(review)]
    if len(matches) != 1:
        return None
    review = matches[0]
    predecessor = active_scope(review.connection)
    return review if predecessor and predecessor["epoch"] == qualified_successor(review)["predecessor_epoch"] else None


def _seal_split(technical, case, data):
    from .company_onboarding import active_scope

    source = active_scope(technical)
    candidate = case.details["source_candidate"]
    if not source or not isinstance(data, dict) or candidate["purpose"] != "successor":
        raise ValidationError("The split must name the current verified predecessor.")
    try:
        fiscal_start = date.fromisoformat(data["starting_from"])
        predecessor_start = date.fromisoformat(data["predecessor_books_from"])
        books_from = date.fromisoformat(candidate["books_from"])
        prior_fiscal = data.get("predecessor_starting_from") or source.get("starting_from")
        prior_fiscal_start = date.fromisoformat(prior_fiscal) if prior_fiscal else None
    except (KeyError, ValueError, TypeError) as exc:
        raise ValidationError("Use the dates from the independently verified company reports.") from exc
    qualified = settings.TALLY_SPLIT_SUCCESSOR_QUALIFICATIONS.get(source["provider_version"], {})
    if (not fiscal_start <= books_from or predecessor_start >= books_from or fiscal_start.year == 9999
            or (prior_fiscal_start and (prior_fiscal_start > predecessor_start or
                source.get("starting_from", prior_fiscal_start.isoformat()) != prior_fiscal_start.isoformat()))
            or (source.get("books_from") and source["books_from"] != predecessor_start.isoformat())
            or candidate["name"].casefold() == technical.name.casefold()
            or PureWindowsPath(candidate["data_directory"]) == PureWindowsPath(source["data_directory"])
            or qualified.get("edition") != source["provider_edition"]
            or not fullmatch(r"[0-9a-f]{64}", qualified.get("evidence_digest", ""))):
        raise ValidationError("The split needs a distinct runtime, later Books From date and qualified provider release.")
    consecutive = bool(prior_fiscal_start and fiscal_start == books_from
                       and fiscal_start.year == prior_fiscal_start.year + 1
                       and (fiscal_start.month, fiscal_start.day) == (prior_fiscal_start.month, prior_fiscal_start.day))
    return {"contract": SPLIT_CONTRACT, "company": candidate["name"], "company_guid": candidate["company_guid"],
            "epoch": str(uuid4()), "predecessor_epoch": source["epoch"], "starting_from": fiscal_start.isoformat(),
            "books_from": candidate["books_from"], "data_directory": candidate["data_directory"],
            "endpoint": source["endpoint"], "provider_version": source["provider_version"],
            "provider_edition": source["provider_edition"], "qualification_digest": qualified["evidence_digest"],
            "consecutive_year": consecutive}


def requests_for(technical):
    return TallyManagementAudit.objects.filter(company_id=technical.company_id, connection=technical,
        action=REQUEST, details__has_key="source_candidate")


def list_reviews(technical, context, actor):
    pending = list(requests_for(technical).order_by("-pk")[:10])
    decisions = {row.details["request"]: row for row in TallyManagementAudit.objects.filter(
        company_id=technical.company_id, connection=technical, action=REVIEW,
        details__request__in=[request.pk for request in pending],
    )}
    return [
        {"id": request.pk, "candidate": request.details["source_candidate"],
         "finding": decisions[request.pk].details["finding"] if request.pk in decisions else None,
         "note": decisions[request.pk].details["note"] if request.pk in decisions else None,
         "successor_enrollment": (technical.dataset_id == context.dataset_id
                                  and request.details["source_revision"] == context.revision
                                  and bool(qualified_successor(decisions.get(request.pk)))),
         "can_review": request.pk not in decisions and actor.is_staff and actor.is_superuser
                       and actor.pk != request.actor_id and request.details["source_revision"] == context.revision}
        for request in pending
    ]


def request_review(request, technical):
    data = request.data
    name = data.get("name")
    directory = data.get("data_directory")
    purpose = data.get("purpose")
    if (not isinstance(name, str) or not 0 < len(name.strip()) <= 200
            or not isinstance(directory, str) or not 0 < len(directory) <= 500 or "\x00" in directory
            or not isinstance(purpose, str) or purpose not in PURPOSES
            or guid(data.get("company_guid")) != technical.dataset_observed_guid):
        raise ValidationError("Enter the exact observed name and directory for this shared Tally identity.")
    path = PureWindowsPath(directory)
    if not path.is_absolute() or not fullmatch(r"[A-Za-z]:", path.drive) or ".." in path.parts:
        raise ValidationError("Enter an exact local Windows company data directory.")
    date_text = data.get("books_from")
    try:
        books_from = date.fromisoformat(date_text)
        if date_text != books_from.isoformat():
            raise ValueError
    except (ValueError, TypeError) as exc:
        raise ValidationError("Enter the Books From date as shown by Tally.") from exc
    candidate = {"name": name.strip(), "data_directory": str(path), "books_from": books_from.isoformat(),
                 "purpose": purpose, "company_guid": str(technical.dataset_observed_guid)}
    with commercial_operation(technical.company_id) as context:
        check_workspace(request, context)
        details = {"source_revision": context.revision, "source_candidate": candidate}
        events = requests_for(technical).filter(details=details)
        prior = events.order_by("-pk").first()
        if prior is None or TallyManagementAudit.objects.filter(connection=technical, action=REVIEW,
                details__request=prior.pk).exists():
            prior = TallyManagementAudit.objects.create(company_id=context.brand_id, connection=technical,
                actor=request.user, action=REQUEST, details=details)
        return Response({"request": prior.pk}, status=201)


def record_review(request, technical, context, database_alias):
    data = request.data
    actor = request.user
    if not actor.is_staff or not actor.is_superuser:
        raise PermissionDenied("An independent company reviewer is required.")
    case_id = data.get("request")
    if type(case_id) is not int or not 0 < case_id < 2**63:
        raise ValidationError("Select the source review request.")
    case = requests_for(technical).filter(pk=case_id, details__source_revision=context.revision).first()
    if not case:
        raise NotFound("This source review is unavailable in the current workspace.")
    if actor.pk == case.actor_id:
        raise PermissionDenied("The requester cannot review the same source.")
    finding, digest, note = data.get("finding"), data.get("evidence_digest"), data.get("note")
    if (not isinstance(finding, str) or finding not in FINDINGS
            or not isinstance(digest, str) or not fullmatch(r"[0-9a-f]{64}", digest)
            or not isinstance(note, str) or not 0 < len(note.strip()) <= 500):
        raise ValidationError("Record a finding, the independent evidence SHA-256 and a concise explanation.")
    evidence = {"request": case.pk, "source_revision": context.revision, "finding": finding,
                "evidence_digest": digest, "note": note.strip()}
    if "successor" in data:
        if finding != "split_verified":
            raise ValidationError("Only an independently verified split can authorize successor enrollment.")
        evidence["successor"] = _seal_split(technical, case, data["successor"])
    try:
        with connections[database_alias].cursor() as cursor:
            cursor.execute("SELECT public.sf_tally_record_source_review(%s,%s,%s,%s::jsonb)",
                           [context.brand_id, technical.pk, actor.pk, dumps(evidence)])
    except IntegrityError as exc:
        raise ValidationError("This request changed or already has an independent finding.") from exc
    return Response(status=204)
