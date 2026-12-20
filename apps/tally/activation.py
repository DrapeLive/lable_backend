"""Atomic activation of an explicitly prepared synthetic managed workspace."""

from uuid import UUID

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.business.datasets import operating_context
from apps.business.historical_ownership import ARCHIVABLE_ORDER_FINDINGS, _manifest_in_snapshot, canonical_digest
from apps.business.models import Brand, CommercialDataset
from apps.customers.models import Customer
from apps.items.models import Item
from apps.orders.models import Order

from .company_lifecycle import (
    PREPARED, RETIRED, _closed_source, _current_proof, _grant, _locked_admin, _open_grant, _outcome, _record,
)
from .company_observations import verified_observation
from .connection_lifecycle import eligible_technical_rows, guid, matches_identifier
from .customer_workflow import ancestry, assigned_agents
from .dataset_identity import bind_verified_connection
from .models import (
    TallyAgent, TallyAgentGroupAssignment, TallyCompanyConnection, TallyLedger, TallyLedgerGroup,
    TallyManagementAudit, TallyOutstandingSnapshot, TallyStockDeductionAuthorization, TallyStockMasterConfiguration,
)
from .operating_scope import operational_connections
from .services import accounting_config_readiness, group_party_types
from .switching_readiness import _switch_work


ACTIVATED = "LIFECYCLE_ACTIVATED"
RECOVERY_PAUSED = "LIFECYCLE_RECOVERY_PAUSED"


def _masters(projection, challenge_id):
    """Validate one complete mock capture pinned to the approved observation."""
    if (not isinstance(projection, dict) or set(projection) != {"complete", "challenge_id", "groups", "ledgers"}
            or projection["complete"] is not True or projection["challenge_id"] != challenge_id):
        raise ValidationError("A complete synthetic master capture for the exact challenge is required.")
    masters = []
    for kind, relation in (("groups", "parent_guid"), ("ledgers", "group_guid")):
        if not isinstance(projection[kind], list):
            raise ValidationError("Master capture rows must be lists.")
        rows = {}
        for row in projection[kind]:
            expected = {"guid", "name", relation} | ({"is_customer"} if kind == "ledgers" else set())
            if not isinstance(row, dict) or set(row) != expected:
                raise ValidationError("Invalid synthetic master fields.")
            key, other = guid(row["guid"]), guid(row[relation])
            if (not key or key in rows or (row[relation] is not None and not other)
                    or not isinstance(row["name"], str) or not 0 < len(row["name"].strip()) <= 255
                    or (kind == "ledgers" and type(row["is_customer"]) is not bool)):
                raise ValidationError("Missing or ambiguous stable master identity.")
            rows[key] = {**row, relation: other}
        masters.append(rows)
    groups, ledgers = masters
    for key in groups:
        visited = set()
        while key is not None:
            if key in visited or key not in groups:
                raise ValidationError("Invalid or cyclic ledger group hierarchy.")
            visited.add(key)
            key = groups[key]["parent_guid"]
    if any(row["group_guid"] not in groups for row in ledgers.values()):
        raise ValidationError("A ledger is missing its verified group.")
    return groups, ledgers


def _indexed(rows):
    result = {}
    for row in rows:
        key = guid(row.external_id)
        if not key or key in result:
            raise ValidationError("Missing or ambiguous stable master identity.")
        result[key] = row
    return result


