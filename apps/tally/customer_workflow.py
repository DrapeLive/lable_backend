from apps.accounts.permissions import OPERATOR_ROLES
"""Published Tally customer masters, exclusive assignments and explicit legacy transition."""
from django.core import signing
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.business.models import Brand
from apps.business.datasets import actor_context, commercial_operation, operating_context
from apps.customers.models import Customer
from .connection_lifecycle import master_record_id
from .models import (TallyLedger, TallyLedgerGroup, TallyAgentGroupAssignment,
                     TallyManagementAudit, TallyCompanyConnection)
from . import gst


def company_customers(company_id):
    if company_id is None:
        return Customer.objects.none()
    return Customer.objects.filter(
        Q(company_id=company_id, agent__isnull=True)
        | Q(company_id=company_id, agent__user__brand_id=company_id)
        | Q(company__isnull=True, source="LEGACY", agent__user__brand_id=company_id)
    ).filter(
        Q(source="LEGACY", tally_ledger__isnull=True)
        | Q(tally_ledger__company_id=company_id,
            tally_ledger__connection__company_id=company_id)
    )


def ancestry(group, by_id):
    result = []
    while group is not None and group.pk not in result:
        result.append(group.pk)
        parent = by_id.get(group.parent_id)
        if parent is not None and (parent.company_id != group.company_id or
                                   parent.connection_id != group.connection_id):
            break
        group = parent
    return result


def assigned_agents(group_ids, assignments):
    return {a.agent_id for a in assignments if a.group_id in group_ids and
        (a.group_id == (group_ids[0] if group_ids else None) or a.include_nested)
        and a.agent.is_active and a.agent.user.is_active}


CUSTOMER_ACCOUNTING_FIELDS = ("name", "gst", "address", "state", "state_code", "country", "pincode", "pan",
                              "gst_registration_type")


def has_verified_ledger_association(customer, ledger, connection=None):
    """Check Phase 5 readback evidence after the caller establishes workspace ownership."""
    group = ledger.parent_group
    company_guid = (connection or ledger.connection).dataset_observed_guid
    return bool(
        customer.tally_ledger_id == ledger.pk and ledger.customer_id == customer.pk
        and customer.import_status == "ACTIVE" and customer.tally_synced_at is not None
        and ledger.is_customer and master_record_id(ledger.external_id, company_guid)
        and group and group.company_id == ledger.company_id and group.connection_id == ledger.connection_id
        and master_record_id(group.external_id, company_guid)
    )


def ledger_accounting_conflicts(customer, ledger):
    def text(value):
        return str(value or "").strip().casefold()

    def country(value):
        return "in" if text(value) in {"india", "bharat"} else text(value)

    values = {
        "name": (text(customer.name), text(ledger.name)),
        "gst": (text(customer.gst), text(ledger.gstin)),
        "address": (str(customer.address or "").strip(), str(ledger.address or "").strip()),
        "state": (text(customer.state), text(ledger.state)),
        "country": (country(customer.country), country(ledger.country)),
        "pincode": (text(customer.pincode), text(ledger.pincode)),
        "pan": (text(customer.pan), text(ledger.pan)),
        "gst_registration_type": (text(gst.tally_gst_registration_type(customer.gst_registration_type)),
                                  text(gst.tally_gst_registration_type(ledger.gst_registration_type)
                                       or ledger.gst_registration_type)),
    }
    return [field for field, (local, observed) in values.items() if observed and local != observed]


