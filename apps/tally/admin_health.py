"""Bounded current-workspace diagnostics over existing accounting evidence."""

import json
import re
from collections import Counter, defaultdict
from contextlib import contextmanager
from uuid import UUID

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection as database, transaction
from django.db.models import CharField, Exists, OuterRef, Q, Subquery, Window
from django.db.models.fields.json import KeyTextTransform
from django.db.models.functions import Cast, RowNumber
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.business.commercial_views import check_workspace
from apps.business.datasets import operating_context
from apps.business.historical_ownership import SETTLED_LEDGER_JOB_STATES, canonical_digest, unfinished_invoice_job
from apps.items.models import Item
from apps.orders.models import DispatchInvoice

from . import fleet, scheduling
from .connection_lifecycle import guid, normalized_guid
from .customer_workflow import company_customers, ledger_accounting_conflicts
from .dispatch_readiness import (
    CONNECTOR_EVIDENCE_MESSAGES, _check_accounting, customer_association_ready, dispatch_accounting_readiness,
    dispatch_company_observed_at, dispatch_config_valid, dispatch_connector_evidence, dispatch_evidence_status,
    dispatch_freshness_policy,
)
from .financial_capture import FINANCIAL, OUTSTANDING, financial_lines, financial_snapshots
from .financial_reporting import (
    BALANCE, DIAGNOSTICS, FinancialPagination, financial_attempt, ledger_associations, period_filter, provenance,
)
from .invoice_reconciliation import REVIEW_INSTRUCTIONS, invoice_review_evidence
from .models import (
    TallyGstRate, TallyInvoiceSyncAction, TallyInvoiceSyncJob, TallyLedger, TallyLedgerGroup, TallyLedgerSyncJob,
    TallyStockMaster, TallyStockMasterConfiguration, TallySyncRun, TallyTaxLedgerRule, TallyVoucherVersion,
)
from .operating_scope import accounting, operational_connections
from .permissions import IsTallyAdmin, admin_company
from .services import SyncConflict, first_gst_rate_conflict, voucher_numbering_issue
from .stock_mapping import current_master_run, explicit_mapping_issue, master_observed_at, master_sync_observed_at, seen_in_master_run
from .switching_readiness import current_order_switch_findings, fleet_drain_required
from .voucher_history import HISTORY, published_bill_rows


SAMPLE = 24
FEATURES = {"connector", "accounting", "invoice", "financial", "fleet", "switching"}
ENTITIES = {
    "workspace", "connection", "customer", "item", "invoice", "financial_stream", "installation",
    "master_request", "fleet_pause", "order", "sync_run", "ledger_job", "invoice_job",
}
SEVERITIES = ("blocking", "warning", "info")


def numeric_id(value):
    if not value or len(value) > 19 or not value.isascii() or not value.isdecimal() or not 0 < int(value) < 2**63:
        raise ValidationError("Choose a valid current entity ID.")
    return int(value)