def _destination(brand, *, preparation_id, retirement_id, revision, dataset_id, purpose, projection):
    retirement = _closed_source(brand, retirement_id, revision)
    if not brand.first_managed_at or CommercialDataset.objects.filter(brand=brand, status="ACTIVE").exists():
        raise ValidationError("The managed workspace must be explicitly closed.")
    prepared = _outcome(brand, preparation_id, PREPARED)
    if (prepared is None or prepared.connection_id != retirement.connection_id
            or prepared.details["retirement_operation_id"] != str(retirement_id)
            or prepared.details["workspace_revision"] != revision
            or prepared.details["destination_dataset_id"] != dataset_id):
        raise ValidationError("The exact destination preparation is required.")
    dataset = CommercialDataset.objects.select_for_update().filter(brand=brand, pk=dataset_id).first()
    expected_status = "ARCHIVED" if purpose == "RESTORE" else "PREPARING"
    if dataset is None or dataset.status != expected_status or prepared.details["outcome"] != expected_status:
        raise ValidationError("The approved destination lifecycle state changed.")
    before = _manifest_in_snapshot(brand.pk)
    scoped = {(r["model"], r["id"]) for r in before["records"] if r["existing_dataset_id"] == dataset.pk}
    findings = {category: [item for item in before["readiness"][category]
                           if item["record"] is None or tuple(item["record"]) in scoped]
                for category in ("attribution", "company_switch")}
    switch_findings = findings["company_switch"]
    if purpose == "RESTORE":
        last_retirement = TallyManagementAudit.objects.filter(company=brand, action=RETIRED,
            details__source_dataset_id=dataset.pk).order_by("-pk").first()
        if last_retirement and last_retirement.details.get("archive_open_orders") is True:
            retained = set(last_retirement.details.get("retained_open_order_ids", []))
            split_parents = set(Order.objects.filter(dataset=dataset, pk__in=retained, split_from__isnull=False)
                                .values_list("split_from_id", flat=True))
            switch_findings = [row for row in switch_findings if not (
                row["code"] in ARCHIVABLE_ORDER_FINDINGS and row["record"] and (
                    row["record"][1] in retained or (
                        row["code"] == "PARTIALLY_DISPATCHED_ORDER" and row["record"][1] in split_parents
                    )
                )
            )]
    blockers, _ = _switch_work(switch_findings, dataset.mode)
    if (findings["attribution"] or blockers
            or Customer.objects.filter(dataset=dataset, source="TALLY", import_status="REVIEW").exists()):
        raise ValidationError("The destination has unresolved historical ownership or accounting work.")
    readiness = {"master_digest": canonical_digest(projection), "destination_digest": before["manifest_digest"]}
    if dataset.mode == "STANDALONE":
        if (prepared.details["destination_mode"] != "STANDALONE" or projection is not None
                or (purpose == "RESTORE" and prepared.details.get("standalone_dataset_id") != dataset.pk)
                or _invalid_operational_customers(dataset.pk, brand, None)):
            raise ValidationError("Standalone activation requires the exact prepared destination and local records.")
        return dataset, None, None, None, {}, readiness, before["preservation"]

    technicals = list(eligible_technical_rows(TallyCompanyConnection.objects.select_for_update().filter(
        company=brand,
    )).order_by("pk"))
    target_id = prepared.details["destination_connection_id"]
    company_guid = dataset.verified_tally_company_guid
    matches = [row for row in technicals if row.dataset_id == dataset.pk or matches_identifier(row, str(company_guid))]
    if len(matches) != 1 or matches[0].pk != target_id:
        raise ValidationError("The destination connection is missing or ambiguous.")
    technical = matches[0]
    connector = TallyAgent.objects.select_for_update().filter(
        connection=technical, is_preparation_only=True, is_active=True, revoked_at__isnull=True,
    ).first()
    if (not connector or not connector.token_hash
            or technical.dataset_id != (None if purpose == "RESTORE" else dataset.pk)):
        raise ValidationError("The exact restricted preparation credential and binding are required.")
    challenge_id = prepared.details["challenge_id"]
    proof_result, proof = _current_proof(brand, challenge_id, technical, connector, revision)
    if (proof_result.get("dataset_id") != dataset.pk or proof.observed_guid != company_guid
            or prepared.details["expected_guid"] != str(company_guid)):
        raise ValidationError("Verified identity does not match the authorized destination.")
    groups, ledgers = _masters(projection, challenge_id)
    staged_groups = _indexed(TallyLedgerGroup.objects.select_for_update().filter(connection=technical))
    staged_ledgers = _indexed(TallyLedger.objects.select_for_update().filter(connection=technical))
    for key, row in staged_groups.items():
        item = groups.get(key)
        if (row.company_id != brand.pk or item is None or row.name != item["name"]
                or row.parent_id != getattr(staged_groups.get(item["parent_guid"]), "pk", None)):
            raise ValidationError("The staged ledger groups conflict with the approved master capture.")
    for key, row in staged_ledgers.items():
        item = ledgers.get(key)
        if (row.company_id != brand.pk or item is None or row.name != item["name"] or row.is_customer != item["is_customer"]
                or row.parent_group_id != getattr(staged_groups.get(item["group_guid"]), "pk", None)):
            raise ValidationError("The staged ledgers conflict with the approved master capture.")
    previous = None
    assignments = {}
    if purpose == "RESTORE":
        previous = TallyCompanyConnection.objects.select_for_update().filter(
            company=brand, dataset=dataset, retired_at__isnull=False, dataset_observed_guid=company_guid,
        ).order_by("-retired_at", "-pk").first()
        if previous is None:
            raise ValidationError("The original retired technical history is missing.")
        prior_groups = {row.pk: row for row in TallyLedgerGroup.objects.select_for_update().filter(connection=previous)}
        for entry in TallyAgentGroupAssignment.objects.select_for_update(of=("self",)).filter(
            group__connection=previous,
        ).select_related("group", "agent__user"):
            group = entry.group
            key = guid(group.external_id)
            old_path = ancestry(group, prior_groups)
            current_path = []
            cursor = key
            while cursor in groups:
                current_path.append(cursor)
                cursor = groups[cursor]["parent_guid"]
            if (entry.company_id != brand.pk or entry.agent.user.brand_id != brand.pk
                    or not entry.agent.is_active or not entry.agent.user.is_active or not current_path
                    or [guid(prior_groups[pk].external_id) for pk in old_path] != current_path or key in assignments):
                raise ValidationError("Historical group assignment requires explicit identity or hierarchy review.")
            assignments[key] = (entry.agent_id, entry.include_nested)
    for entry in TallyAgentGroupAssignment.objects.select_for_update(of=("self",)).filter(
        group__connection=technical,
    ).select_related("group", "agent__user"):
        key = guid(entry.group.external_id)
        owner = (entry.agent_id, entry.include_nested)
        if (entry.company_id != brand.pk or entry.agent.user.brand_id != brand.pk
                or not entry.agent.is_active or not entry.agent.user.is_active or key not in groups
                or (key in assignments and assignments[key] != owner)):
            raise ValidationError("Conflicting or foreign destination group assignment.")
        assignments[key] = owner
    customers = {}
    for customer in Customer.objects.select_for_update(of=("self",)).filter(dataset=dataset).select_related("tally_ledger"):
        ledger = customer.tally_ledger
        if ledger is None and customer.source != "TALLY":
            continue
        key = guid(ledger.external_id) if ledger else None
        if (customer.company_id != brand.pk or not key or key in customers or key not in ledgers
                or not ledgers[key]["is_customer"] or ledger.company_id != brand.pk
                or ledger.connection_id != (previous.pk if previous else technical.pk)
                or ledger.customer_id not in (None, customer.pk)):
            raise ValidationError("A retained customer is missing an unambiguous current ledger identity.")
        customers[key] = customer
    if previous:
        old_ledgers = list(TallyLedger.objects.filter(connection=previous, is_customer=True).values_list("external_id", flat=True))
        if any(sum(guid(value) == key for value in old_ledgers) != 1 for key in customers):
            raise ValidationError("The previous customer ledger identity is ambiguous.")
    for key, ledger in staged_ledgers.items():
        if ledger.customer_id and ledger.customer_id != getattr(customers.get(key), "pk", None):
            raise ValidationError("A staged ledger is linked to another customer.")
    if TallyOutstandingSnapshot.objects.filter(connection=technical).exclude(
        company=brand, sync_run__connection=technical, sync_run__company=brand,
    ).exists():
        raise ValidationError("Destination outstanding snapshots have invalid accounting ownership.")
    config = technical.accounting_config
    if (technical.auto_invoice_sync_enabled or config.get("tally_stock_deduction_allowed")
            or config.get("optional_voucher_enabled") or TallyStockDeductionAuthorization.objects.filter(connection=technical).exists()):
        raise ValidationError("The destination must preserve outbound and stock deduction holds.")
    mapping = TallyStockMasterConfiguration.objects.filter(
        company=brand, connection=technical, is_active=True, mapping_status="VERIFIED",
        verified_stock_master__company=brand, verified_stock_master__connection=technical,
    )
    mapped_charts = set(mapping.filter(item__isnull=True).values_list("category", flat=True))
    missing_categories = sorted(
        name for chart_id, name in Item.objects.filter(brand=brand, item_type_id__isnull=False)
        .order_by().values_list("item_type_id", "item_type__name").distinct()
        if f"size-chart:{chart_id}" not in mapped_charts
    )
    readiness.update({
        "challenge_id": challenge_id, "evidence_id": proof.pk, "verified_guid": str(company_guid),
        "connector_id": str(connector.identifier), "credential_fingerprint": proof.challenge.credential_fingerprint,
        "connection_id": technical.pk, "previous_connection_id": previous.pk if previous else None,
        "missing_category_mappings": missing_categories,
        "invoice_findings": [i["code"] for i in accounting_config_readiness(technical, config)["issues"]],
        "assignment_count": len(assignments),
        "accounting_readiness_digest": canonical_digest({
            "config": config,
            "verified_mappings": list(mapping.order_by("pk").values(
                "pk", "item_id", "category", "verified_stock_master_id", "verified_tally_identity", "updated_at",
            )),
            "assignments": sorted((str(key), owner) for key, owner in assignments.items()),
        }),
    })
    plan = {"groups": groups, "ledgers": ledgers, "customers": customers, "assignments": assignments}
    return dataset, technical, connector, proof, plan, readiness, before["preservation"]