def _propagate_customer_fields_from_ledger(customer, ledger):
    """Safely propagate GST-relevant fields from TallyLedger to Customer.

    Only populates empty customer fields; never overwrites verified non-empty values.
    Validates state names against known Indian GST state codes.
    Normalizes GST registration type to internal choice keys.
    """
    # State and state_code
    if ledger.state and not customer.state:
        state_name = ledger.state.strip()
        state_code = gst.STATE_NAMES.get(state_name)
        _, state_errors = gst.validate_state_and_gstin(state_name, state_code, customer.gst)
        if state_code and "state_gstin_mismatch" not in state_errors:
            customer.state = state_name
            customer.state_code = state_code
        # Unknown state name or GSTIN mismatch: leave empty - admin must verify

    # GST registration type
    if ledger.gst_registration_type and not customer.gst_registration_type:
        normalized = gst.normalize_gst_registration_type(ledger.gst_registration_type)
        valid_types = {"REGULAR", "COMPOSITION", "UNREGISTERED", "COMPOSITION_UNREGISTERED", "CONSUMER", "OTHER"}
        if normalized in valid_types:
            customer.gst_registration_type = normalized

    # Country — Tally stores full names ("India"); Customer model uses ISO codes ("IN")
    if ledger.country and not customer.country:
        raw = ledger.country.strip()
        if raw.upper() in ("INDIA", "BHARAT"):
            raw = "IN"
        customer.country = raw[:8] or "IN"

    # Pincode
    if ledger.pincode and not customer.pincode:
        customer.pincode = ledger.pincode.strip()[:20]

    # PAN
    if ledger.pan and not customer.pan:
        customer.pan = ledger.pan.strip()[:20]

    # Place of supply defaults to state only when state info is known, internally
    # consistent (an invalid state like "kerela" must not yield a code), and
    # consistent with the GSTIN state.
    _, cust_state_errors = gst.validate_state_and_gstin(
        customer.state, customer.state_code, customer.gst)
    pos_code = gst.gst_state_code(customer.state_code)
    if not {"state_gstin_mismatch", "state_code_unknown"} & set(cust_state_errors) and \
            pos_code in gst.INDIAN_STATES and (not customer.state or
            gst.STATE_NAMES.get(customer.state) == pos_code):
        if not customer.place_of_supply:
            customer.place_of_supply = customer.state or gst.gst_state_name(pos_code)
        if not customer.place_of_supply_code:
            customer.place_of_supply_code = pos_code
    elif not customer.state_code and customer.state and gst.STATE_NAMES.get(customer.state):
        customer.place_of_supply = customer.state


def imported_customer_agents(customers, company_id, dataset_id):
    assignments = TallyAgentGroupAssignment.objects.filter(
        company_id=company_id, group__company_id=company_id,
        group__connection__company_id=company_id, agent__user__brand_id=company_id,
        group__connection__dataset_id=dataset_id, group__connection__retired_at__isnull=True,
    ).select_related("agent__user", "group")
    by_connection = {}
    for assignment in assignments:
        by_connection.setdefault(assignment.group.connection_id, []).append(assignment)
    return {
        pk: assigned_agents(ancestry, by_connection.get(connection_id, ()))
        for pk, ancestry, connection_id in customers.filter(
            source="TALLY", import_status__in=["ACTIVE", "MISSING"],
        ).values_list("pk", "tally_ancestry", "tally_ledger__connection_id")
    }


def authorized_customers(user, include_inactive=False, *, company_id=None, hide_superseded=False):
    if not user.is_authenticated or not user.is_active:
        return Customer.objects.none()
    if company_id is not None and not user.is_superuser:
        if company_id != user.brand_id:
            return Customer.objects.none()
    company_id = company_id if company_id is not None else user.brand_id
    context = actor_context(user, brand_id=company_id)
    qs = context.scope(company_customers(company_id))
    if not context.available:
        return qs
    if not include_inactive:
        qs = qs.filter(is_active=True)
    if user.role in OPERATOR_ROLES or user.is_superuser:
        if not hide_superseded or not context.legacy:
            return qs
        imported = context.scope(company_customers(company_id)).filter(source="TALLY", is_active=True)
        tally_gstins = imported.exclude(gst="").values_list("gst", flat=True)
        tally_names = imported.exclude(name="").values_list("name", flat=True)
        return qs.exclude(
            Q(source="LEGACY")
            & ~Q(import_status="REVIEW") & ~Q(tally_ledger_jobs__operation="CREATE")
            & (Q(gst__in=tally_gstins) | Q(name__in=tally_names))
        )
    agent = getattr(user, "agent", None)
    if user.role != "AGENT" or agent is None or not agent.is_active or company_id is None:
        return Customer.objects.none()
    ids = [pk for pk, agents in imported_customer_agents(qs, company_id, context.dataset_id).items() if agents == {agent.pk}]
    return qs.filter(Q(source="LEGACY", agent=agent) | Q(pk__in=ids))