class HealthProjection:
    def __init__(self, company, context, filters, *, verify_detail=False):
        self.company = company
        self.context = context
        self.filters = filters
        self.verify_detail = verify_detail
        self.now = timezone.now()
        self.rows = {}
        self.truncated = set()
        self.connection = None
        self.scheduling = None
        self.freshness = dispatch_freshness_policy(context) or {}
        self.positive = {}
        self.fleet_evaluation = None

    def includes(self, feature, *entities):
        return (self.filters["feature"] in (None, feature)
                and self.filters["entity_type"] in (None, *entities))

    def entity_id(self, kind):
        return self.filters["entity_id"] if self.filters["entity_type"] == kind else None

    def sample(self, query, kind):
        selected = self.entity_id(kind)
        if self.filters.get("entity_ids") is not None:
            query = query.filter(pk__in=self.filters["entity_ids"])
        rows = list(query.filter(pk=selected)[:SAMPLE + 1] if selected else query[:SAMPLE + 1])
        if len(rows) > SAMPLE:
            self.truncated.add(kind)
        return rows[:SAMPLE]

    def emit(self, feature, kind, entity, reason, problem, action, *, destination, effect=None,
             severity=None, operation=None, cycle=None, evidence=None, as_of=None, verification="UNVERIFIED",
             freshness="UNKNOWN", availability=None, period=None, source_instance=None):
        if not self.includes(feature, kind):
            return
        selected = self.entity_id(kind)
        if selected is not None and str(entity) != str(selected):
            return
        identity = {
            "brand_id": self.company.pk, "dataset_id": self.context.dataset_id,
            "connection_id": self.connection.pk if self.connection else None,
            "workspace_revision": self.context.revision, "feature": feature, "entity_type": kind,
            "entity_id": entity, "reason": reason, "operation": operation, "cycle": cycle,
        }
        if period is not None:
            identity["period"] = list(period)
        if source_instance is not None:
            identity["source_instance"] = source_instance
        severity = severity or ("blocking" if effect else "warning")
        if self.filters["severity"] not in (None, severity):
            return
        evidence = {
            "reference": dict(evidence or {}), "as_of": as_of.isoformat() if hasattr(as_of, "isoformat") else as_of,
            "verification": verification, "freshness": freshness,
            "availability": availability or ("VERIFIED" if verification == "VERIFIED" else "UNAVAILABLE"),
        }
        key = canonical_digest(identity)
        # Preserve one identity per source issue even when several validation branches report it.
        return self.rows.setdefault(key, {
            **identity, "id": key, "company_guid": str(self.connection.dataset_observed_guid)
            if self.connection and self.connection.dataset_observed_guid else None,
            "severity": severity, "operational_effect": effect, "problem": problem, "guidance": action,
            "evidence": evidence, "destination": destination,
            "evidence_fingerprint": canonical_digest(json.loads(json.dumps(
                {"evidence": evidence, "severity": severity, "effect": effect}, cls=DjangoJSONEncoder,
            ))),
        })

    def collect(self, *, scoped_connection=None):
        current = self.context
        if not current.available:
            self.emit("switching", "workspace", current.revision, "NO_OPERATIONAL_WORKSPACE",
                      "There is no active commercial workspace.", "Review the current workspace and lifecycle status.",
                      destination="connector", effect="commercial_work")
            return
        if current.paused:
            self.emit("switching", "workspace", current.revision, "COMMERCIAL_MAINTENANCE",
                      "Commercial changes are paused.", "Review the current pause before making changes.",
                      destination="connector", effect="commercial_writes", verification="VERIFIED")
        if current.mode == "TALLY":
            self.connection = scoped_connection or operational_connections(
                self.company.pk, context=current,
            ).select_related("dataset").first()
        if self.includes("switching", "order"):
            self.order_switch_findings()
        if current.mode != "TALLY":
            return
        if not self.connection or current.legacy:
            self.emit("connector", "workspace", current.revision, "NO_VERIFIED_OPERATIONAL_CONNECTION",
                      "The current workspace has no verified, uniquely authorized Tally connection.",
                      "Review company identity and the current connector enrollment.", destination="connector",
                      effect="accounting")
            return
        connector_issue, enrolled, observation = dispatch_connector_evidence(current, self.connection)
        run = current_master_run(self.connection, current)
        if run and (not enrolled or run.agent_id != enrolled.pk):
            run = None
        if self.includes("connector", "connection", "master_request"):
            self.connector_findings(connector_issue, enrolled, observation, run)
        if self.includes("accounting", "connection", "customer", "item", "order"):
            self.accounting_findings(run, observation, enrolled if not connector_issue else None)
        if self.includes("invoice", "invoice") or self.includes("switching", "invoice"):
            self.invoice_findings()
        if self.includes("switching", "customer", "ledger_job"):
            self.accounting_switch_findings()
        if self.includes("financial", "financial_stream", "customer"):
            self.financial_findings()
        if self.includes("fleet", "connection", "installation", "master_request", "fleet_pause", "sync_run",
                         "ledger_job", "invoice_job") or self.includes("switching", "fleet_pause", "connection"):
            self.fleet_findings()

    def order_switch_findings(self):
        orders, extra = current_order_switch_findings(self.context, limit=SAMPLE, order_id=self.entity_id("order"),
                                                       order_ids=self.filters.get("entity_ids"))
        if extra:
            self.truncated.add("order")
        for item in orders:
            self.emit("switching", "order", item["record"][1], item["code"],
                      "This current order has unresolved commercial work.", "Review the order before requesting retirement.",
                      destination="orders", effect="company_switching", verification="VERIFIED",
                      evidence={"order_id": item["record"][1]})

    def accounting_switch_findings(self):
        if self.includes("switching", "customer"):
            customers = self.context.scope(company_customers(self.company.pk).filter(source="TALLY", import_status="REVIEW"))
            for customer in self.sample(customers.order_by("pk"), "customer"):
                self.emit("switching", "customer", customer.pk, "CUSTOMER_SYNC_REVIEW_REQUIRED",
                          "The current imported customer still requires synchronization review.",
                          "Review the customer mapping and original verified ledger evidence.", destination="customers",
                          effect="company_switching", evidence={"import_status": customer.import_status},
                          as_of=customer.tally_synced_at)
        if self.includes("switching", "ledger_job"):
            jobs = accounting(TallyLedgerSyncJob.objects.all(), self.company).filter(connection=self.connection)
            for job in self.sample(jobs.exclude(status__in=SETTLED_LEDGER_JOB_STATES).order_by("-pk"), "ledger_job"):
                self.emit("switching", "ledger_job", job.pk, "UNRESOLVED_LEDGER_JOB",
                          "The original customer ledger job still requires review before switching.",
                          "Review or recover the original ledger attempt in Ledger Sync.", destination="ledgers",
                          effect="company_switching", cycle=f"{job.pk}:{job.attempt_count}",
                          evidence={"job_id": job.pk, "status": job.status}, as_of=job.last_attempt_at)

    def connector_findings(self, issue, enrolled, observation, run):
        connection = self.connection
        contact = max(filter(None, (enrolled.last_seen_at if enrolled else None, connection.connector_last_seen_at)),
                      default=None)
        if issue:
            self.emit("connector", "connection", connection.pk, issue, CONNECTOR_EVIDENCE_MESSAGES[issue],
                      "Check the original registration and verify the exact enrolled company.", destination="connector",
                      effect="connector_work", evidence={"registration_id": enrolled.pk if enrolled else None,
                      "observation_id": observation.pk if observation else None},
                      as_of=observation.observed_at if observation else contact)
        if contact is None or connection.status == "FAILED":
            self.emit("connector", "connection", connection.pk, "connector_contact_unavailable",
                      "No current healthy transport observation is available.",
                      "Open connector status and check registration and connectivity.", destination="connector",
                      evidence={"recorded_status": connection.status}, as_of=contact)
        try:
            intervals = scheduling.configured_intervals(self.context)
        except ValidationError:
            intervals = None
        lease = scheduling.claimed_work(connection)
        master = scheduling.master_diagnostics(connection, (intervals or {}).get("master"), self.now, lease=lease)
        current_lease = lease if lease and lease.workspace_revision == self.context.provenance else None
        if lease and not current_lease:
            master["next_due_at"] = None
        fleet_state = fleet.state_for(connection)
        if self.context.paused or (fleet_state and fleet_state.pause):
            master["next_due_at"] = None
        self.scheduling = {
            "last_authorized_contact": contact, "contact_freshness": "UNKNOWN",
            "enrollment": "VERIFIED" if enrolled and not issue else "UNAVAILABLE" if not enrolled else "REVIEW",
            "last_verified_master_publication": run.completed_at if run else None,
            "synchronization_status": scheduling.synchronization_status(connection, master),
            "intervals": intervals, "master": {k: v for k, v in master.items() if k != "action"},
            "approved_scheduled_operations": ["master", "invoice_poll", "ledger_poll"],
        }
        if not intervals or intervals.get("master") is None:
            self.emit("connector", "connection", connection.pk,
                      "scheduling_policy_unavailable" if intervals is None else "scheduling_disabled",
                      "An effective scheduled master refresh interval is unavailable.",
                      "Review the workspace scheduling policy. Use authorized manual refresh when eligible.",
                      destination="sync", severity="info", operation="master", evidence={"intervals": intervals})
        for operation in ("outstanding", "ledger_balance", "voucher_history", "optional_observation",
                          "reconciliation_observation", "full_verification"):
            self.emit("connector", "connection", connection.pk, "unsupported",
                      "This operation has no approved scheduling capability.",
                      "Review the supported read-only source and applicable provider evidence.",
                      destination="sync", severity="info", operation=operation,
                      availability="UNSUPPORTED")
        if master["blocked_reason"]:
            self.emit("connector", "master_request" if current_lease else "connection",
                      current_lease.pk if current_lease else connection.pk,
                      master["blocked_reason"], "The original master work is held or its retry policy is exhausted.",
                      master["action"] or "Review the original attempt in sync status.", destination="sync",
                      effect="master_refresh", operation="master",
                      evidence={"state": master["request_state"], "retry_count": master["retry_count"],
                                "lease_expires_at": current_lease.claim_expires_at if current_lease else None},
                      as_of=master["last_attempt"])
        request = lease or scheduling.request_rows(connection).filter(status="QUEUED").order_by("pk").first()
        if request and request.workspace_revision == self.context.provenance and request.scheduling.get("origin") != "scheduled":
            self.emit("connector", "master_request", request.pk, "manual_refresh_pending",
                      "A manual refresh is queued or running.",
                      "Check the original request in sync status.", destination="sync", severity="info",
                      operation="master", evidence={"request_id": request.pk, "state": master["request_state"]},
                      as_of=request.claimed_at or request.requested_at)
        latest = TallySyncRun.objects.filter(company_id=connection.company_id, connection=connection,
            workspace_revision=self.context.provenance).exclude(snapshot__reconciliation__has_key=FINANCIAL
            ).order_by("-started_at", "-pk").values("pk", "status", "started_at").first()
        if latest and latest["status"] == "FAILED":
            self.emit("connector", "connection", connection.pk, "latest_sync_failed",
                      "The latest master synchronization attempt failed.",
                      "Review the failed run and the last verified publication in sync logs.", destination="sync",
                      evidence={"run_id": latest["pk"], "last_verified_run_id": run.pk if run else None},
                      as_of=latest["started_at"])

    def accounting_evidence(self, kind, entity, name, as_of, reference, destination):
        status = dispatch_evidence_status(as_of, self.freshness.get(name), self.now)
        if status != "fresh":
            self.emit("accounting", kind, entity, f"verification_{status}",
                      f"{name.replace('_', ' ').capitalize()} evidence is {status.replace('_', ' ')}.",
                      "Open the source and obtain current verified evidence for the affected operation.",
                      destination=destination, operation=name, effect="tally_dispatch", evidence=reference,
                      as_of=as_of, verification="UNVERIFIED" if not as_of else "OBSERVED", freshness=status.upper())

    def accounting_findings(self, run, observation, enrolled):
        connection = self.connection
        config = connection.accounting_config or {}
        if self.includes("accounting", "connection"):
            observed_at = dispatch_company_observed_at(self.context, connection, enrolled, observation)
            self.accounting_evidence("connection", connection.pk, "company_identity", observed_at,
                                     {"observation_id": observation.pk if observation else None}, "connector")
            self.accounting_evidence("connection", connection.pk, "master_sync", master_sync_observed_at(run),
                                     {"run_id": run.pk if run else None}, "sync")
            if not dispatch_config_valid(config):
                self.emit("accounting", "connection", connection.pk, "accounting_config_invalid",
                          "The saved accounting setup is incomplete or invalid.",
                          "Review imported ledger and voucher settings in Accounting Configuration.",
                          destination="accounting", effect="invoice_configuration")
            else:
                result, issues = {}, []
                _check_accounting(connection, config, run, result,
                    lambda reason, message, **details: issues.append((reason, message)),
                    lambda kind, observed_at: self.accounting_evidence("connection", connection.pk, kind, observed_at,
                        {"audit_id": result.get("accounting_config_audit_id")}, "accounting"))
                if type(config.get("voucher_type_id")) is int:
                    numbering = voucher_numbering_issue(connection, config)
                    if numbering:
                        issues.append((numbering, "The selected Sales voucher type has no verified Automatic numbering."))
                for reason, message in issues:
                    self.emit("accounting", "connection", connection.pk, reason, message,
                              "Review the saved setup and its current imported master evidence.",
                              destination="accounting", effect="invoice_configuration", as_of=run.completed_at if run else None,
                              evidence={"run_id": run.pk if run else None, "audit_id": result.get("accounting_config_audit_id"),
                                        "voucher_type_id": config.get("voucher_type_id"), "sales_ledger_id": config.get("sales_ledger_id"),
                                        "config_state": connection.accounting_config_state})
                if not getattr(settings, "TALLY_RULE_ENGINE_ENABLED", False) and not config.get("tax_ledgers"):
                    self.emit("accounting", "connection", connection.pk, "tax_ledgers_missing",
                              "No tax ledgers are configured. Taxable dispatch requires an eligible tax allocation.",
                              "Add verified imported tax ledgers for applicable GST in Accounting Configuration.",
                              destination="accounting", evidence={"config_state": connection.accounting_config_state},
                              operation="taxable_invoice")
                self.tax_findings(config)
                if run:
                    self.positive[("accounting", "connection", str(connection.pk))] = {
                        "run_id": run.pk, "as_of": run.completed_at,
                        "audit_id": result.get("accounting_config_audit_id"),
                        "voucher_type_id": config.get("voucher_type_id"), "sales_ledger_id": config.get("sales_ledger_id"),
                    }
        if self.includes("accounting", "customer"):
            self.customer_findings(run)
        if self.includes("accounting", "item"):
            self.item_findings(run)
        if self.entity_id("order") and self.filters["selected_sets"] is not None:
            order = self.entity_id("order")
            readiness = dispatch_accounting_readiness(self.context, order, self.filters["selected_sets"],
                                                       freshness=self.freshness)
            if any(issue["code"] == "order_outside_workspace" for issue in readiness["blocking"]):
                raise NotFound("No current order matches this request.")
            for issue in readiness["blocking"]:
                reference = {key: issue[key] for key in ("order_item_id", "evidence") if key in issue}
                issue_freshness = readiness["freshness"].get(issue.get("evidence"), [])
                self.emit("accounting", "order", order, issue["code"], issue["message"],
                          "Review the exact selected order lines and their current accounting readiness.",
                          destination="orders", effect="tally_dispatch", operation=str(reference.get("order_item_id") or "dispatch"),
                          as_of=issue_freshness[-1].get("observed_at") if issue_freshness else None,
                          evidence={**reference, "master_run_id": readiness.get("master_sync_run_id")})

    def tax_findings(self, config):
        connection = self.connection
        if settings.TALLY_RULE_ENGINE_ENABLED and not TallyTaxLedgerRule.objects.filter(
            connection=connection, company=self.company, is_active=True,
        ).exists():
            self.emit("accounting", "connection", connection.pk, "tax_ledger_rule_no_match",
                      "No active rule can provide a tax ledger for an applicable supply.",
                      "Review the imported GST ledgers and create the applicable rule in Accounting Configuration.",
                      destination="accounting", operation="taxable_invoice")
        if config.get("invoice_tax_mode", "NORMAL_GST") != "NORMAL_GST":
            return
        rates = list(TallyGstRate.objects.filter(company=self.company, connection=connection, is_active=True)
                     .order_by("-effective_from", "pk")[:SAMPLE + 1])
        if len(rates) > SAMPLE:
            self.truncated.add("gst_rate")
        conflict = first_gst_rate_conflict(rates[:SAMPLE])
        if conflict:
            first, second = conflict
            self.emit("accounting", "connection", connection.pk, "gst_rate_conflict",
                      "Current GST evidence contains differing rates for an overlapping scope.",
                      "Review the source rates and validate the exact invoice date and supply before dispatch.",
                      destination="accounting", operation="taxable_invoice",
                      evidence={"gst_rate_ids": [first.pk, second.pk]}, as_of=second.effective_from,
                      verification="OBSERVED")
        if not rates and not config.get("gst_rate") and not TallyStockMasterConfiguration.objects.filter(
            company=self.company, connection=connection, is_active=True, gst_rate__isnull=False,
        ).exists():
            self.emit("accounting", "connection", connection.pk, "gst_rate_not_extracted",
                      "No imported or configured GST rate source is available.",
                      "Review verified stock or supplier GST evidence for a taxable invoice.",
                      destination="accounting", operation="taxable_invoice")

    def customer_findings(self, run):
        connection = self.connection
        def duplicate(model, path):
            return Exists(model.objects.filter(connection=connection).exclude(pk=OuterRef(f"{path}__pk")).alias(
                normalized=normalized_guid("external_id"),
            ).filter(normalized=normalized_guid(OuterRef(f"{path}__external_id"))))

        created = TallyLedgerSyncJob.objects.filter(company=self.company, connection=connection,
            workspace_revision=self.context.provenance, customer_id=OuterRef("pk"), ledger_id=OuterRef("tally_ledger_id"),
            verified_at=OuterRef("tally_synced_at"), operation="CREATE", status="SYNCED_VERIFIED")
        customers = self.context.scope(company_customers(self.company.pk).filter(is_active=True)).select_related(
            "tally_ledger__parent_group",
        ).annotate(duplicate_ledger=duplicate(TallyLedger, "tally_ledger"),
                   duplicate_group=duplicate(TallyLedgerGroup, "tally_ledger__parent_group"),
                   created_in_tally=Exists(created)).order_by("pk")
        for customer in self.sample(customers, "customer"):
            ledger = customer.tally_ledger
            reference = {"ledger_id": ledger.pk if ledger and ledger.connection_id == connection.pk
                         and ledger.company_id == self.company.pk else None, "run_id": run.pk if run else None}
            if not customer_association_ready(customer, connection):
                reason, message = "customer_ledger_not_verified", "This customer has no active verified two-way ledger link."
            elif customer.duplicate_ledger or customer.duplicate_group:
                reason, message = "customer_ledger_identity_ambiguous", "The verified ledger or group identity has conflicting matches."
            elif conflicts := ledger_accounting_conflicts(customer, ledger):
                reason, message = "customer_accounting_conflict", "Observed ledger details contradict current customer accounting details."
                reference["fields"] = conflicts
            else:
                as_of = None
                ledger_observed = master_observed_at(ledger, run)
                group_observed = master_observed_at(ledger.parent_group, run)
                if ledger_observed and group_observed:
                    as_of = min(ledger_observed, group_observed)
                elif customer.created_in_tally and (not run or customer.tally_synced_at > run.completed_at):
                    as_of = customer.tally_synced_at
                self.accounting_evidence("customer", customer.pk, "customer_ledger", as_of, reference, "customers")
                if as_of:
                    self.positive[("accounting", "customer", str(customer.pk))] = {
                        **reference, "as_of": as_of, "association_verified_at": customer.tally_synced_at,
                    }
                continue
            self.emit("accounting", "customer", customer.pk, reason, message,
                      "Verify the customer-to-ledger association and imported accounting facts.", destination="customers",
                      effect="tally_dispatch", as_of=customer.tally_synced_at, evidence=reference)
        if self.entity_id("customer") and not customers.filter(pk=self.entity_id("customer")).exists():
            raise NotFound("No current customer matches this request.")

    def item_findings(self, run):
        connection = self.connection
        items = self.sample(Item.objects.filter(brand=self.company, is_deleted=False).order_by("pk"), "item")
        if not items:
            if self.entity_id("item"):
                raise NotFound("No current item matches this request.")
            return
        identity = normalized_guid(OuterRef("verified_stock_master__external_id"))
        peers = TallyStockMaster.objects.filter(connection=connection).exclude(pk=OuterRef("verified_stock_master_id")
            ).alias(external_identity=normalized_guid("external_id"), observed_identity=normalized_guid("guid")
            ).filter(Q(external_identity=identity) | Q(observed_identity=identity))
        configs = TallyStockMasterConfiguration.objects.filter(connection=connection, is_active=True).filter(
            Q(item_id__in=[item.pk for item in items])
            | Q(item__isnull=True, category__in={item.size_chart_key for item in items if item.size_chart_key})
        ).select_related("verified_stock_master").annotate(
            ambiguous=Exists(peers), rank=Window(expression=RowNumber(), partition_by=["item_id", "category"],
                                                order_by="pk"),
        ).filter(rank__lte=2)
        matches = defaultdict(list)
        for config in configs:
            matches[("item", config.item_id) if config.item_id else ("category", config.category)].append(config)
        for item in items:
            candidates = matches[("item", item.pk)] or matches[("category", item.size_chart_key)]
            config = candidates[0] if len(candidates) == 1 else None
            master = config.verified_stock_master if config else None
            reference = {"category": item.size_chart_key, "mapping_id": config.pk if config and config.company_id == self.company.pk else None,
                         "run_id": run.pk if run else None, "mapping_as_of": config.updated_at
                         if config and config.company_id == self.company.pk else None}
            if master and master.company_id == self.company.pk and master.connection_id == connection.pk:
                reference["stock_master_id"] = master.pk
                reference["stock_evidence_fingerprint"] = canonical_digest([master.hsn, master.unit, master.guid])
            reason = "stock_mapping_ambiguous" if len(candidates) > 1 else explicit_mapping_issue(
                connection, config, master, ambiguous=config.ambiguous if config else None)
            if not reason and not seen_in_master_run(master, run):
                reason = "stock_master_missing_from_current_sync"
            if reason:
                self.emit("accounting", "item", item.pk, reason,
                          STOCK_PROBLEMS[reason], "Open stock configuration and verify the item or category mapping.",
                          destination="stock", effect="tally_dispatch", evidence=reference,
                          as_of=master.verified_at if reference.get("stock_master_id") else None)
            else:
                as_of = min(master.verified_at, config.updated_at) if master.verified_at else None
                self.accounting_evidence("item", item.pk, "stock_master", as_of, reference, "stock")
                if as_of:
                    self.positive[("accounting", "item", str(item.pk))] = {
                        **reference, "as_of": as_of, "hsn": master.hsn, "unit": master.unit,
                    }


    def invoice_findings(self):
        selected = self.entity_id("invoice")
        invoices = self.context.scope(DispatchInvoice.objects.filter(customer__company=self.company))
        if selected and not invoices.filter(pk=selected).exists():
            raise NotFound("No current invoice matches this request.")
        if self.filters.get("entity_ids") is not None:
            invoices = invoices.filter(pk__in=self.filters["entity_ids"])
        for invoice in self.sample(invoices.exclude(review_status="APPROVED").order_by("-pk"), "invoice"):
            self.emit("invoice", "invoice", invoice.pk, "UNAPPROVED_INVOICE", "The invoice awaits normal accounting approval.",
                      "Review the original dispatch snapshot in the invoice workflow.", destination="invoice",
                      severity="info", effect="invoice_import", evidence={"review_status": invoice.review_status},
                      as_of=invoice.dispatched_at)
            self.emit("switching", "invoice", invoice.pk, "UNAPPROVED_INVOICE",
                      "The current Tally invoice is awaiting an authorized approval.",
                      "Review the original invoice before requesting a switch.", destination="invoice",
                      effect="company_switching", evidence={"review_status": invoice.review_status},
                      as_of=invoice.dispatched_at)
        current_jobs = accounting(TallyInvoiceSyncJob.objects.all(), self.company).filter(
            connection=self.connection, invoice__in=invoices,
        )
        missing_job = invoices.filter(review_status="APPROVED").filter(~Exists(current_jobs.filter(invoice_id=OuterRef("pk"))))
        for invoice in self.sample(missing_job.order_by("-pk"), "invoice"):
            self.emit("invoice", "invoice", invoice.pk, "invoice_import_held",
                      "The approved invoice has no authorized current import job.",
                      "Review the invoice approval and current accounting policy.", destination="invoice",
                      severity="info", effect="invoice_import", as_of=invoice.approved_at,
                      evidence={"review_status": invoice.review_status})
        review = (Q(status__in=("MAPPING_REQUIRED", "READY", "QUEUED", "CLAIMED", "PROCESSING", "VALIDATION_ONLY",
                               "OPTIONAL_PENDING", "FAILED", "NEEDS_REVIEW"))
                  | Q(reconciliation_details__last_observation__number_verified=False))
        if getattr(settings, "TALLY_SYNTHETIC_ACCOUNTING_ENABLED", False):
            latest_financial = TallyVoucherVersion.objects.filter(
                run__company=self.company, run__connection=self.connection, run__workspace_revision=self.context.provenance,
                run__status__in=("COMPLETED", "SUPERSEDED"),
                run__snapshot__reconciliation__financial_capture__has_key="incremental",
                run__snapshot__reconciliation__verified=True,
            ).alias(linked_job=KeyTextTransform("protected_job_id", "evidence")).filter(
                linked_job=Cast(OuterRef("pk"), CharField()),
            ).order_by("-run__source_snapshot_at", "-pk")
            current_jobs = current_jobs.annotate(financial_observation=Subquery(latest_financial.values("disposition")[:1]))
            review |= Q(financial_observation="HELD")
        jobs = current_jobs.filter(review)
        if self.filters.get("job_ids") is not None:
            jobs = jobs.filter(pk__in=self.filters["job_ids"])
        if selected:
            jobs = jobs.filter(invoice_id=selected)
        jobs = list(jobs.select_related("invoice", "connection").defer(
            "invoice__item_snapshot", "invoice__approved_tally_snapshot",
        ).order_by("-pk")[:SAMPLE + 1])
        if len(jobs) > SAMPLE:
            self.truncated.add("invoice")
        decisions = {row.pk: row for row in TallyInvoiceSyncAction.objects.filter(
            company=self.company, connection=self.connection,
            pk__in=[job.reconciliation_details.get("review_decision_id") for job in jobs[:SAMPLE]
                    if type(job.reconciliation_details.get("review_decision_id")) is int],
            action="INVOICE_REVIEW_DECISION",
        )}
        for job in jobs[:SAMPLE]:
            self.invoice_job_findings(job, decisions.get(job.reconciliation_details.get("review_decision_id")))

    def invoice_job_findings(self, job, decision):
        detail = job.reconciliation_details
        active = detail.get("review_observation") or {}
        latest = detail.get("last_observation") or {}
        cycle = f"{job.pk}:{job.attempt_count}:{detail.get('last_settlement_id') or 0}"
        voucher_guid = guid(job.tally_voucher_identifier)
        reference = {"job_id": job.pk, "attempt": job.attempt_count,
                     "observation_audit_id": detail.get("review_observation_audit_id"),
                     "voucher_guid": str(voucher_guid) if voucher_guid else None,
                     "observation_id": active.get("observation_id"), "last_settlement_id": detail.get("last_settlement_id")}
        as_of = active.get("observed_at") or job.last_attempt_at or job.created_at

        def invoice(reason, message, action, *, severity=None, effect=None, verification="UNVERIFIED",
                    evidence=reference, at=as_of):
            return self.emit("invoice", "invoice", job.invoice_id, reason, message, action, destination="invoice",
                             cycle=cycle, operation="reconciliation", severity=severity, effect=effect,
                             verification=verification, evidence=evidence, as_of=at)

        reason = active.get("outcome") or job.error_code
        if getattr(job, "financial_observation", None) == "HELD" and not active:
            invoice("invoice_financial_observation_required",
                    "Incremental accounting evidence disagrees with the protected voucher.",
                    "Obtain an authorized read-only observation of the original voucher.", severity="warning",
                    effect="invoice_import")
        if reason == "UNKNOWN_OUTCOME":
            reason = "OUTCOME_UNKNOWN"
        if reason in REVIEW_INSTRUCTIONS and (active or job.status in ("NEEDS_REVIEW", "FAILED")):
            invoice(reason, ("The original CREATE may have completed." if reason == "OUTCOME_UNKNOWN" else
                             f"The current voucher review found {reason.lower().replace('_', ' ')}."),
                    REVIEW_INSTRUCTIONS[reason], effect="invoice_reconciliation",
                    verification="OBSERVED" if active else "UNVERIFIED")
        elif job.status == "NEEDS_REVIEW":
            invoice("invoice_review_required", "The original invoice attempt needs accounting review.",
                    "Review the retained original attempt in the invoice workflow.", effect="invoice_reconciliation")
        elif job.status == "OPTIONAL_PENDING":
            invoice("OPTIONAL_PENDING", "The expected Optional voucher awaits regularization.",
                    "Review the existing voucher and obtain authorized observation evidence in the invoice workflow.",
                    severity="info", effect="regular_voucher_confirmation", verification="OBSERVED")
        elif job.status in ("MAPPING_REQUIRED", "READY", "QUEUED", "CLAIMED", "PROCESSING", "VALIDATION_ONLY", "FAILED"):
            invoice("invoice_import_held", "The approved invoice has no verified imported voucher.",
                    "Review the current invoice state and its authorized accounting workflow.",
                    severity="warning" if job.status in ("FAILED", "MAPPING_REQUIRED") else "info",
                    effect="invoice_import", evidence={**reference, "status": job.status})
        if (job.status == "SYNCED" and latest.get("outcome") == "REGULAR_VERIFIED"
                and latest.get("number_verified") is False):
            invoice("NUMBER_UNVERIFIED", "The confirmed voucher has no verified number.",
                    REVIEW_INSTRUCTIONS["NUMBER_UNVERIFIED"], evidence={**reference, "observation_id": latest.get("observation_id")},
                    at=latest.get("observed_at"), verification="OBSERVED")
        if decision and decision.job_id == job.pk and active:
            choice = decision.details.get("decision")
            if choice in ("KEEP_INVESTIGATING", "REQUEST_TALLY_CORRECTION"):
                invoice(choice, "An accounting review decision is recorded for the current finding.",
                        "Open the original review to inspect the decision and required evidence.", severity="info",
                        evidence={**reference, "review_decision_id": decision.pk}, at=decision.created_at,
                        verification="VERIFIED")
            if (reason == "ACCOUNTING_DISCREPANCY" and latest.get("outcome") in ("OPTIONAL_VERIFIED", "REGULAR_VERIFIED")
                    and latest.get("observation_id") != active.get("observation_id")):
                row = invoice("correction_evidence_reported",
                    "A matching readback was reported. The discrepancy remains open pending authorized settlement.",
                    "Review the corrected evidence and the existing settlement authority requirements.",
                    severity="warning", effect="invoice_reconciliation", verification="OBSERVED",
                    evidence={**reference, "correction_observation_id": latest.get("observation_id")},
                    at=latest.get("observed_at"))
                if row and self.verify_detail:
                    try:
                        review = invoice_review_evidence(job)
                    except SyncConflict:
                        review = {}
                    correction = review.get("correction")
                    source_reason = review.get("blocked_decisions", {}).get("RESOLVE_VERIFIED_CORRECTION")
                    if correction and source_reason == "settlement_authorization_required":
                        row["source_assessment"] = {"verification": "VERIFIED", "reason": source_reason,
                            "audit_id": correction["evidence"]["observation_audit_id"],
                            "problem": "Fresh corrected evidence is available. Separate settlement authority is required."}
                    else:
                        row["source_assessment"] = {"verification": "UNVERIFIED", "reason": source_reason,
                            "problem": "The reported correction could not establish current settlement evidence."}
        if active and detail.get("last_settlement_id"):
            invoice("reconciliation_reopened", "New evidence reopened the accounting review after a settlement.",
                    "Review the newer finding against the prior authorized settlement.", severity="warning",
                    effect="invoice_reconciliation", verification="OBSERVED")
        if job.status == "NEEDS_REVIEW" or job.status == "OPTIONAL_PENDING":
            self.emit("switching", "invoice", job.invoice_id,
                      "VOUCHER_OBSERVATION_REVIEW" if active else "OPTIONAL_VOUCHER_REVIEW"
                      if job.status == "OPTIONAL_PENDING" else "UNKNOWN_VOUCHER_OUTCOME",
                      "The original invoice has an unresolved accounting state relevant to switching.",
                      "Review the original voucher and accounting evidence before retirement.", destination="invoice",
                      effect="company_switching", cycle=cycle, evidence=reference, as_of=as_of)
        elif self.includes("switching", "invoice") and unfinished_invoice_job(job.status, job.invoice_snapshot):
            self.emit("switching", "invoice", job.invoice_id, "UNRESOLVED_INVOICE_JOB",
                      "The original invoice job has unresolved work relevant to switching.",
                      "Review the original invoice and its scoped job state.", destination="invoice",
                      effect="company_switching", cycle=cycle, evidence=reference, as_of=as_of)

    def financial_findings(self):
        company, connection = self.company, self.connection
        customer = self.entity_id("customer")
        customers = self.context.scope(company_customers(company.pk).filter(is_active=True))
        if customer and not customers.filter(pk=customer).exists():
            raise NotFound("No current customer matches this request.")
        if customer and customer not in ledger_associations(company, [customer]):
            self.emit("financial", "customer", customer, "unverified_association",
                      "Financial evidence is unavailable for this customer.",
                      DIAGNOSTICS["unverified_association"], destination="customers")
        for stream, capture_type in (("outstanding", OUTSTANDING), ("ledger_balance", BALANCE),
                                     ("pending_bills", HISTORY), ("activity", HISTORY)):
            if self.entity_id("financial_stream") not in (None, stream):
                continue
            self.financial_stream(stream, capture_type, customer, customers)

    def financial_stream(self, stream, capture_type, customer, customers):
        company, connection = self.company, self.connection
        attempts = financial_snapshots(company, capture_type).filter(connection=connection).select_related("sync_run")
        requested_period = self.filters["period"] if capture_type == HISTORY else None
        historical_period = requested_period and self.filters.get("exact_period")
        if historical_period:
            attempts = attempts.filter(reconciliation__financial_capture__period_start=requested_period[0],
                                       reconciliation__financial_capture__period_end=requested_period[1])
        latest = attempts.order_by("-sync_run__started_at", "-pk").first()
        published = attempts.filter(reconciliation__verified=True,
                                    status__in=("COMPLETE", "SUPERSEDED") if historical_period else ("COMPLETE",),
                                    sync_run__status__in=("COMPLETED", "SUPERSEDED") if historical_period else ("COMPLETED",)
                                    ).order_by("-snapshot_at", "-pk").first()
        attempt = financial_attempt(latest)
        source = provenance(published, self.now) if published else None
        evidence = {"attempt_id": str(latest.sync_run.sync_id) if latest else None,
                    "attempt_status": attempt["status"] if attempt else None,
                    "transport": attempt["transport"] if attempt else None,
                    "completeness": attempt["completeness"] if attempt else None,
                    "retained_capture": source,
                    "held_count": published.reconciliation.get("held_count", 0) if published and capture_type == HISTORY else None}
        kind, entity = ("customer", customer) if customer else ("financial_stream", stream)

        def report(reason, message, *, action=None, severity="warning", availability=None, latest_first=False):
            self.emit("financial", kind, entity, reason, message, action or DIAGNOSTICS.get(reason,
                      "Review the independent financial capture and obtain complete supported evidence."),
                      destination="financial", operation=stream, severity=severity, evidence=evidence,
                      as_of=latest.snapshot_at if latest_first and latest else published.snapshot_at if published else None,
                      verification="VERIFIED" if published else "UNVERIFIED",
                      freshness=source["freshness"] if source else "UNKNOWN", availability=availability,
                      period=requested_period if stream == "activity" or historical_period else None)

        if not published:
            report("no_capture", "This source has no verified current financial capture.")
        if attempt:
            failure = attempt["diagnostic"]
            if attempt["completeness"] == "UNSUPPORTED" or failure == "unsupported_transport":
                report("unsupported_transport", "The attempted transport does not support this financial source.",
                       availability="UNSUPPORTED", latest_first=True)
            elif attempt["status"] == "FAILED" or attempt["completeness"] in ("FAILED", "INCOMPLETE", "AMBIGUOUS"):
                message = "The latest capture failed or is incomplete."
                if published:
                    message += " The last verified capture is retained."
                report("capture_failed", message, latest_first=True)
                if failure in {"currency_unverified", "sign_unverified", "allocation_unverified", "allocation_unsupported"}:
                    report(failure, "The failed capture did not verify the required financial evidence.", latest_first=True)
        if not published:
            return
        if (latest and latest.pk == published.pk and attempt["completeness"] == "COMPLETE"
                and attempt["status"] in ("COMPLETED", "SUPERSEDED")):
            self.positive[("financial", kind, str(entity))] = source
        if source["freshness"] == "STALE":
            report("stale", "The last verified capture is stale under the configured freshness policy.")
        elif source["freshness"] == "UNKNOWN":
            report("freshness_unknown", "This financial source has no configured freshness threshold.", severity="info")
        if capture_type in (OUTSTANDING, BALANCE):
            lines = financial_lines(company, [published.pk])
            coverage = lines.filter(customer_id=OuterRef("pk"))
            scoped = customers.filter(pk=customer) if customer else customers
            if scoped.filter(~Exists(coverage)).exists():
                report("incomplete_coverage", "The verified source covers only a subset of eligible commercial customers.")
        else:
            if stream == "activity" and evidence["held_count"]:
                report("held_evidence", "Current financial activity includes held source records.")
                if published.reconciliation.get("held_reasons", {}).get("allocation_unsupported"):
                    report("allocation_unsupported", "Held activity is missing verified allocation evidence.")
            if stream == "pending_bills":
                bills = published_bill_rows(company).filter(snapshot_id=published.pk, pending_amount__gt=0, due_date__isnull=True)
                if (bills.filter(customer_id=customer) if customer else bills).exists():
                    report("aging_unavailable", "One or more pending bills have no verified due date.")
            if stream == "activity":
                declared = (source["period_start"], source["period_end"])
                requested = requested_period
                if (not all(declared) or published.reconciliation[FINANCIAL].get("voucher_categories") is None
                        or (requested and (requested[0] < declared[0] or requested[1] > declared[1]))):
                    evidence["requested_period"] = requested
                    report("unverified_period", "The current capture does not establish the full requested accounting period.")

    def fleet_findings(self):
        connection = self.connection
        state = fleet.state_for(connection)
        status = fleet.status(state, record_limit=SAMPLE + 1) if state else None
        self.fleet_evaluation = status
        if fleet_drain_required(connection, status):
            self.emit("switching", "connection", connection.pk, "FLEET_DRAIN_REQUIRED",
                      "The exact current retirement pause has no positive fleet drain result.",
                      "Review the current fleet census and its independent blockers.", destination="sync",
                      effect="company_switching", cycle=status["pause"] if status else None)
        if not status:
            return
        if not status["installations"] and not status["pause"]:
            self.emit("fleet", "connection", connection.pk, "UNACCOUNTED_INSTALLATION",
                      "The managed fleet has no enrolled installations.",
                      "Account for the installation census in connector administration.", destination="sync", effect="fleet_drain")
        if not status["pause"]:
            for entry in status["installations"]:
                if not entry["enrolled"]:
                    self.emit("fleet", "installation", entry["id"], "UNACCOUNTED_INSTALLATION",
                              "An issued invitation has not been redeemed by an enrolled installation.",
                              fleet.GUIDANCE["UNACCOUNTED_INSTALLATION"], destination="sync",
                              effect="fleet_drain", evidence={"installation": entry["id"]})
            return
        pause = status["pause"]
        installations = {item["id"]: item for item in status["installations"]}
        counts = Counter()
        records = ({self.filters["entity_type"]: self.filters["entity_ids"]}
                   if self.filters.get("fleet_records") else None)
        blockers = fleet.blockers(state, records=records) if records else status["blockers"]
        for blocker in blockers:
            reason, owner, record = blocker["code"], blocker["installation"], blocker["record"]
            record_kind = {"MASTER_EXPIRED_HELD": "master_request", "MASTER_IN_FLIGHT": "master_request",
                           "LEGACY_MASTER_CLAIM": "master_request", "STAGED_RUN_IN_FLIGHT": "sync_run",
                           "LEDGER_OUTCOME_HELD": "ledger_job", "INVOICE_OUTCOME_HELD": "invoice_job",
                           "OBSERVATION_REPORT_PENDING": "invoice_job"}.get(reason)
            kind, entity = ((record_kind, record) if record_kind else
                            ("installation", owner) if owner else ("fleet_pause", pause))
            counts[reason] += 1
            if counts[reason] > SAMPLE and self.entity_id(kind) is None:
                self.truncated.add("fleet")
                continue
            acknowledgment = installations.get(owner, {}).get("acknowledgment")
            self.emit("fleet", kind, entity, reason, f"The current pause is held by {reason.lower().replace('_', ' ')}.",
                      fleet.GUIDANCE.get(reason, "Review and recover the original authorized operation."), destination="sync",
                      effect="fleet_drain", operation=str(record) if record is not None else None, cycle=pause,
                      as_of=acknowledgment.get("at") if acknowledgment else None,
                      evidence={"pause": pause, "purpose": status["purpose"], "installation": owner,
                                "blocker_record": record, "acknowledgment": acknowledgment},
                      verification="OBSERVED", source_instance=owner if record_kind else None)
        if status["state"] == "DRAINED":
            self.emit("fleet", "fleet_pause", pause, "DRAINED", "Every enrolled installation has positive drain evidence.",
                      "Review independent commercial, accounting and identity requirements before retirement.",
                      destination="sync", severity="info", cycle=pause, verification="VERIFIED",
                      evidence={"pause": pause, "purpose": status["purpose"], "census": sorted(installations)})