@transaction.atomic
def destination_readiness(*, actor_id, brand_id, preparation_id, retirement_id, revision, dataset_id, purpose, projection=None):
    if purpose not in {"ACTIVATE", "RESTORE"}:
        raise ValidationError("An explicit activation or restoration purpose is required.")
    brand, _ = _locked_admin(brand_id, actor_id)
    *_, readiness, _ = _destination(
        brand, preparation_id=preparation_id, retirement_id=retirement_id, revision=revision,
        dataset_id=dataset_id, purpose=purpose, projection=projection,
    )
    return {key: value for key, value in readiness.items() if key != "credential_fingerprint"}


@transaction.atomic
def authorize_activation(*, actor_id, brand_id, preparation_id, retirement_id, revision, dataset_id, purpose, projection=None):
    if purpose not in {"ACTIVATE", "RESTORE"}:
        raise ValidationError("An explicit activation or restoration purpose is required.")
    brand, actor = _locked_admin(brand_id, actor_id)
    scope = dict(preparation_id=str(preparation_id), retirement_id=str(retirement_id), revision=revision,
                 dataset_id=dataset_id, purpose=purpose)
    *_, readiness, _ = _destination(brand, **scope, projection=projection)
    scope.pop("purpose")
    return _grant(purpose, brand, actor, **scope, readiness_fingerprint=canonical_digest(readiness),
                  destination_connection_id=readiness.get("connection_id"), challenge_id=readiness.get("challenge_id"),
                  verified_guid=readiness.get("verified_guid"), connector_id=readiness.get("connector_id"),
                  evidence_id=readiness.get("evidence_id"))


