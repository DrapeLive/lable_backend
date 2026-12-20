import json
from copy import deepcopy
from uuid import UUID, uuid4
from unittest import skipUnless
from unittest.mock import patch

from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ValidationError as ApiValidationError
from rest_framework.test import APIClient

from apps.tally.catalogue_test_fixtures import size_chart
from apps.agents.models import Agent, AgentItem
from apps.business.datasets import advance_workspace_revision, operating_context
from apps.business.historical_ownership import canonical_digest
from apps.business.models import Brand, CommercialDataset
from apps.business.test_commercial_relationships import accounting_fixture, bind
from apps.business.test_dataset_operating_context import user
from apps.business.test_phase_one_cutover import headers
from apps.customers.models import Customer
from apps.items.models import Item, ItemVariant, ItemVariantSize
from apps.orders.models import DispatchInvoice, Order, OrderItem
from apps.sync.tickets import issue_ticket, resolve_ticket

from .activation import (
    ACTIVATED, activate_destination, authorize_activation, authorize_activation_recovery, destination_readiness,
    pause_activation_recovery, verify_activation,
)
from .company_lifecycle import (
    authorize_disconnection, authorize_preparation, begin_preparation, finish_preparation, pause_disconnection,
    retire_connection,
)
from .models import (
    TallyAgent, TallyAgentGroupAssignment, TallyCompanyConnection, TallyCustomerOutstanding, TallyInvoiceSyncJob,
    TallyLedger, TallyLedgerGroup, TallyManagementAudit, TallyOutstandingSnapshot, TallySyncRun, TallyVoucher,
)
from .operating_scope import accounting, operational_connections
from .services import enqueue_dispatch_invoice
from . import test_company_lifecycle as fixtures