def validate_customer_access(user, customer):
    company_id = user.brand_id
    if company_id is None and user.is_superuser:
        company_id = customer.company_id or (customer.agent.user.brand_id if customer.agent_id else None)
        if not operating_context(company_id).legacy or Brand.objects.filter(
            pk=company_id, range_protocol_required=True,
        ).exists():
            raise ValidationError({"customer": "An authorized commercial workspace is required."})
    if not authorized_customers(user, company_id=company_id).filter(pk=customer.pk).exists():
        raise ValidationError({"customer": "Customer is inactive or outside your authorized company/groups."})
    if customer.source == "TALLY":
        if not customer.tally_ledger_id or customer.tally_ledger.company_id != customer.company_id:
            raise ValidationError({"customer": "Invalid Tally customer identity."})
        if customer.import_status == "REVIEW":
            raise ValidationError({"customer": "Customer requires reconciliation after a group change."})


@transaction.atomic
def publish_customers(run, *, ledger_ids=None, prior_fields=None):
    """Only called after finalization; never match legacy identities by name."""
    from apps.sync.events import batch_customer_publication_changes
    from .operating_scope import require_operational_connection
    with commercial_operation(run.company_id) as context:
        require_operational_connection(run.connection)
        if run.workspace_revision != context.provenance:
            raise ValidationError("This sync run belongs to a previous workspace revision.")
        with batch_customer_publication_changes(run.company_id, run.connection.dataset_id):
            return _publish_customers(run, ledger_ids=ledger_ids, prior_fields=prior_fields)


