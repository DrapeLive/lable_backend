"""Internal dataset operations for a Brand resolved by the caller's authorization."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from datetime import datetime
from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.db.models import Q, Exists, OuterRef, Subquery
from django.utils import timezone
from rest_framework.exceptions import APIException

from .models import Brand, CommercialDataset

COMMERCIAL_PROTOCOL = 2


class CommercialMaintenance(APIException):
    status_code = 409
    default_detail = {
        "code": "commercial_maintenance",
        "detail": "Commercial changes are paused for this workspace.",
    }


@dataclass(frozen=True)
class OperatingContext:
    brand_id: int | None
    dataset_id: int | None
    mode: str | None
    legacy: bool
    actor_id: int | None = None
    revision: int = 0
    managed: bool = False
    paused: bool = False

    @property
    def available(self):
        return self.legacy or self.dataset_id is not None

    @property
    def event_scope(self):
        if self.managed:
            root = f"dataset:{self.dataset_id}" if self.dataset_id else "closed"
            return f"{root}@{self.revision}"
        return "legacy" if self.legacy else f"dataset:{self.dataset_id}" if self.dataset_id else None

    @property
    def provenance(self):
        return self.revision if self.managed else None

    def metadata(self):
        return {
            "company_id": self.brand_id or 0, "dataset_id": self.dataset_id,
            "workspace": self.event_scope or "closed", "workspace_revision": self.revision,
            "commercial_protocol": COMMERCIAL_PROTOCOL, "workspace_managed": self.managed,
            "operating_mode": self.mode, "commercial_maintenance": self.paused,
        }

    def scope(self, queryset, field="dataset_id"):
        if not self.available:
            return queryset.none()
        queryset = queryset.filter(**{field: self.dataset_id})
        if self.legacy:
            return queryset.filter(Exists(Brand.objects.filter(
                pk=self.brand_id, is_active=True, first_managed_at__isnull=True, workspace_revision=0,
            )), ~Exists(CommercialDataset.objects.filter(
                brand_id=self.brand_id, status__in=("ACTIVE", "ARCHIVED"),
            )))
        relation = field.removesuffix("_id")
        return queryset.filter(**{
            f"{relation}__brand_id": self.brand_id, f"{relation}__status": "ACTIVE",
            f"{relation}__brand__is_active": True,
            f"{relation}__brand__workspace_revision": self.revision,
        })

    def require(self):
        if not self.available:
            from rest_framework.exceptions import PermissionDenied
            raise PermissionDenied("No operational commercial dataset is available.")
        return self


_locked_context = ContextVar("locked_commercial_context", default=None)
_report_context = ContextVar("commercial_report_context", default=None)


def operating_context(brand_id):
    """Resolve commercial scope for a Brand already authorized by the caller."""
    locked = _locked_context.get()
    if locked is not None and locked.brand_id == brand_id:
        return locked
    report = _report_context.get()
    if report is not None and report.brand_id == brand_id:
        return report
    return _load_operating_context(brand_id)


def _load_operating_context(brand_id):
    if not brand_id:
        return OperatingContext(None, None, None, False)
    from apps.tally.models import TallyCompanyConnection

    datasets = CommercialDataset.objects.filter(brand_id=OuterRef("pk"))
    active = datasets.filter(status=CommercialDataset.Status.ACTIVE).order_by("pk")
    brand = Brand.objects.filter(pk=brand_id).annotate(
        active_id=Subquery(active.values("pk")[:1]),
        active_mode=Subquery(active.values("mode")[:1]),
        has_archive=Exists(datasets.filter(status=CommercialDataset.Status.ARCHIVED)),
        has_legacy_tally=Exists(TallyCompanyConnection.objects.filter(
            company_id=OuterRef("pk"), dataset__isnull=True, retired_at__isnull=True,
        )),
    ).values("is_active", "first_managed_at", "workspace_revision", "active_id", "active_mode", "has_archive",
             "has_legacy_tally", "commercial_pause_id").first()
    if not brand:
        return OperatingContext(brand_id, None, None, False)
    revision = brand["workspace_revision"]
    managed = bool(brand["first_managed_at"] or revision)
    kwargs = {"revision": revision, "managed": managed, "paused": brand["commercial_pause_id"] is not None}
    if not brand["is_active"] or (managed and not (brand["first_managed_at"] and revision)):
        return OperatingContext(brand_id, None, None, False, **kwargs)
    if brand["active_id"] is not None:
        return OperatingContext(brand_id, brand["active_id"], brand["active_mode"], False, **kwargs)
    # PREPARING alone represents staging. An archive is evidence of prior cutover.
    legacy = not brand["has_archive"] and not managed
    mode = ("TALLY" if brand["has_legacy_tally"] else "STANDALONE") if legacy else None
    return OperatingContext(brand_id, None, mode, legacy, **kwargs)


def actor_context(actor, *, brand_id=None):
    if not actor.is_authenticated or not actor.is_active:
        return operating_context(None)
    if brand_id is not None and brand_id != actor.brand_id and not actor.is_superuser:
        return operating_context(None)
    return replace(operating_context(brand_id if brand_id is not None else actor.brand_id), actor_id=actor.pk)


def platform_legacy(queryset, brand_paths):
    """Preserve existing platform-admin access to pre-cutover records only."""
    managed = CommercialDataset.objects.filter(status__in=("ACTIVE", "ARCHIVED")).values("brand_id")
    recorded = Brand.objects.filter(Q(first_managed_at__isnull=False) | Q(range_protocol_required=True)).values("pk")
    for path in brand_paths:
        queryset = queryset.exclude(**{f"{path}__in": managed}).exclude(**{f"{path}__in": recorded})
    return queryset.filter(dataset_id__isnull=True)


@contextmanager
def commercial_report_context(brand_id):
    """Reuse one report's scope while its caller holds the shared row locks."""
    context = _load_operating_context(brand_id)
    token = _report_context.set(context)
    try:
        yield context
    finally:
        _report_context.reset(token)