@skipUnless(connection.vendor == "postgresql", "requires PostgreSQL lifecycle and continuity guards")
@override_settings(TALLY_SYNTHETIC_LIFECYCLE_ENABLED=True, SECURE_SSL_REDIRECT=False)
class ActivationFixture(TransactionTestCase):
    create_financial_history = True
    race = fixtures.CompanyLifecycleTests.race
    observe = fixtures.CompanyLifecycleTests.observe
    admin_api = fixtures.CompanyLifecycleTests.admin_api
    connector_api = fixtures.CompanyLifecycleTests.connector_api

    def setUp(self):
        self.brand = Brand.objects.create(name="Synthetic lifecycle tenant")
        self.admin = user(self.brand, "activation-admin")
        self.agent = Agent.objects.create(user=user(self.brand, "activation-agent", role="AGENT"))
        self.a, self.first, proof = accounting_fixture(self.brand)
        self.first.name = "Shared company label"
        self.first.save(update_fields=["name"])
        self.token = self.first.agent.issue_token()
        self.first.agent.save()
        bind(self.brand, self.a, self.first, proof)
        CommercialDataset.objects.filter(pk=self.a.pk).update(status="ACTIVE")
        advance_workspace_revision(tenant=self.brand, expected_revision=0)
        self.group_id, self.ledger_id = str(uuid4()), str(uuid4())
        self.group = TallyLedgerGroup.objects.create(
            company=self.brand, connection=self.first, external_id=self.group_id,
            name="Sundry Debtors", path="Sundry Debtors",
        )
        self.ledger = TallyLedger.objects.create(
            company=self.brand, connection=self.first, external_id=self.ledger_id,
            name="A Buyer", parent_group=self.group, is_customer=True, party_type="CUSTOMER",
        )
        self.customer = Customer.objects.create(
            company=self.brand, dataset=self.a, source="TALLY", tally_ledger=self.ledger,
            tally_ancestry=[self.group.pk], name="A Buyer", agent=self.agent, import_status="ACTIVE",
            tally_synced_at=timezone.now(),
        )
        self.ledger.customer = self.customer
        self.ledger.save(update_fields=["customer"])
        self.assignment = TallyAgentGroupAssignment.objects.create(company=self.brand, group=self.group, agent=self.agent)
        self.order = Order.objects.create(customer=self.customer, dataset=self.a, status="DISPATCHED")
        self.draft = Order.objects.create(customer=self.customer, dataset=self.a, status="DRAFT", draft_workspace_revision=1)
        invoice = DispatchInvoice.objects.create(customer=self.customer, dataset=self.a, original_order=self.order,
            dispatch_order=self.order, invoice_number="SYNTHETIC-3C", sequence=1, dispatched_at=timezone.now(),
            item_snapshot=[{"name": "Synthetic stock", "quantity": 1}])
        snapshot = {"invoice_id": invoice.pk, "connection_id": self.first.pk, "ledger_id": self.ledger.pk,
                    "original_order_id": self.order.pk, "dispatch_order_id": self.order.pk,
                    "customer_id": self.customer.pk, "tally_company_guid": str(proof.guid)}
        DispatchInvoice.objects.filter(pk=invoice.pk).update(
            approved_tally_snapshot=snapshot, review_status="APPROVED", approved_at=timezone.now(),
        )
        self.invoice = DispatchInvoice.objects.get(pk=invoice.pk)
        self.job = TallyInvoiceSyncJob.objects.create(
            company=self.brand, connection=self.first, workspace_revision=1, invoice=self.invoice, order=self.order,
            customer=self.customer, ledger=self.ledger, idempotency_key="3c-archived-job",
            invoice_snapshot=snapshot, status="VALIDATION_ONLY",
        )
        item = Item.objects.create(brand=self.brand, name="Inventory sample", price="25.00", item_type=size_chart(self.brand, 'Shirts'))
        self.variant = ItemVariant.objects.create(item=item, image="synthetic/fixture.jpg")
        self.stock = ItemVariantSize.objects.create(item_variant=self.variant, size="38", stock=37)
        self.permanent = AgentItem.objects.create(agent=self.agent, variant=self.variant)
        if self.create_financial_history:
            self.balance, run = self.outstanding(self.first, self.ledger, 1, 37)
            self.voucher = TallyVoucher.objects.create(company=self.brand, connection=self.first, sync_run=run,
                                                      external_id="synthetic-retained-voucher")

    def outstanding(self, technical, ledger, revision, amount):
        run = TallySyncRun.objects.create(company=self.brand, connection=technical,
            source_snapshot_at=timezone.now(), status="COMPLETED", workspace_revision=revision)
        snapshot = TallyOutstandingSnapshot.objects.create(company=self.brand, connection=technical, sync_run=run,
            snapshot_at=timezone.now(), status="COMPLETE")
        return TallyCustomerOutstanding.objects.create(company=self.brand, snapshot=snapshot, ledger=ledger,
            signed_balance=amount, last_synced_at=timezone.now()), run

    def retire_current(self, technical, revision, **options):
        challenge = self.observe(technical, self.admin, technical.agent, UUID(technical.external_id))
        grant = authorize_disconnection(
            brand_id=self.brand.pk, actor_id=self.admin.pk, connection_id=technical.pk, expected_revision=revision,
            challenge_id=challenge, reason="Synthetic lifecycle", drain_reference="Mock workers settled", **options,
        )
        pause_disconnection(authorization=grant, actor_id=self.admin.pk)
        return retire_connection(authorization=grant, actor_id=self.admin.pk)

    def prepare(self, retired, proposed_guid=None, name="Shared company label"):
        grant = authorize_preparation(
            brand_id=self.brand.pk, actor_id=self.admin.pk, retirement_operation_id=retired["operation_id"],
            expected_revision=retired["workspace_revision"], mode="TALLY" if proposed_guid else "STANDALONE",
            name=name, expected_guid=proposed_guid,
        )
        enrolled = begin_preparation(authorization=grant, actor_id=self.admin.pk)
        if proposed_guid is None:
            return enrolled, None, grant
        result = self.connector_api(enrolled["connector_token"]).post(
            f"/api/tally/connector/identity-challenges/{enrolled['challenge_id']}/",
            {"observed_guid": str(proposed_guid), "observed_company": name, "payload_sha256": "a" * 64},
            format="json",
        )
        self.assertEqual(result.status_code, 201, result.data)
        return finish_preparation(authorization=grant, actor_id=self.admin.pk), enrolled["connector_token"], grant

    def projection(self, preparation, *, restore=False):
        group = self.group_id if restore else str(uuid4())
        ledger = self.ledger_id if restore else str(uuid4())
        return {
            "challenge_id": preparation["challenge_id"], "complete": True,
            "groups": [{"guid": group, "name": "Sundry Debtors", "parent_guid": None}],
            "ledgers": [{"guid": ledger, "name": "A Buyer", "group_guid": group, "is_customer": True}],
        }

    def scope(self, preparation, projection=None, **extra):
        return {
            "actor_id": self.admin.pk, "brand_id": self.brand.pk, "preparation_id": preparation["operation_id"],
            "retirement_id": preparation["retirement_operation_id"], "revision": preparation["workspace_revision"],
            "dataset_id": preparation["destination_dataset_id"],
            "purpose": "RESTORE" if preparation["outcome"] == "ARCHIVED" else "ACTIVATE",
            "projection": projection, **extra,
        }

    def activate(self, grant, projection=None, purpose="ACTIVATE"):
        return activate_destination(authorization=grant, actor_id=self.admin.pk, purpose=purpose, projection=projection)

    def register(self, technical):
        reg = self.admin_api().post("/api/tally/registration-keys/", {"external_id": technical.external_id},
                                    format="json", **headers(self.brand))
        self.assertEqual(reg.status_code, 201, reg.data)
        result = APIClient(REMOTE_ADDR="192.0.2.55").post("/api/tally/agents/register/", {
            "agent_identifier": reg.data["agent_identifier"], "registration_key": reg.data["registration_key"],
            "tally_company_identifier": technical.external_id,
        }, format="json")
        self.assertEqual(result.status_code, 200, result.data)
        return result.data["token"]