def _publish_mock(brand, actor, dataset, technical, plan, grant):
    groups = _indexed(TallyLedgerGroup.objects.filter(connection=technical))
    for key, row in plan["groups"].items():
        if key not in groups:
            groups[key] = TallyLedgerGroup.objects.create(
                company=brand, connection=technical, external_id=str(key), name=row["name"], path=row["name"],
            )
    for key, row in plan["groups"].items():
        group = groups[key]
        parent = groups.get(row["parent_guid"])
        if group.parent_id != getattr(parent, "pk", None):
            group.parent = parent
            group.parent_external_id = parent.external_id if parent else ""
            group.save(update_fields=["parent", "parent_external_id"])
    for key, (agent_id, nesting) in plan["assignments"].items():
        TallyAgentGroupAssignment.objects.get_or_create(
            company=brand, group=groups[key], agent_id=agent_id, defaults={"include_nested": nesting},
        )
    assignments = list(TallyAgentGroupAssignment.objects.filter(group__connection=technical).select_related("agent__user"))
    classifications = group_party_types(brand.pk, technical.pk)
    by_id = {row.pk: row for row in groups.values()}
    existing = _indexed(TallyLedger.objects.filter(connection=technical))
    continuity = []
    for key, row in plan["ledgers"].items():
        group = groups[row["group_guid"]]
        if row["is_customer"] != (classifications.get(group.external_id) == "CUSTOMER"):
            raise ValidationError("Ledger group classification does not support the approved customer projection.")
        ledger = existing.get(key)
        if ledger is None:
            ledger = TallyLedger.objects.create(
                company=brand, connection=technical, external_id=str(key), name=row["name"],
                parent_group=group, group_path=group.path, is_customer=row["is_customer"],
                party_type=classifications.get(group.external_id, "OTHER"),
            )
        if not ledger.is_customer:
            continue
        group_ids = ancestry(group, by_id)
        owners = assigned_agents(group_ids, assignments)
        if len(owners) > 1:
            raise ValidationError("Customer would inherit conflicting agent assignments.")
        customer = plan["customers"].get(key)
        old_id = customer.tally_ledger_id if customer else None
        if customer is None:
            customer = Customer.objects.create(
                company=brand, dataset=dataset, source="TALLY", tally_ledger=ledger, name=ledger.name,
                import_status="ACTIVE", tally_synced_at=timezone.now(), tally_ancestry=group_ids,
                agent_id=next(iter(owners), None),
            )
        ledger.customer_id = customer.pk
        ledger.save(update_fields=["customer"])
        decision = {"customer_id": customer.pk, "previous_ledger_id": old_id, "operational_ledger_id": ledger.pk}
        if old_id is not None and old_id != ledger.pk:
            TallyManagementAudit.objects.create(
                company=brand, actor=actor, connection=technical, action="LIFECYCLE_CONTINUITY_AUTH",
                details={**decision, "purpose": grant["purpose"], "dataset_id": dataset.pk,
                         "operation_id": grant["operation_id"], "revision": grant["revision"]},
            )
        Customer.objects.filter(pk=customer.pk).update(
            tally_ledger=ledger, tally_ancestry=group_ids,
            agent_id=next(iter(owners), None) if customer.source == "TALLY" else customer.agent_id,
        )
        continuity.append(decision)
    return continuity