def lock_operation_lane(brand_id, lane, *, shared=False):
    # Negative bigint keys are reserved for these per-Brand operational locks.
    offset = {"orders": 0, "accounting": 1}[lane]
    lock = "pg_advisory_xact_lock_shared" if shared else "pg_advisory_xact_lock"
    with connection.cursor() as cursor:
        cursor.execute(f"SELECT {lock}(%s)", [-(brand_id * 2 + offset)])


@contextmanager
def commercial_operation(brand_id, *, lane=None, shared_lane=False, allow_paused=False):
    """Freeze workspace authority, then serialize only the selected operation lane."""
    current = _locked_context.get()
    if current is not None and current.brand_id == brand_id:
        yield current
        return
    with transaction.atomic():
        if brand_id and lane and connection.vendor == "postgresql":
            with connection.cursor() as cursor:
                cursor.execute("SELECT commercial_pause_id FROM business_brand WHERE id=%s FOR SHARE", [brand_id])
                brand = cursor.fetchone()
                if brand is None:
                    raise Brand.DoesNotExist()
                if brand[0] is not None and not allow_paused:
                    raise CommercialMaintenance()
                cursor.execute(
                    "SELECT id FROM business_commercialdataset WHERE brand_id=%s ORDER BY id FOR SHARE", [brand_id],
                )
            lock_operation_lane(brand_id, lane, shared=shared_lane)
        elif brand_id:
            brand = Brand.objects.select_for_update().only("commercial_pause_id").get(pk=brand_id)
            if brand.commercial_pause_id is not None and not allow_paused:
                raise CommercialMaintenance()
            list(CommercialDataset.objects.filter(brand_id=brand_id).order_by("pk").select_for_update()
                 .values_list("pk", flat=True))
        context = _load_operating_context(brand_id)
        token = _locked_context.set(context)
        try:
            yield context
        finally:
            _locked_context.reset(token)


@transaction.atomic
def advance_workspace_revision(*, tenant, expected_revision):
    """Future internal orchestration boundary. Does not change any dataset status."""
    from django.db.models import F

    brand = Brand.objects.select_for_update().get(pk=persisted_brand_id(tenant), is_active=True)
    if brand.workspace_revision != expected_revision:
        raise ValidationError("Workspace revision changed.")
    if brand.first_managed_at is None:
        Brand.objects.filter(pk=brand.pk).update(first_managed_at=timezone.now(), workspace_revision=1)
    else:
        Brand.objects.filter(pk=brand.pk).update(workspace_revision=F("workspace_revision") + 1)
    return expected_revision + 1