def _publish_customers(run, *, ledger_ids=None, prior_fields=None):
    connection = run.connection
    if connection.company_id != run.company_id or run.snapshot.company_id != run.company_id:
        raise ValidationError("Invalid sync ownership.")
    groups = {g.pk: g for g in TallyLedgerGroup.objects.filter(
        company_id=run.company_id, connection=connection)}
    assignments = list(TallyAgentGroupAssignment.objects.filter(company_id=run.company_id,
        group__company_id=run.company_id, group__connection=connection,
        agent__user__brand_id=run.company_id).select_related("agent__user"))
    if ledger_ids is None:
        seen = set(run.snapshot.customer_outstandings.values_list("ledger_id", flat=True))
        # All records missing from a complete snapshot are retained for explicit review.
        Customer.objects.filter(company_id=run.company_id, tally_ledger__connection=connection).filter(
            Q(source="TALLY") | Q(tally_synced_at__isnull=False),
        ).exclude(tally_ledger_id__in=seen).update(import_status="MISSING")
    else:
        seen = set(ledger_ids)
    customers = {row.tally_ledger_id: row for row in Customer.objects.select_for_update()
                 .filter(tally_ledger_id__in=seen).order_by("pk")}
    group_assignments = {}
    reciprocal = []
    for ledger in TallyLedger.objects.filter(company_id=run.company_id,
            connection=connection, pk__in=seen).select_related("parent_group").annotate(
                possible_prior_create=Exists(_uncertain_outbound_candidates(run)),
            ):
        customer = customers.get(ledger.pk)
        if customer is not None and (customer.company_id != run.company_id or customer.dataset_id != connection.dataset_id
                                     or (connection.dataset_id and ledger.customer_id not in (None, customer.pk))):
            raise ValidationError("Invalid published customer ownership.")
        if customer is not None:
            customer._sync_before_publication = (customer.agent_id, customer.company_id, customer.name)
        parent = ledger.parent_group_id
        if parent not in group_assignments:
            parents = ancestry(groups.get(parent), groups)
            group_assignments[parent] = (parents, assigned_agents(parents, assignments))
        parents, owners = group_assignments[parent]
        if customer is not None and customer.source == "LEGACY":
            if ledger.customer_id != customer.pk or customer.tally_synced_at is None:
                raise ValidationError("The StockFlow customer association is not verified.")
            customer.tally_ancestry = parents
            customer.import_status = "ACTIVE" if ledger.is_customer and not ledger_accounting_conflicts(customer, ledger) else "REVIEW"
            customer.save(update_fields=["tally_ancestry", "import_status"])
            continue
        if not ledger.is_customer:
            if customer:
                customer.import_status = "REVIEW"
                customer.save(update_fields=["import_status"])
            continue
        if customer is None:
            if (connection.dataset_id and ledger.customer_id) or ledger.possible_prior_create:
                continue
            from apps.business.subscriptions import require_capacity
            require_capacity(run.company_id, "customers", dataset_id=connection.dataset_id)
            customer = Customer(
                company_id=run.company_id, dataset_id=connection.dataset_id, source="TALLY", tally_ledger=ledger,
            )
            if connection.dataset_id is None:
                customer.contact = (ledger.mobile or ledger.phone)[:20]
                customer.email = ledger.email
        customer.name = ledger.name
        customer.gst = ledger.gstin
        customer.address = ledger.address
        customer.tally_ancestry = parents
        if prior_fields and (prior := prior_fields.get(ledger.pk)):
            if customer.contact in ("", prior["contact"]):
                customer.contact = (ledger.mobile or ledger.phone)[:20]
            if customer.email in ("", prior["email"]):
                customer.email = ledger.email
            if "gst_registration_type" in prior and customer.gst_registration_type == gst.normalize_gst_registration_type(
                prior["gst_registration_type"],
            ):
                customer.gst_registration_type = ""
            if "state" in prior and customer.state == prior["state"]:
                prior_state_code = gst.STATE_NAMES.get(customer.state, "")
                if (customer.place_of_supply in ("", customer.state)
                        and customer.place_of_supply_code in ("", prior_state_code)):
                    customer.place_of_supply = customer.place_of_supply_code = ""
                customer.state = customer.state_code = ""
        _propagate_customer_fields_from_ledger(customer, ledger)
        # Conflicting inherited assignments require explicit Admin resolution.
        customer.agent_id = next(iter(owners)) if len(owners) == 1 else None
        customer.import_status = "ACTIVE" if len(owners) <= 1 else "REVIEW"
        customer.tally_synced_at = run.completed_at
        customer.save()
        # Keep verified legacy identity links; provision an operational link only
        # when there is no existing mapping. No historical FKs are redirected.
        if ledger.customer_id is None:
            ledger.customer = customer
            if ledger_ids is None:
                ledger.save(update_fields=["customer", "updated_at"])
            else:
                ledger.updated_at = run.completed_at
                reciprocal.append(ledger)
    if reciprocal:
        TallyLedger.objects.bulk_update(reciprocal, ("customer", "updated_at"), batch_size=300)


def _uncertain_outbound_candidates(run):
    from .models import TallyLedgerSyncJob
    from .services import UNRESOLVED_LEDGER_ATTEMPT

    identity = Q(customer_name__iexact=OuterRef("name")) | (Q(gstin__iexact=OuterRef("gstin")) & ~Q(gstin=""))
    return TallyLedgerSyncJob.objects.filter(UNRESOLVED_LEDGER_ATTEMPT,
        company_id=run.company_id, connection_id=run.connection_id, operation="CREATE",
    ).filter(identity)


@transaction.atomic
def refresh_assignments(company_id):
    Brand.objects.select_for_update().get(pk=company_id)
    from .operating_scope import operational_connections
    connections = operational_connections(company_id)
    assignments = list(TallyAgentGroupAssignment.objects.filter(
        company_id=company_id, group__company_id=company_id,
        group__connection__in=connections, agent__user__brand_id=company_id,
    ).select_related("agent__user", "group"))
    for customer in operating_context(company_id).scope(company_customers(company_id)).filter(
        source="TALLY", tally_ledger__connection__in=connections,
    ).select_related("tally_ledger"):
        owners = assigned_agents(customer.tally_ancestry, (
            assignment for assignment in assignments
            if assignment.group.connection_id == customer.tally_ledger.connection_id
        ))
        agent_id = next(iter(owners)) if len(owners) == 1 else None
        if customer.agent_id != agent_id:
            customer.agent_id = agent_id
            customer.save(update_fields=["agent"])