STOCK_PROBLEMS = {
    "category_mapping_missing": "No explicit item or category mapping is configured.",
    "stock_mapping_ambiguous": "More than one explicit mapping applies to this item.",
    "stock_mapping_scope_invalid": "The mapping is outside the current accounting scope.",
    "stock_mapping_unverified": "The mapping has no current verified stock master.",
    "stock_master_identity_changed": "The mapped stock master identity differs from its verified association.",
    "stock_master_identity_unverified": "The imported stock master identity is unverified.",
    "stock_master_identity_ambiguous": "The imported stock master identity has conflicting matches.",
    "stock_master_hsn_invalid": "The HSN is missing, invalid, or differs from the verified stock master.",
    "stock_master_unit_incompatible": "The stock master and mapping do not agree on a supported piece unit.",
    "stock_master_missing_from_current_sync": "The mapped stock master was not observed in the current verified master capture.",
}


def request_filters(params):
    severity, feature = params.get("severity"), params.get("feature")
    kind, identity = params.get("entity_type"), params.get("entity_id")
    if (severity is not None and severity not in SEVERITIES) or (feature is not None and feature not in FEATURES):
        raise ValidationError("Choose a supported severity and feature.")
    if (kind is not None and kind not in ENTITIES) or (identity is not None and kind is None):
        raise ValidationError("Choose a supported entity type.")
    if identity is not None:
        if kind in ("installation", "fleet_pause"):
            try:
                identity = str(UUID(identity))
            except ValueError as exc:
                raise ValidationError("Choose a valid fleet entity ID.") from exc
        elif kind == "financial_stream":
            if identity not in {"outstanding", "ledger_balance", "pending_bills", "activity"}:
                raise ValidationError("Choose a supported financial stream.")
        elif kind == "workspace" and identity == "0":
            identity = 0
        else:
            identity = numeric_id(identity)
    sets = params.get("selected_sets")
    if sets is not None:
        if kind != "order" or identity is None or len(sets) > 4096:
            raise ValidationError("Select at most 24 packed lines for an explicit current order.")
        try:
            values = json.loads(sets)
        except ValueError as exc:
            raise ValidationError("Select packed lines using an item-to-quantity map.") from exc
        if not isinstance(values, dict) or not 0 < len(values) <= SAMPLE or any(
            type(quantity) is not int or not 0 < quantity < 2**31 for quantity in values.values()
        ):
            raise ValidationError("Select positive packed quantities for at most 24 order lines.")
        sets = {numeric_id(key): value for key, value in values.items()}
    return {"severity": severity, "feature": feature, "entity_type": kind, "entity_id": identity,
            "selected_sets": sets, "period": period_filter(params, [])}