@dataclass(frozen=True)
class VerifiedTallyCompanyIdentity:
    """Evidence supplied by trusted code after checking the observed company GUID."""

    brand_id: int
    guid: UUID
    verified_at: datetime

    def __post_init__(self):
        if not isinstance(self.guid, UUID) or self.guid.int == 0:
            raise ValidationError("A verified, nonzero Tally company GUID is required.")
        if not isinstance(self.verified_at, datetime) or timezone.is_naive(self.verified_at):
            raise ValidationError("A timezone-aware verification timestamp is required.")


def persisted_brand_id(tenant):
    if not isinstance(tenant, Brand) or tenant.pk is None or tenant._state.adding:
        raise ValidationError("A persisted, authorized Brand is required.")
    return tenant.pk


def _datasets(tenant):
    return CommercialDataset.objects.filter(brand_id=persisted_brand_id(tenant))


def _verified_guid(tenant, identity):
    if not isinstance(identity, VerifiedTallyCompanyIdentity) or identity.brand_id != tenant.pk:
        raise ValidationError("Verified Tally company identity must belong to the authorized Brand.")
    return identity.guid


def _dataset_name(name):
    if not isinstance(name, str) or not name.strip() or len(name.strip()) > 200:
        raise ValidationError("Dataset name must contain between 1 and 200 characters.")
    return name.strip()


def get_dataset(*, tenant, dataset_id):
    """A foreign ID and a missing ID both raise CommercialDataset.DoesNotExist."""
    return _datasets(tenant).get(pk=dataset_id)


def get_active_dataset(*, tenant):
    try:
        return _datasets(tenant).get(status=CommercialDataset.Status.ACTIVE)
    except CommercialDataset.DoesNotExist:
        return None


def get_dataset_by_verified_identity(*, tenant, identity):
    return _datasets(tenant).get(
        mode=CommercialDataset.Mode.TALLY, verified_tally_company_guid=_verified_guid(tenant, identity),
    )


def prepare_standalone_dataset(*, tenant, name):
    return _datasets(tenant).create(
        brand=tenant, name=_dataset_name(name), mode=CommercialDataset.Mode.STANDALONE,
    )


def prepare_tally_dataset(*, tenant, identity, name, successor_review=None):
    """Reuse the original or independently authorized successor in any lifecycle state."""
    return _datasets(tenant).get_or_create(
        brand=tenant,
        mode=CommercialDataset.Mode.TALLY,
        verified_tally_company_guid=_verified_guid(tenant, identity),
        tally_successor_review=successor_review,
        defaults={"name": _dataset_name(name), "tally_identity_verified_at": identity.verified_at},
    )


@contextmanager
def commercial_relationship_write():
    """Use PostgreSQL guards as the single source of relationship validation."""
    if connection.vendor != "postgresql":
        raise ValidationError("Commercial relationship establishment requires PostgreSQL integrity guards.")
    try:
        with transaction.atomic():
            yield
    except IntegrityError as exc:
        if getattr(getattr(exc.__cause__, "diag", None), "constraint_name", None) != "commercial_dataset_relationship":
            raise
        raise ValidationError(str(exc.__cause__).splitlines()[0]) from exc


def create_dataset_customer(*, tenant, dataset_id, name, agent_id=None, tally_ledger_id=None):
    """Create new attributed records through an authorized tenant context."""
    from apps.customers.models import Customer

    with commercial_relationship_write():
        dataset = _datasets(tenant).select_for_update(no_key=True).get(pk=dataset_id)
        if dataset.status == CommercialDataset.Status.ARCHIVED:
            raise ValidationError("An archived dataset cannot receive new customers.")
        return Customer.objects.create(
            company=tenant, dataset=dataset, name=name, agent_id=agent_id,
            tally_ledger_id=tally_ledger_id, source="TALLY" if tally_ledger_id else "LEGACY",
        )