class ActivationTests(ActivationFixture):
    def test_end_to_end_a_to_b_to_a_and_repeat_restore(self):
        split = Order.objects.create(customer=self.customer, dataset=self.a, split_from=self.order, status="DISPATCHED")
        pending = Order.objects.create(customer=self.customer, dataset=self.a, agent=self.agent,
                                       split_from=self.order, status="PENDING")
        item = self.variant.item
        item.refresh_from_db()
        reserved_line = OrderItem.objects.create(order=pending, item=item, variant=self.variant, quantity=2,
                                                 packed_quantity=1, stock_reserved=True)
        permanent_before = (item.pk, item.price, item.size_chart_key, self.variant.qr_code, self.variant.image.name)
        item_hash = canonical_digest(self.invoice.item_snapshot)
        old_headers = headers(self.brand)
        ticket = issue_ticket(self.admin)
        retired_a = self.retire_current(self.first, 1, archive_open_orders=True)
        self.assertEqual(retired_a["retained_open_order_ids"], sorted([self.draft.pk, pending.pk]))
        self.assertEqual(retired_a["workspace_revision"], 2)
        prep_b, token_b, _ = self.prepare(retired_a, uuid4())
        projection_b = self.projection(prep_b)
        scope_b = self.scope(prep_b, projection_b)
        grant_b = authorize_activation(**scope_b)
        self.assertFalse(operating_context(self.brand.pk).available)
        self.assertEqual(self.connector_api(token_b).get("/api/tally/connector/invoice-sync/").status_code, 401)
        self.assertEqual(self.admin_api().get(f"/api/customers/{self.customer.pk}/").status_code, 404)
        activated_b = self.activate(grant_b, projection_b)
        self.assertEqual(self.activate(grant_b, projection_b), activated_b)
        self.assertEqual(activated_b["workspace_revision"], 3)
        b = CommercialDataset.objects.get(pk=activated_b["dataset_id"])
        tech_b = operational_connections(self.brand.pk).get()
        customer_b = Customer.objects.get(dataset=b)
        self.assertNotEqual(customer_b.pk, self.customer.pk)
        self.assertEqual(self.admin_api().get(f"/api/orders/{self.order.pk}/").status_code, 404)
        self.assertEqual(self.admin_api().get(f"/api/orders/{pending.pk}/").status_code, 404)
        self.assertTrue(OrderItem.objects.get(pk=reserved_line.pk).stock_reserved)
        self.assertEqual(ItemVariantSize.objects.get(pk=self.stock.pk).stock, 37)
        self.assertEqual(self.connector_api(token_b).get("/api/tally/connector/workspace/").status_code, 401)
        self.assertIsNone(resolve_ticket(ticket))
        self.assertEqual(self.admin_api().patch(f"/api/customers/{self.customer.pk}/", {"name": "Stale"},
                                               format="json", **old_headers).status_code, 409)
        registered_b = self.register(tech_b)
        self.assertEqual(self.connector_api(registered_b).get("/api/tally/connector/workspace/").status_code, 200)
        tech_b.refresh_from_db()
        retired_b = self.retire_current(tech_b, 3)
        self.assertEqual(retired_b["workspace_revision"], 4)
        restore_a, prep_token, _ = self.prepare(retired_b, self.a.verified_tally_company_guid, name="Renamed A")
        projection_a = self.projection(restore_a, restore=True)
        scope_a = self.scope(restore_a, projection_a)
        reviewed = destination_readiness(**scope_a)
        self.assertEqual(reviewed["missing_category_mappings"], ["Shirts"])
        rejected = []
        cases = {
            "missing_ledger": {**projection_a, "ledgers": []},
            "ambiguous_ledger": {**projection_a, "ledgers": projection_a["ledgers"] * 2},
            "missing_group": {**projection_a, "groups": [], "ledgers": []},
            "different_capture": {**projection_a, "challenge_id": str(uuid4())},
        }
        for label, capture in cases.items():
            with self.assertRaises(ValidationError) as result:
                authorize_activation(**{**scope_a, "projection": capture})
            rejected.append({"scenario": label, "reason": result.exception.messages[0]})
        grant_a = authorize_activation(**scope_a)
        restored_a = self.activate(grant_a, projection_a, "RESTORE")
        self.assertEqual(restored_a["workspace_revision"], 5)
        self.assertEqual(restored_a["dataset_id"], self.a.pk)
        current = operational_connections(self.brand.pk).get()
        self.assertEqual(current.pk, restore_a["destination_connection_id"])
        self.assertEqual(current.dataset_id, self.a.pk)
        self.customer.refresh_from_db()
        self.ledger.refresh_from_db()
        self.assertEqual(self.ledger.customer_id, self.customer.pk)
        self.assertEqual(self.customer.tally_ledger.connection_id, current.pk)
        self.assertEqual(self.customer.tally_ledger.external_id, self.ledger_id)
        self.assertEqual(Customer.objects.filter(dataset=self.a).count(), 1)
        self.assertEqual(self.admin_api().get(f"/api/customers/{self.customer.pk}/").status_code, 200)
        self.assertEqual(self.admin_api().get(f"/api/customers/{customer_b.pk}/").status_code, 404)
        self.assertEqual(DispatchInvoice.objects.get(pk=self.invoice.pk).approved_tally_snapshot, self.invoice.approved_tally_snapshot)
        self.assertEqual(Order.objects.get(pk=self.order.pk).dataset_id, self.a.pk)
        self.assertEqual(Order.objects.get(pk=self.draft.pk).draft_workspace_revision, 1)
        self.assertEqual(TallyInvoiceSyncJob.objects.get(pk=self.job.pk).ledger_id, self.ledger.pk)
        self.assertEqual(TallyVoucher.objects.get(pk=self.voucher.pk).connection_id, self.first.pk)
        self.assertEqual(ItemVariantSize.objects.get(pk=self.stock.pk).stock, 37)
        self.assertEqual(AgentItem.objects.get(pk=self.permanent.pk).variant_id, self.variant.pk)
        self.assertEqual(self.customer.agent_id, self.agent.pk)
        restored_assignment = TallyAgentGroupAssignment.objects.get(group__connection=current)
        self.assertEqual(restored_assignment.agent_id, self.agent.pk)
        self.assertEqual(TallyAgentGroupAssignment.objects.get(pk=self.assignment.pk).group_id, self.group.pk)
        self.assertEqual(self.connector_api(prep_token).get("/api/tally/connector/workspace/").status_code, 401)
        with self.assertRaisesMessage(ApiValidationError, "historical technical connection"):
            enqueue_dispatch_invoice(self.invoice, source="MANUAL", connection=current)
        with self.assertRaises(IntegrityError), transaction.atomic():
            Customer.objects.filter(pk=self.customer.pk).update(tally_ledger=self.ledger)
        with self.assertRaises(IntegrityError), transaction.atomic():
            TallyCompanyConnection.objects.filter(pk=self.first.pk).update(retired_at=None, is_enabled=True)

        balance, _ = self.outstanding(current, self.customer.tally_ledger, 5, 41)
        self.assertEqual(list(accounting(TallyCustomerOutstanding.objects.all(), self.brand)
                              .values_list("pk", "signed_balance")), [(balance.pk, 41)])
        old_ledger = self.customer.tally_ledger_id
        observations = {
            "workspace_revisions": {"A_active": 1, "A_retired": retired_a["workspace_revision"],
                "B_prepared": prep_b["workspace_revision"], "B_active": activated_b["workspace_revision"],
                "B_retired": retired_b["workspace_revision"], "A_restored": restored_a["workspace_revision"]},
            "datasets": {"A": {"dataset_id": self.a.pk, "company_guid": str(self.a.verified_tally_company_guid)},
                         "B": {"dataset_id": b.pk, "company_guid": str(b.verified_tally_company_guid)}},
            "connections": {"A_retired": self.first.pk, "B_retired": tech_b.pk, "A_operational": current.pk},
            "preserved": {"customer_id": self.customer.pk, "order_id": self.order.pk, "invoice_id": self.invoice.pk,
                          "invoice_snapshot_sha256": canonical_digest(self.invoice.approved_tally_snapshot),
                          "job_id": self.job.pk, "voucher_id": self.voucher.pk, "stock_before": 37, "stock_after": 37,
                          "variant_id": self.variant.pk, "agent_id": self.agent.pk, "permanent_assignment_id": self.permanent.pk},
            "ledger_continuity": restored_a["continuity"],
            "group_assignments": {"historical_id": self.assignment.pk, "operational_id": restored_assignment.pk},
            "audit_operations": {"A_retired": retired_a["operation_id"], "B_activated": activated_b["operation_id"],
                                  "B_retired": retired_b["operation_id"], "A_restored": restored_a["operation_id"]},
            "rejected_restoration_examples": rejected,
        }
        self.register(current)
        current.refresh_from_db()
        next_retired = self.retire_current(current, 5, archive_open_orders=True)
        prep, _, _ = self.prepare(next_retired, self.a.verified_tally_company_guid, name="Renamed A again")
        capture = self.projection(prep, restore=True)
        again = self.activate(authorize_activation(**self.scope(prep, capture)), capture, "RESTORE")
        self.customer.refresh_from_db()
        self.assertEqual((again["workspace_revision"], self.customer.dataset_id), (7, self.a.pk))
        self.assertNotEqual(self.customer.tally_ledger_id, old_ledger)
        self.assertEqual(Customer.objects.filter(dataset=self.a).count(), 1)
        item.refresh_from_db()
        self.variant.refresh_from_db()
        self.invoice.refresh_from_db()
        self.assertEqual((item.pk, item.price, item.size_chart_key, self.variant.qr_code, self.variant.image.name), permanent_before)
        self.assertEqual(Order.objects.get(pk=split.pk).split_from_id, self.order.pk)
        self.assertEqual(canonical_digest(self.invoice.item_snapshot), item_hash)
        print("PHASE3C_EXAMPLE " + json.dumps(observations, sort_keys=True))
        observations["workspace_revisions"].update(A_retired_again=next_retired["workspace_revision"],
                                                   A_restored_again=again["workspace_revision"])
        observations["connections"].update(A_second_retired=current.pk,
                                           A_final_operational=again["destination_connection_id"])
        observations["repeated_ledger_continuity"] = again["continuity"]
        observations["audit_operations"].update(A_retired_again=next_retired["operation_id"],
                                                A_restored_again=again["operation_id"])
        observations["preserved"].update(
            item_id=item.pk, selling_price=str(item.price), category=item.size_chart_key, qr_code=str(self.variant.qr_code),
            image=self.variant.image.name, split_order_id=split.pk, split_from_id=self.order.pk,
            item_snapshot_sha256=item_hash, invoice_number=self.invoice.invoice_number, user_id=self.agent.user_id,
        )
        print("PHASE3D_FULL_LIFECYCLE " + json.dumps(observations, sort_keys=True))

    def test_standalone_and_competing_activation(self):
        retired = self.retire_current(self.first, 1)
        prep, _, _ = self.prepare(retired, name="Explicit standalone")
        another, _, _ = self.prepare(retired, name="Competing standalone")
        first = authorize_activation(**self.scope(prep))
        second = authorize_activation(**self.scope(another))
        def competing():
            try:
                self.activate(second)
            except ValidationError as exc:
                return exc.messages[0]
        activated, denied = self.race(lambda: self.activate(first), competing)
        self.assertIn("closed workspace", denied)
        self.assertEqual(self.activate(first), activated)
        self.assertEqual(activated["workspace_revision"], 3)
        self.assertEqual(operating_context(self.brand.pk).mode, "STANDALONE")
        self.assertFalse(operational_connections(self.brand.pk).exists())
        response = self.admin_api().post("/api/customers/", {"name": "Standalone buyer"},
                                         format="json", **headers(self.brand))
        self.assertEqual(response.status_code, 201, response.data)
        with self.assertRaises(ValidationError):
            authorize_disconnection(brand_id=self.brand.pk, actor_id=self.admin.pk, connection_id=self.first.pk,
                                    expected_revision=3, challenge_id=uuid4(), reason="Not a Tally source",
                                    drain_reference="Mock workers settled")

    def test_authority_scope_staleness_and_credential_refresh(self):
        retired = self.retire_current(self.first, 1)
        prep, token, prep_grant = self.prepare(retired, uuid4())
        capture = self.projection(prep)
        scope = self.scope(prep, capture)
        other = Brand.objects.create(name="Other Brand")
        alien = user(other, "activation-alien")
        with self.assertRaises(PermissionDenied):
            authorize_activation(**{**scope, "actor_id": alien.pk})
        with self.assertRaises(ValidationError):
            authorize_activation(**{**scope, "dataset_id": self.a.pk})
        with self.assertRaises(PermissionDenied):
            self.activate(prep_grant, capture)
        with self.assertRaises(ValidationError):
            authorize_activation(**{**scope, "revision": 1})
        grant = authorize_activation(**scope)
        self.assertEqual(self.connector_api(token).get("/api/tally/connector/workspace/").status_code, 200)
        with self.settings(TALLY_SYNTHETIC_LIFECYCLE_ENABLED=False), self.assertRaises(PermissionDenied):
            self.activate(grant, capture)
        other_capture = deepcopy(capture)
        other_capture["ledgers"][0]["name"] = "Altered capture"
        with self.assertRaisesMessage(ValidationError, "stale"):
            self.activate(grant, other_capture)
        with patch("django.core.signing.time.time", return_value=timezone.now().timestamp() + 601):
            with self.assertRaisesMessage(PermissionDenied, "expired"):
                self.activate(grant, capture)
        technical = TallyCompanyConnection.objects.get(pk=prep["destination_connection_id"])
        connector = technical.agent
        connector.issue_token()
        connector.save()
        with self.assertRaisesMessage(ValidationError, "fresh identity"):
            self.activate(grant, capture)
        self.assertEqual(operating_context(self.brand.pk).revision, 2)

    def test_post_commit_failed_verification_recovery_retains_newer_drafts(self):
        retired = self.retire_current(self.first, 1)
        prep, _, _ = self.prepare(retired, uuid4())
        capture = self.projection(prep)
        activation = self.activate(authorize_activation(**self.scope(prep, capture)), capture)
        customer = Customer.objects.get(dataset_id=activation["dataset_id"])
        draft = Order.objects.create(customer=customer, dataset_id=activation["dataset_id"], status="DRAFT",
                                     draft_workspace_revision=3)
        scope = {"actor_id": self.admin.pk, "brand_id": self.brand.pk, "operation_id": activation["operation_id"]}
        self.assertTrue(verify_activation(**scope)["connection_matches"])
        TallyCompanyConnection.objects.filter(pk=activation["destination_connection_id"]).update(is_enabled=False)
        self.assertFalse(verify_activation(**scope)["connection_matches"])
        recovery = authorize_activation_recovery(**scope, reason="Synthetic verification failure")
        result = pause_activation_recovery(authorization=recovery, actor_id=self.admin.pk)
        self.assertEqual(result["workspace_revision"], 3)
        self.assertEqual(Order.objects.get(pk=draft.pk).draft_workspace_revision, 3)
        self.assertEqual(self.admin_api().post(f"/api/orders/{draft.pk}/place-order/", {}, format="json",
                                             **headers(self.brand)).status_code, 409)
        self.assertEqual(operating_context(self.brand.pk).dataset_id, activation["dataset_id"])
        print("PHASE3D_RECOVERY " + json.dumps({
            "activation_operation_id": activation["operation_id"], "recovery_operation_id": result["operation_id"],
            "revision_before": activation["workspace_revision"], "revision_after": result["workspace_revision"],
            "preserved_draft_id": draft.pk, "preserved_draft_revision": draft.draft_workspace_revision,
        }, sort_keys=True))

    def test_restoration_failures_rollback_binding_group_ledger_credential_and_audit(self):
        retired = self.retire_current(self.first, 1)
        prep, token, _ = self.prepare(retired, self.a.verified_tally_company_guid, name="Renamed A")
        capture = self.projection(prep, restore=True)
        grant = authorize_activation(**self.scope(prep, capture))
        technical = TallyCompanyConnection.objects.get(pk=prep["destination_connection_id"])
        for fault in (
            patch("apps.tally.activation.bind_verified_connection", side_effect=RuntimeError("synthetic fault")),
            patch.object(TallyAgentGroupAssignment.objects, "get_or_create", side_effect=RuntimeError("synthetic fault")),
            patch.object(TallyLedger, "save", side_effect=RuntimeError("synthetic fault")),
            patch.object(TallyAgent, "save", side_effect=RuntimeError("synthetic fault")),
            patch("apps.tally.activation._record", side_effect=RuntimeError("synthetic fault")),
        ):
            with fault, self.assertRaisesMessage(RuntimeError, "synthetic fault"):
                self.activate(grant, capture, "RESTORE")
            technical.refresh_from_db()
            self.customer.refresh_from_db()
            self.a.refresh_from_db()
            self.assertIsNone(technical.dataset_id)
            self.assertTrue(technical.agent.is_preparation_only)
            self.assertTrue(technical.agent.check_token(token))
            self.assertFalse(TallyLedger.objects.filter(connection=technical).exists())
            self.assertEqual(self.customer.tally_ledger_id, self.ledger.pk)
            self.assertEqual((self.a.status, operating_context(self.brand.pk).revision), ("ARCHIVED", 2))
            self.assertFalse(TallyManagementAudit.objects.filter(company=self.brand, action=ACTIVATED).exists())
        with patch("apps.tally.activation._publish_mock", return_value=[]):
            with self.assertRaisesMessage(ValidationError, "preservation"):
                self.activate(grant, capture, "RESTORE")
        self.assertEqual(operating_context(self.brand.pk).revision, 2)
        first, replay = self.race(lambda: self.activate(grant, capture, "RESTORE"),
                                  lambda: self.activate(grant, capture, "RESTORE"))
        self.assertEqual(first, replay)
        self.assertNotIn("connector_token", first)