def _invalid_operational_customers(dataset_id, brand, technical_id):
    linked = Customer.objects.filter(dataset_id=dataset_id).filter(
        Q(source="TALLY") | Q(tally_ledger__isnull=False),
    )
    if technical_id is None:
        return linked.exists()
    return linked.exclude(
        company=brand, tally_ledger__connection_id=technical_id,
        tally_ledger__customer_id=F("pk"), tally_ledger__is_customer=True,
    ).exists()


@transaction.atomic
def activate_destination(*, authorization, actor_id, purpose, projection=None):
    if purpose not in {"ACTIVATE", "RESTORE"}:
        raise ValidationError("An explicit activation or restoration purpose is required.")
    grant, brand, actor = _open_grant(authorization, actor_id, purpose)
    prior = _outcome(brand, grant["operation_id"], ACTIVATED)
    if prior:
        if prior.details["master_digest"] != canonical_digest(projection):
            raise ValidationError("Replay does not match the approved master capture.")
        return prior.details
    scope = {key: grant[key] for key in ("preparation_id", "retirement_id", "revision", "dataset_id", "purpose")}
    dataset, technical, connector, proof, plan, readiness, before = _destination(brand, **scope, projection=projection)
    if canonical_digest(readiness) != grant["readiness_fingerprint"]:
        raise ValidationError("The authorized destination readiness is stale.")
    continuity = []
    if technical:
        if purpose == "RESTORE":
            CommercialDataset.objects.filter(pk=dataset.pk).update(status="PREPARING")
            technical = bind_verified_connection(
                tenant=brand, connection_id=technical.pk, dataset_id=dataset.pk,
                observation=verified_observation(company=brand, connection_id=technical.pk, challenge_id=proof.challenge_id),
            )
        continuity = _publish_mock(brand, actor, dataset, technical, plan, grant)
        # Existing admin enrollment issues a new one-time secret after commit.
        connector.is_preparation_only = False
        connector.token_hash = connector.token_prefix = connector.registration_key_hash = ""
        connector.save(update_fields=["is_preparation_only", "token_hash", "token_prefix", "registration_key_hash"])
    CommercialDataset.objects.filter(pk=dataset.pk).update(status="ACTIVE", activated_at=timezone.now(), archived_at=None)
    context = operating_context(brand.pk)
    candidates = list(operational_connections(brand.pk, context=context).values_list("pk", flat=True))
    after = _manifest_in_snapshot(brand.pk)["preservation"]
    if (context.dataset_id != dataset.pk or context.revision != grant["revision"] + 1
            or candidates != ([technical.pk] if technical else [])
            or _invalid_operational_customers(dataset.pk, brand, technical.pk if technical else None)
            or before["invoice_snapshots"] != after["invoice_snapshots"]
            or before["job_states"] != after["job_states"]
            or before["permanent_inventory_and_assignments_sha256"] != after["permanent_inventory_and_assignments_sha256"]
            or any(not set(ids).issubset(after["root_ids"][label]) for label, ids in before["root_ids"].items())):
        raise ValidationError("Activation failed workspace or preservation verification.")
    return _record(
        brand, actor, technical, ACTIVATED, grant, outcome="ACTIVE", workspace_revision=context.revision,
        master_digest=readiness["master_digest"],
        previous_connection_id=readiness.get("previous_connection_id"), continuity=continuity,
        assignment_count=readiness.get("assignment_count", 0), mapping_disposition="REVALIDATION_REQUIRED",
        missing_category_mappings=readiness.get("missing_category_mappings", []),
        invoice_findings=readiness.get("invoice_findings", []),
        credential_disposition="ADMIN_REGISTRATION_REQUIRED" if technical else "STANDALONE",
    )