def assignment_conflicts(company_id, group, agent, include_nested, replacing=None):
    groups = {g.pk: g for g in TallyLedgerGroup.objects.filter(
        company_id=company_id, connection_id=group.connection_id)}
    proposed = {g.pk for g in groups.values() if g.pk == group.pk or
        (include_nested and group.pk in ancestry(g, groups))}
    conflicts = []
    for a in TallyAgentGroupAssignment.objects.filter(company_id=company_id,
            group__connection_id=group.connection_id).select_related("group"):
        if a.pk == replacing or a.agent_id == agent.pk:
            continue
        covered = {g.pk for g in groups.values() if g.pk == a.group_id or
            (a.include_nested and a.group_id in ancestry(g, groups))}
        if proposed & covered:
            conflicts.append({"assignment": a.pk, "agent": a.agent_id, "group": a.group_id})
    return conflicts


def preview_migration(company_id, connection):
    if connection.dataset_id is not None:
        raise ValidationError("The legacy customer transition only supports unattributed connections.")
    legacy = list(company_customers(company_id).filter(
        source="LEGACY", is_active=True, dataset__isnull=True,
    ).order_by("pk"))
    ledgers = list(TallyLedger.objects.filter(company_id=company_id, connection=connection,
        customer_id__in=[c.pk for c in legacy]).select_related("customer"))
    by_customer = {}
    for ledger in ledgers:
        by_customer.setdefault(ledger.customer_id, []).append(ledger)
    legacy_gst = {}
    ledger_gst = {}
    for customer in legacy:
        gst = customer.gst.strip().upper()
        if gst:
            legacy_gst[gst] = legacy_gst.get(gst, 0) + 1
    for gst in TallyLedger.objects.filter(company_id=company_id, connection=connection,
            is_customer=True).values_list("gstin", flat=True):
        gst = gst.strip().upper()
        if gst:
            ledger_gst[gst] = ledger_gst.get(gst, 0) + 1
    rows = []
    for customer in legacy:
        matches = by_customer.get(customer.pk, [])
        replacement = None
        reason = "No verified Tally replacement"
        if len(matches) == 1:
            ledger = matches[0]
            replacement = Customer.objects.filter(tally_ledger=ledger, source="TALLY",
                company_id=company_id, is_active=True, import_status="ACTIVE").first()
            verified = ledger.mapping_method == "MANUAL" or (
                ledger.mapping_method == "GSTIN_AUTO" and ledger.gstin and
                ledger.gstin.strip().upper() == customer.gst.strip().upper())
            if replacement and replacement.tally_synced_at and verified:
                reason = "Ready"
        elif len(matches) > 1:
            reason = "Conflicting ledger identities"
        gst = customer.gst.strip().upper()
        if reason != "Ready" and gst and (legacy_gst.get(gst, 0) > 1 or ledger_gst.get(gst, 0) > 1):
            reason = "Conflicting ledger identities"
        rows.append({"id": customer.pk, "name": customer.name, "agent": customer.agent_id,
            "replacement": replacement.pk if replacement else None, "ready": reason == "Ready", "reason": reason,
            "state": [customer.is_active, customer.deactivated_at.isoformat() if customer.deactivated_at else None,
                      customer.deleted_reason, customer.agent_id]})
    from apps.orders.models import Order
    ready_ids = [r["id"] for r in rows if r["ready"]]
    payload = {"connection": connection.pk, "company": company_id, "rows": rows,
        "legacy_customers_to_deactivate": len(ready_ids),
        "already_linked": len(by_customer),
        "historical_orders_affected": Order.objects.filter(customer_id__in=ready_ids).count(),
        "existing_agent_assignments": sum(r["agent"] is not None for r in rows),
        "identity_conflicts": sum(r["reason"] == "Conflicting ledger identities" for r in rows),
        "cannot_safely_transition": len(rows) - len(ready_ids),
        "imported_customers": Customer.objects.filter(company_id=company_id, source="TALLY",
            tally_ledger__connection=connection).count(),
        "replacement_states": list(Customer.objects.filter(pk__in=[r["replacement"] for r in rows if r["replacement"]])
            .order_by("pk").values("pk", "is_active", "import_status", "tally_synced_at", "agent_id"))}
    # Canonical fingerprint binds confirmation to identities, assignments and sync.
    from .services import canonical_hash
    payload["fingerprint"] = canonical_hash(payload)
    return payload