@contextmanager
def diagnostic_admin_scope(request):
    with transaction.atomic():
        if database.vendor == "postgresql":
            # Fresh actor, workspace and evidence share one snapshot without taking the Brand write lock.
            with database.cursor() as cursor:
                cursor.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY")
        actor = get_user_model().objects.filter(pk=request.user.pk, role="ADMIN", is_active=True).first()
        if actor is None:
            raise PermissionDenied("An active administrator is required.")
        if actor.is_superuser and not request.query_params.get("company"):
            raise ValidationError({"company": "Select an explicit current company."})
        request.user = actor
        company = admin_company(request)
        context = operating_context(company.pk)
        check_workspace(request, context)
        if not company.is_active:
            raise PermissionDenied("The company is unavailable.")
        yield company, context


class AdminTallyHealthView(APIView):
    permission_classes = [IsAuthenticated, IsTallyAdmin]

    def get(self, request, finding_id=None):
        with diagnostic_admin_scope(request) as (company, context):
            if request.query_params.get("dataset") is not None and numeric_id(request.query_params["dataset"]) != context.dataset_id:
                raise NotFound("No current dataset matches this request.")
            if request.query_params.get("connection") is not None and not operational_connections(company.pk, context=context).filter(
                pk=numeric_id(request.query_params["connection"]),
            ).exists():
                raise NotFound("No current connection matches this request.")
            if finding_id and re.fullmatch("[0-9a-f]{64}", finding_id) is None:
                raise NotFound("No current finding matches this request.")
            filters = request_filters(request.query_params)
            targeted = finding_id and filters["entity_type"] == "invoice" and filters["entity_id"] is not None
            projection = HealthProjection(company, context, filters, verify_detail=bool(targeted))
            projection.collect()
            if finding_id:
                finding = projection.rows.get(finding_id)
                if finding is None:
                    raise NotFound("No current finding matches this request.")
                if finding["reason"] == "correction_evidence_reported" and not targeted:
                    exact = HealthProjection(company, context, {
                        **filters, "entity_type": "invoice", "entity_id": finding["entity_id"], "feature": "invoice",
                    }, verify_detail=True)
                    exact.collect()
                    finding = exact.rows[finding_id]
                return Response({"workspace": context.metadata(), "finding": finding},
                                headers={"Cache-Control": "private, no-store"})
            rows = sorted(projection.rows.values(), key=lambda row: (
                SEVERITIES.index(row["severity"]), row["feature"], row["entity_type"], str(row["entity_id"]), row["reason"],
            ))
            counts = Counter(row["severity"] for row in rows)
            paginator = FinancialPagination()
            paginator.page_size = 25
            paginator.max_page_size = 50
            page = paginator.paginate_queryset(rows, request)
            response = paginator.get_paginated_response(page)
            response.data.update({
                "workspace": context.metadata(),
                "summary": {severity: counts[severity] for severity in SEVERITIES},
                "coverage": {"limit_per_source": SAMPLE, "truncated_entity_types": sorted(projection.truncated),
                             "independent_switching_authority": "REQUIRES_FULL_SOURCE_ASSESSMENT"},
                "scheduling": projection.scheduling,
            })
            if request.query_params.get("overview") == "true":
                from .incident_views import incident_overview

                response.data["integration_health"] = incident_overview(company, context, request.user)
            response["Cache-Control"] = "private, no-store"
            return response