def _current_activation(brand, operation_id):
    audit = _outcome(brand, operation_id, ACTIVATED)
    context = operating_context(brand.pk)
    if audit is None or context.revision != audit.details["workspace_revision"]:
        raise ValidationError("The activation does not own the current workspace revision.")
    return audit, context


@transaction.atomic
def verify_activation(*, actor_id, brand_id, operation_id):
    brand, _ = _locked_admin(brand_id, actor_id)
    audit, context = _current_activation(brand, operation_id)
    candidates = list(operational_connections(brand_id, context=context).values_list("pk", flat=True))
    return {
        "workspace_revision": context.revision,
        "dataset_matches": context.dataset_id == audit.details["dataset_id"],
        "connection_matches": candidates == ([audit.connection_id] if audit.connection_id else []),
        "customer_links_match": not _invalid_operational_customers(audit.details["dataset_id"], brand, audit.connection_id),
    }


@transaction.atomic
def authorize_activation_recovery(*, actor_id, brand_id, operation_id, reason):
    brand, actor = _locked_admin(brand_id, actor_id)
    audit, context = _current_activation(brand, operation_id)
    if not reason.strip() or brand.commercial_pause_id is not None:
        raise ValidationError("A recovery reason and an unpaused activated workspace are required.")
    return _grant("RECOVERY", brand, actor, activation_operation_id=str(operation_id),
                  dataset_id=audit.details["dataset_id"], revision=context.revision, reason=reason.strip())


@transaction.atomic
def pause_activation_recovery(*, authorization, actor_id):
    grant, brand, actor = _open_grant(authorization, actor_id, "RECOVERY")
    prior = _outcome(brand, grant["operation_id"], RECOVERY_PAUSED)
    if prior:
        return prior.details
    audit, context = _current_activation(brand, grant["activation_operation_id"])
    if (context.revision != grant["revision"] or context.dataset_id != grant["dataset_id"]
            or brand.commercial_pause_id is not None):
        raise ValidationError("The activated recovery workspace changed.")
    Brand.objects.filter(pk=brand.pk).update(commercial_pause_id=UUID(grant["operation_id"]))
    return _record(brand, actor, audit.connection, RECOVERY_PAUSED, grant,
                   outcome="RECOVERY_PAUSED", workspace_revision=context.revision)