@transaction.atomic
def execute_migration(company_id, connection, actor, token):
    Brand.objects.select_for_update().get(pk=company_id)
    try:
        signed = signing.loads(token, salt="tally-customer-migration", max_age=3600)
    except signing.BadSignature:
        raise ValidationError("Migration preview expired or invalid. Preview again.")
    if signed["company"] != company_id or signed["connection"] != connection.pk:
        raise ValidationError("Preview belongs to another company or connection.")
    existing = TallyManagementAudit.objects.filter(company_id=company_id,
        action="CUSTOMER_MIGRATED", details__operation=signed["operation"]).first()
    if existing:
        return existing
    # FOR UPDATE cannot lock company_customers' nullable company/agent joins; lock base rows by pk.
    locked_ids = list(company_customers(company_id).values_list("pk", flat=True))
    list(Customer.objects.filter(pk__in=locked_ids).order_by("pk").select_for_update())
    preview = preview_migration(company_id, connection)
    if preview["fingerprint"] != signed["fingerprint"]:
        raise ValidationError("Customer data changed. Review a fresh preview.")
    now = timezone.now()
    changed = []
    for row in preview["rows"]:
        if not row["ready"]:
            continue
        customer = Customer.objects.get(pk=row["id"])
        reason = "Verified Tally replacement: %s" % row["replacement"]
        customer.is_active = False
        customer.deactivated_at = now
        customer.deleted_reason = reason
        customer.save(update_fields=["is_active", "deactivated_at", "deleted_reason"])
        changed.append({"id": customer.pk, "before": row["state"],
            "after": [False, now.isoformat(), reason, customer.agent_id]})
    return TallyManagementAudit.objects.create(company_id=company_id, connection=connection,
        actor=actor, action="CUSTOMER_MIGRATED", details={"fingerprint": signed["fingerprint"], "operation": signed["operation"], "changes": changed})


@transaction.atomic
def rollback_migration(company_id, audit, actor):
    Brand.objects.select_for_update().get(pk=company_id)
    audit.refresh_from_db()
    if audit.details.get("rolled_back"):
        return audit
    restored, skipped = [], []
    for change in audit.details.get("changes", []):
        customer = Customer.objects.select_for_update().filter(pk=change["id"], source="LEGACY",
            dataset__isnull=True, pk__in=company_customers(company_id).values("pk")).first()
        if customer is None:
            skipped.append(change["id"])
            continue
        state = [customer.is_active, customer.deactivated_at.isoformat() if customer.deactivated_at else None,
                 customer.deleted_reason, customer.agent_id]
        if state != change["after"]:
            skipped.append(customer.pk)
            continue
        from django.utils.dateparse import parse_datetime
        customer.is_active, stamp, customer.deleted_reason, _ = change["before"]
        customer.deactivated_at = parse_datetime(stamp) if stamp else None
        customer.save(update_fields=["is_active", "deactivated_at", "deleted_reason"])
        restored.append(customer.pk)
    audit.details.update(rolled_back=True, restored=restored, skipped=skipped)
    audit.save(update_fields=["details"])
    TallyManagementAudit.objects.create(company_id=company_id, connection=audit.connection,
        actor=actor, action="CUSTOMER_ROLLED_BACK", details={"migration": audit.pk, "restored": restored, "skipped": skipped})
    return audit
