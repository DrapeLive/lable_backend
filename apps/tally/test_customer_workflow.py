from django.test import override_settings
from django.utils import timezone
from django.core.management import call_command
from rest_framework import status
from io import StringIO
from apps.customers.models import Customer
from apps.orders.models import Order
from apps.tally.models import TallyAgent, TallyLedger, TallyLedgerGroup, TallyAgentGroupAssignment, TallyManagementAudit, TallyCompanyConnection
from apps.tally import gst
from .tests import TallyTestBase
from .customer_workflow import authorized_customers


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class TallyCustomerWorkflowTests(TallyTestBase):
    def sync(self, group="g-north", name="Imported party", gstin="", total=1, finalize=True):
        self.agent_credentials()
        response = self.start_sync(timezone.now(), total=total)
        self.assertEqual(response.status_code, 201, response.data)
        sync_id = response.data["sync_id"]
        groups = self.standard_groups() + [{"external_id": "credit", "name": "Sundry Creditors"}]
        response = self.upload_groups(sync_id, groups)
        self.assertEqual(response.status_code, 200, response.data)
        ledger = self.ledger(name=name, group=group)
        ledger["gstin"] = gstin
        response = self.upload_ledgers(sync_id, 0, [ledger])
        self.assertEqual(response.status_code, 200, response.data)
        if finalize:
            response = self.finalize(sync_id)
            self.assertEqual(response.status_code, 200, response.data)
        return sync_id

    def assign(self, group="g-root", agent=None, confirm=False):
        self.admin_credentials()
        return self.client.post("/api/tally/assignments/", {"group": TallyLedgerGroup.objects.get(
            connection=self.connection, external_id=group).pk, "agent": (agent or self.agent).pk,
            "confirm_change": confirm}, format="json")

    def imported(self):
        return Customer.objects.get(source="TALLY", company=self.company)

    def test_sync_identity_no_gstin_and_no_name_merge(self):
        self.sync(name=self.customer.name)
        imported = self.imported()
        self.assertNotEqual(imported.pk, self.customer.pk)
        self.assertTrue(imported.is_active)
        self.assertEqual(imported.gst, "")
        self.assertEqual(imported.import_status, "ACTIVE")
        self.sync(name="Renamed in Tally")
        self.assertEqual(Customer.objects.filter(source="TALLY").count(), 1)
        imported.refresh_from_db()
        self.assertEqual(imported.name, "Renamed in Tally")
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.agent_id, self.agent.pk)
        self.assertTrue(self.customer.is_active)

    def test_direct_customer_and_supplier_exclusion(self):
        self.sync(group="g-root")
        self.assertEqual(self.imported().import_status, "ACTIVE")
        self.sync(group="credit")
        self.assertEqual(self.imported().import_status, "REVIEW")
        self.assertFalse(authorized_customers(self.agent_user).filter(source="TALLY").exists())

    def test_parent_assignment_nested_access_and_order_creation(self):
        self.sync()
        TallyCompanyConnection.objects.filter(pk=self.connection.pk).update(status="SYNCING")
        response = self.assign()
        self.assertEqual(response.status_code, 201, response.data)
        imported = self.imported()
        self.client.force_authenticate(self.agent_user)
        response = self.client.get("/api/customers/")
        self.assertIn(imported.pk, [c["id"] for c in response.data["results"]])
        response = self.client.post("/api/orders/", {"customer": imported.pk, "agent": self.other_agent.pk}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Order.objects.get(pk=response.data["id"]).agent_id, self.agent.pk)

    def test_unassigned_and_foreign_customer_orders_are_rejected(self):
        self.sync()
        self.client.force_authenticate(self.agent_user)
        response = self.client.post("/api/orders/", {"customer": self.imported().pk}, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        foreign = Customer.objects.create(name="Foreign", agent=self.other_agent)
        response = self.client.post("/api/orders/", {"customer": foreign.pk}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_admin_can_create_order_for_own_imported_customer(self):
        self.sync()
        self.admin_credentials()
        response = self.client.post("/api/orders/", {"customer": self.imported().pk, "agent": self.agent.pk}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        response = self.client.post("/api/orders/", {"customer": self.imported().pk, "agent": self.other_agent.pk}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_multiple_groups_same_agent_and_conflicting_inheritance(self):
        self.sync()
        self.assertEqual(self.assign().status_code, 201)
        self.assertEqual(self.assign("g-north").status_code, 201)
        # A second same-tenant agent cannot inherit the same customer silently.
        self.other_agent_user.brand = self.company
        self.other_agent_user.save()
        response = self.assign("g-north", self.other_agent, confirm=True)
        self.assertEqual(response.status_code, 409, response.data)
        self.assertEqual(TallyAgentGroupAssignment.objects.filter(company=self.company).count(), 2)

    def test_remove_assignment_and_historical_order_owner(self):
        self.sync()
        response = self.assign()
        imported = self.imported()
        order = Order.objects.create(customer=imported, agent=self.agent, created_by=self.agent_user)
        self.client.delete("/api/tally/assignments/%s/" % response.data["id"])
        self.assertFalse(authorized_customers(self.agent_user).filter(pk=imported.pk).exists())
        order.refresh_from_db()
        self.assertEqual(order.agent_id, self.agent.pk)
        self.assertEqual(order.customer_id, imported.pk)

    def test_failed_and_incomplete_sync_preserve_published_access(self):
        self.sync()
        self.assign()
        imported = self.imported()
        sync_id = self.sync(group="credit", name="Unpublished change", total=2, finalize=False)
        self.assertEqual(self.assign().status_code, 400)
        self.agent_credentials()
        response = self.finalize(sync_id)
        self.assertEqual(response.status_code, 400)
        imported.refresh_from_db()
        self.assertEqual(imported.name, "Imported party")
        self.assertEqual(imported.import_status, "ACTIVE")
        self.assertTrue(authorized_customers(self.agent_user).filter(pk=imported.pk).exists())
        from .services import agent_outstanding
        self.assertFalse(agent_outstanding(self.agent, self.company).exists())

    def test_customer_group_move_recalculates_without_rewriting_order(self):
        self.sync()
        self.assign("g-north")
        imported = self.imported()
        order = Order.objects.create(customer=imported, agent=self.agent, created_by=self.agent_user)
        self.sync(group="g-root")
        self.assertFalse(authorized_customers(self.agent_user).filter(pk=imported.pk).exists())
        order.refresh_from_db()
        self.assertEqual(order.agent_id, self.agent.pk)

    def verify_replacement(self):
        self.sync()
        ledger = TallyLedger.objects.get(connection=self.connection, external_id="l-1")
        self.admin_credentials()
        response = self.client.post(f"/api/tally/ledgers/{ledger.pk}/link/",
            {"customer_id": self.customer.pk, "confirm_change": True}, format="json")
        self.assertEqual(response.status_code, 200, response.data)

    def preview(self):
        self.admin_credentials()
        response = self.client.get("/api/tally/customer-migration/", {"connection": self.connection.pk})
        self.assertEqual(response.status_code, 200, response.data)
        return response.data

    def execute(self, preview, confirm=True):
        return self.client.post("/api/tally/customer-migration/", {"connection": self.connection.pk,
            "confirm": confirm, "preview_token": preview["preview_token"]}, format="json")

    def test_migration_preview_confirmation_history_outstanding_and_rollback(self):
        self.verify_replacement()
        order = Order.objects.create(customer=self.customer, agent=self.agent, status="DISPATCHED")
        ledger = TallyLedger.objects.get(connection=self.connection)
        outstanding = list(ledger.outstanding_lines.values_list("pk", "signed_balance"))
        preview = self.preview()
        self.assertEqual(preview["legacy_customers_to_deactivate"], 1)
        self.assertEqual(preview["historical_orders_affected"], 1)
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.is_active)
        self.assertEqual(self.execute(preview, False).status_code, 400)
        response = self.execute(preview)
        self.assertEqual(response.status_code, 200, response.data)
        audit = response.data["audit"]
        self.assertEqual(self.execute(preview).data["audit"], audit)
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.is_active)
        self.assertEqual(list(ledger.outstanding_lines.values_list("pk", "signed_balance")), outstanding)
        order.refresh_from_db()
        self.assertEqual(order.customer_id, self.customer.pk)
        self.assertEqual(order.agent_id, self.agent.pk)
        self.assertEqual(self.client.get(f"/api/customers/{self.customer.pk}/").status_code, 200)
        response = self.client.post(f"/api/tally/customer-migration/{audit}/rollback/", {"confirm": True}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.is_active)

    def test_unverified_no_gstin_not_migrated_and_no_automatic_deactivation(self):
        self.sync(name=self.customer.name)
        preview = self.preview()
        self.assertEqual(preview["legacy_customers_to_deactivate"], 0)
        self.assertEqual(preview["cannot_safely_transition"], 1)
        self.customer.refresh_from_db()
        self.assertTrue(self.customer.is_active)

    def test_rollback_does_not_overwrite_later_assignment_or_state(self):
        self.verify_replacement()
        result = self.execute(self.preview())
        self.customer.agent = self.other_agent
        self.customer.save(update_fields=["agent"])
        response = self.client.post(f"/api/tally/customer-migration/{result.data['audit']}/rollback/", {"confirm": True}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn(self.customer.pk, response.data["skipped"])
        self.customer.refresh_from_db()
        self.assertFalse(self.customer.is_active)

    def test_migration_stale_preview_and_tenant_permissions(self):
        self.verify_replacement()
        preview = self.preview()
        self.customer.agent = None
        self.customer.save(update_fields=["agent"])
        self.assertEqual(self.execute(preview).status_code, 400)
        self.client.force_authenticate(self.other_admin)
        response = self.client.get("/api/tally/customer-migration/", {"connection": self.connection.pk})
        self.assertEqual(response.status_code, 404)
        self.client.force_authenticate(self.agent_user)
        self.assertEqual(self.client.get("/api/tally/customer-migration/", {"connection": self.connection.pk}).status_code, 403)

    def test_imports_and_group_assignments_are_tally_company_isolated(self):
        self.sync()
        self.assign()
        self.client.force_authenticate(self.other_admin)
        response = self.client.get("/api/tally/customer-groups/", {"connection": self.connection.pk})
        self.assertEqual(response.status_code, 404)
        self.assertFalse(authorized_customers(self.other_agent_user).filter(source="TALLY").exists())
        self.client.force_authenticate(None)
        self.admin_credentials()
        response = self.client.get("/api/tally/customer-groups/", {"connection": self.connection.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(len(response.data["results"]), 2)

    def test_same_identity_in_two_tally_connections_does_not_merge(self):
        self.sync(name="Same name")
        self.assign()
        original = self.connection
        original.is_enabled = False
        original.save(update_fields=["is_enabled"])
        self.connection = TallyCompanyConnection.objects.create(
            company=self.company, external_id="Other synthetic accounting company",
        )
        connector = TallyAgent.objects.create(connection=self.connection, name="Separate connector")
        self.token = connector.issue_token()
        connector.save()
        self.sync(name="Same name")
        self.assertEqual(Customer.objects.filter(source="TALLY", name="Same name").count(), 2)
        customers = list(Customer.objects.filter(source="TALLY").order_by("pk"))
        self.assertEqual([customer.tally_ledger.connection_id for customer in customers],
                         [original.pk, self.connection.pk])
        self.assertTrue(authorized_customers(self.agent_user).filter(pk=customers[0].pk).exists())
        self.assertFalse(authorized_customers(self.agent_user).filter(pk=customers[1].pk).exists())

    def test_missing_from_single_complete_sync_is_retained(self):
        self.sync()
        self.assign()
        imported = self.imported()
        self.agent_credentials()
        sync_id = self.start_sync(timezone.now(), total=0).data["sync_id"]
        self.upload_groups(sync_id, self.standard_groups())
        self.upload_ledgers(sync_id, 0, [])
        response = self.finalize(sync_id)
        self.assertEqual(response.status_code, 200, response.data)
        imported.refresh_from_db()
        self.assertTrue(imported.is_active)
        self.assertEqual(imported.import_status, "MISSING")
        self.assertTrue(authorized_customers(self.agent_user).filter(pk=imported.pk).exists())

    def test_cleared_gstin_is_published_without_changing_classification(self):
        self.sync(gstin="27AAPFU0939F1ZV")
        self.sync(gstin="")
        customer = self.imported()
        self.assertEqual(customer.gst, "")
        self.assertEqual(customer.import_status, "ACTIVE")

    def test_migration_row_locks_survive_agent_outer_join_on_postgres(self):
        # company_customers() outer-joins nullable company/agent; FOR UPDATE on it
        # used to raise FeatureNotSupported on PostgreSQL (execute + rollback locks).
        self.verify_replacement()
        Customer.objects.create(name="Other legacy", company=self.company, agent=self.agent)
        response = self.execute(self.preview())
        self.assertEqual(response.status_code, 200, response.data)
        response = self.client.post(
            f"/api/tally/customer-migration/{response.data['audit']}/rollback/",
            {"confirm": True}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertIn(self.customer.pk, response.data["restored"])

    def test_migration_reports_duplicate_gstin_conflicts(self):
        self.sync(gstin="27AAPFU0939F1ZV")
        self.customer.gst = "27AAPFU0939F1ZV"
        self.customer.save()
        Customer.objects.create(name="Different identity", company=self.company,
            agent=self.agent, gst=self.customer.gst)
        preview = self.preview()
        self.assertEqual(preview["identity_conflicts"], 2)
        self.assertEqual(preview["legacy_customers_to_deactivate"], 0)

    def test_customer_state_propagation_from_tally_ledger(self):
        """Customer state/state_code propagated from ledger on publish."""
        from apps.tally.customer_workflow import _propagate_customer_fields_from_ledger
        from apps.tally.models import TallyLedger
        ledger = TallyLedger(
            company=self.company, connection=self.connection,
            external_id="l-prop", name="Test Customer", gstin="",
            state="Maharashtra", gst_registration_type="Regular",
            country="IN", pincode="400001", pan="AAAAA0000A",
        )
        customer = Customer(company=self.company, source="TALLY", tally_ledger=ledger)
        _propagate_customer_fields_from_ledger(customer, ledger)
        self.assertEqual(customer.state, "Maharashtra")
        self.assertEqual(customer.state_code, gst.STATE_NAMES["Maharashtra"])
        self.assertEqual(customer.gst_registration_type, "REGULAR")
        self.assertEqual(customer.country, "IN")
        self.assertEqual(customer.pincode, "400001")
        self.assertEqual(customer.pan, "AAAAA0000A")
        self.assertEqual(customer.place_of_supply, "Maharashtra")
        self.assertEqual(customer.place_of_supply_code, gst.STATE_NAMES["Maharashtra"])

    def test_customer_state_propagation_does_not_overwrite_existing(self):
        """Existing verified customer values are not overwritten by ledger."""
        from apps.tally.customer_workflow import _propagate_customer_fields_from_ledger
        from apps.tally.models import TallyLedger
        ledger = TallyLedger(
            company=self.company, connection=self.connection,
            external_id="l-prop", name="Test Customer", gstin="",
            state="Karnataka", gst_registration_type="Composition",
            country="IN", pincode="560001", pan="BBBBB1111B",
        )
        customer = Customer(
            company=self.company, source="TALLY", tally_ledger=ledger,
            state="Maharashtra", state_code=gst.STATE_NAMES["Maharashtra"],
            gst_registration_type="REGULAR", country="IN", pincode="400001",
            pan="AAAAA0000A",
        )
        _propagate_customer_fields_from_ledger(customer, ledger)
        self.assertEqual(customer.state, "Maharashtra")
        self.assertEqual(customer.state_code, gst.STATE_NAMES["Maharashtra"])
        self.assertEqual(customer.gst_registration_type, "REGULAR")
        self.assertEqual(customer.pincode, "400001")
        self.assertEqual(customer.pan, "AAAAA0000A")

    def test_customer_state_unknown_state_name_left_empty(self):
        """Unknown state name from ledger leaves customer state empty for admin verification."""
        from apps.tally.customer_workflow import _propagate_customer_fields_from_ledger
        from apps.tally.models import TallyLedger
        ledger = TallyLedger(
            company=self.company, connection=self.connection,
            external_id="l-prop", name="Test Customer", gstin="",
            state="Not A Real State", gst_registration_type="Regular",
        )
        customer = Customer(company=self.company, source="TALLY", tally_ledger=ledger)
        _propagate_customer_fields_from_ledger(customer, ledger)
        self.assertEqual(customer.state, "")
        self.assertEqual(customer.state_code, "")

    def test_backfill_command_dry_run_reports_conflicts(self):
        """Backfill command dry-run reports updates and conflicts without applying."""
        from apps.tally.models import TallyLedger
        ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="l-backfill", name="Backfill Customer", gstin="",
            state="Maharashtra", gst_registration_type="Regular",
            country="IN", pincode="400001", pan="CCCCC2222C",
        )
        customer = Customer.objects.create(
            company=self.company, source="TALLY", tally_ledger=ledger,
            name="Backfill Customer", gst="",
        )
        out = StringIO()
        call_command("backfill_customer_gst_state", "--company", self.company.pk, "--connection", self.connection.pk, stdout=out)
        output = out.getvalue()
        self.assertIn("Records that would be updated: 1", output)
        self.assertIn("Dry-run complete", output)
        customer.refresh_from_db()
        self.assertEqual(customer.state, "")

    def test_backfill_command_apply_propagates_fields(self):
        """Backfill command with --apply commits propagated fields."""
        from apps.tally.models import TallyLedger
        ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="l-backfill2", name="Backfill Customer 2", gstin="",
            state="Maharashtra", gst_registration_type="Regular",
            country="IN", pincode="400001", pan="DDDDD3333D",
        )
        customer = Customer.objects.create(
            company=self.company, source="TALLY", tally_ledger=ledger,
            name="Backfill Customer 2", gst="",
        )
        out = StringIO()
        call_command("backfill_customer_gst_state", "--company", self.company.pk, "--connection", self.connection.pk, "--apply", stdout=out)
        output = out.getvalue()
        self.assertIn("Backfill applied successfully", output)
        customer.refresh_from_db()
        self.assertEqual(customer.state, "Maharashtra")
        self.assertEqual(customer.state_code, gst.STATE_NAMES["Maharashtra"])
        self.assertEqual(customer.gst_registration_type, "REGULAR")
        self.assertEqual(customer.country, "IN")
        self.assertEqual(customer.pincode, "400001")
        self.assertEqual(customer.pan, "DDDDD3333D")

    def test_backfill_command_conflict_detection(self):
        """Backfill command detects and reports conflicts without auto-resolving."""
        from apps.tally.models import TallyLedger
        ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="l-backfill3", name="Backfill Customer 3", gstin="",
            state="Karnataka", gst_registration_type="Composition",
            country="IN", pincode="560001", pan="EEEEE4444E",
        )
        customer = Customer.objects.create(
            company=self.company, source="TALLY", tally_ledger=ledger,
            name="Backfill Customer 3", gst="",
            state="Maharashtra", state_code=gst.STATE_NAMES["Maharashtra"],
            gst_registration_type="REGULAR", country="IN", pincode="400001",
            pan="AAAAA0000A",
        )
        out = StringIO()
        call_command("backfill_customer_gst_state", "--company", self.company.pk, "--connection", self.connection.pk, "--apply", stdout=out)
        output = out.getvalue()
        self.assertIn("CONFLICT", output)
        self.assertIn("state", output)
        self.assertIn("gst_registration_type", output)
        customer.refresh_from_db()
        self.assertEqual(customer.state, "Maharashtra")
        self.assertEqual(customer.gst_registration_type, "REGULAR")

    def test_backfill_country_normalizes_india_to_in(self):
        """Tally stores 'India' (full name) but Customer model expects 'IN' (ISO code)."""
        from apps.tally.models import TallyLedger
        ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="l-backfill4", name="Backfill Customer 4", gstin="",
            state="Tamil Nadu", gst_registration_type="Regular",
            country="India", pincode="600001", pan="FFFFF5555F",
        )
        customer = Customer.objects.create(
            company=self.company, source="TALLY", tally_ledger=ledger,
            name="Backfill Customer 4", gst="",
        )
        out = StringIO()
        call_command("backfill_customer_gst_state", "--company", self.company.pk, "--connection", self.connection.pk, "--apply", stdout=out)
        customer.refresh_from_db()
        self.assertEqual(customer.country, "IN")
        self.assertEqual(customer.state, "Tamil Nadu")

    def test_backfill_country_bharat_also_normalizes(self):
        """Tally may store 'Bharat' as country name."""
        from apps.tally.models import TallyLedger
        ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="l-backfill5", name="Backfill Customer 5", gstin="",
            state="Tamil Nadu", gst_registration_type="Regular",
            country="Bharat", pincode="600001", pan="GGGGG6666G",
        )
        customer = Customer.objects.create(
            company=self.company, source="TALLY", tally_ledger=ledger,
            name="Backfill Customer 5", gst="",
        )
        out = StringIO()
        call_command("backfill_customer_gst_state", "--company", self.company.pk, "--connection", self.connection.pk, "--apply", stdout=out)
        customer.refresh_from_db()
        self.assertEqual(customer.country, "IN")

    def test_backfill_place_of_supply_only_from_valid_state(self):
        """Place of supply should not be populated from misspelled state name."""
        from apps.tally.models import TallyLedger
        # Customer has misspelled state, ledger has correct state
        # Backfill should fill empty place_of_supply from VALIDATED state (ledger), 
        # not from existing misspelled customer.state
        ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="l-backfill6", name="Backfill Customer 6", gstin="",
            state="Kerala", gst_registration_type="Regular",
            country="IN", pincode="673585", pan="HHHHH7777H",
        )
        customer = Customer.objects.create(
            company=self.company, source="TALLY", tally_ledger=ledger,
            name="Backfill Customer 6", gst="",
            state="kerela", state_code="32"  # misspelled state, valid code
        )
        out = StringIO()
        call_command("backfill_customer_gst_state", "--company", self.company.pk, "--connection", self.connection.pk, "--apply", stdout=out)
        customer.refresh_from_db()
        # customer.state stays as is (kerela - not overwritten)
        self.assertEqual(customer.state, "kerela")
        # place_of_supply should NOT be set because existing "kerela" is not valid GST state
        self.assertEqual(customer.place_of_supply, "")

    def test_propagate_place_of_supply_from_valid_state(self):
        """Place of supply is populated from valid state name."""
        from apps.tally.models import TallyLedger
        ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="l-backfill7", name="Backfill Customer 7", gstin="",
            state="Kerala", gst_registration_type="Regular",
            country="IN", pincode="673585", pan="IIIII8888I",
        )
        customer = Customer.objects.create(
            company=self.company, source="TALLY", tally_ledger=ledger,
            name="Backfill Customer 7", gst="", state_code=gst.STATE_NAMES["Kerala"]
        )
        from apps.tally.customer_workflow import _propagate_customer_fields_from_ledger
        _propagate_customer_fields_from_ledger(customer, ledger)
        self.assertEqual(customer.place_of_supply, "Kerala")
        self.assertEqual(customer.place_of_supply_code, gst.STATE_NAMES["Kerala"])

    def test_backfill_invalid_state_blocks_place_of_supply_code(self):
        """Customer 1567 repro: invalid state 'kerela' with valid code must not
        gain a place_of_supply_code while the state conflict stays unresolved."""
        from apps.tally.models import TallyLedger
        ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="l-1567", name="Trends Repro", gstin="32AAAFX2362C1ZP",
            state="Kerala", gst_registration_type="Regular",
            country="India", pincode="673585",
        )
        customer = Customer.objects.create(
            company=self.company, source="TALLY", tally_ledger=ledger,
            name="Trends Repro", gst="32AAAFX2362C1ZP",
            state="kerela", state_code="32",
        )
        out = StringIO()
        call_command("backfill_customer_gst_state", "--company", self.company.pk,
                     "--connection", self.connection.pk, "--verbose", stdout=out)
        output = out.getvalue()
        self.assertIn("CONFLICT", output)
        self.assertNotIn("place_of_supply", output)
        customer.refresh_from_db()
        self.assertEqual(customer.place_of_supply, "")
        self.assertEqual(customer.place_of_supply_code, "")

    def test_backfill_existing_state_code_gstin_mismatch_is_conflict(self):
        """Existing customer state_code conflicting with GSTIN state is reported,
        and no place-of-supply values are proposed."""
        from apps.tally.models import TallyLedger
        ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="l-mismatch", name="Mismatch Customer", gstin="",
            state="Maharashtra",
        )
        customer = Customer.objects.create(
            company=self.company, source="TALLY", tally_ledger=ledger,
            name="Mismatch Customer", gst="09AAPCS1234A1ZX",
            state="Maharashtra", state_code="27",
        )
        out = StringIO()
        call_command("backfill_customer_gst_state", "--company", self.company.pk,
                     "--connection", self.connection.pk, "--verbose", stdout=out)
        output = out.getvalue()
        self.assertIn("[CONFLICT]", output)
        self.assertIn("state_code", output)
        self.assertNotIn("place_of_supply", output)
        customer.refresh_from_db()
        self.assertEqual(customer.place_of_supply_code, "")

    def test_backfill_ledger_state_conflicting_with_gstin_not_applied(self):
        """Ledger state whose GST code contradicts the customer GSTIN prefix is
        reported as a conflict and never written."""
        from apps.tally.models import TallyLedger
        ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="l-gstinconf", name="Gstin Conflict", gstin="09AAPCS1234A1ZX",
            state="Kerala",
        )
        customer = Customer.objects.create(
            company=self.company, source="TALLY", tally_ledger=ledger,
            name="Gstin Conflict", gst="09AAPCS1234A1ZX",
        )
        out = StringIO()
        call_command("backfill_customer_gst_state", "--company", self.company.pk,
                     "--connection", self.connection.pk, "--apply", stdout=out)
        self.assertIn("[CONFLICT]", out.getvalue())
        customer.refresh_from_db()
        self.assertEqual(customer.state, "")
        self.assertEqual(customer.state_code, "")

    def test_propagate_state_conflicting_with_gstin_left_empty(self):
        """_propagate_customer_fields_from_ledger skips state propagation that
        would contradict the customer GSTIN, including place of supply."""
        from apps.tally.customer_workflow import _propagate_customer_fields_from_ledger
        from apps.tally.models import TallyLedger
        ledger = TallyLedger(
            company=self.company, connection=self.connection,
            external_id="l-propgstin", name="Test Customer", gstin="09AAPCS1234A1ZX",
            state="Kerala",
        )
        customer = Customer(company=self.company, source="TALLY", tally_ledger=ledger,
            gst="09AAPCS1234A1ZX")
        _propagate_customer_fields_from_ledger(customer, ledger)
        self.assertEqual(customer.state, "")
        self.assertEqual(customer.state_code, "")
        self.assertEqual(customer.place_of_supply, "")
        self.assertEqual(customer.place_of_supply_code, "")
