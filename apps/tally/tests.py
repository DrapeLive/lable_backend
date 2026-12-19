import json
import uuid
from datetime import timedelta
from decimal import Decimal
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.test import override_settings
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import RefreshToken

from apps.tally.diagnostics import diagnostic
from apps.tally.services import _normalized_balance, sweep_stale_runs, run_timeout
from apps.tally.services import (
    accounting_config_readiness,
    auto_link_ledgers,
    group_party_types,
    upsert_voucher_types,
)

from apps.agents.models import Agent
from apps.business.models import Brand
from apps.customers.models import Customer
from apps.orders.models import Order
from apps.tally.models import (
    TallyAgent,
    TallyAgentGroupAssignment,
    TallyCompanyConnection,
    TallyConnectorApiKey,
    TallyCustomerOutstanding,
    TallyLedger,
    TallyLedgerGroup,
    TallyLedgerSyncJob,
    TallyManagementAudit,
    TallyOutstandingSnapshot,
    TallySyncRun,
    TallyVoucher,
    TallyStockMaster,
    TallyStockMasterConfiguration,
    TallyVoucherType,
    TallyUnitOfMeasure,
    TallyGstRate,
)

User = get_user_model()


def auth_header(user):
    refresh = RefreshToken.for_user(user)
    return {"HTTP_AUTHORIZATION": f"Bearer {refresh.access_token}"}


@override_settings(SECURE_SSL_REDIRECT=False)
class TallyTestBase(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.company = Brand.objects.create(
            name="Company A",
            phone="1",
            email="a@example.com",
            address_line1="A",
        )
        self.other_company = Brand.objects.create(
            name="Company B",
            phone="2",
            email="b@example.com",
            address_line1="B",
        )
        self.admin = User.objects.create_user(
            username="admin-a",
            email="admin-a@example.com",
            password="pass1234",
            role="ADMIN",
            brand=self.company,
        )
        self.other_admin = User.objects.create_user(
            username="admin-b",
            email="admin-b@example.com",
            password="pass1234",
            role="ADMIN",
            brand=self.other_company,
        )
        self.agent_user = User.objects.create_user(
            username="agent-a",
            email="agent-a@example.com",
            password="pass1234",
            role="AGENT",
            brand=self.company,
        )
        self.agent = Agent.objects.create(user=self.agent_user, contact="111")
        self.other_agent_user = User.objects.create_user(
            username="agent-b",
            email="agent-b@example.com",
            password="pass1234",
            role="AGENT",
            brand=self.other_company,
        )
        self.other_agent = Agent.objects.create(
            user=self.other_agent_user, contact="222"
        )
        self.customer = Customer.objects.create(
            name="Existing Customer",
            contact="333",
            agent=self.agent,
        )

        self.connection = TallyCompanyConnection.objects.create(
            company=self.company,
            external_id="Tally-A",
            name="Tally A",
            status="CONNECTED",
            accounting_config={"ledger_group": "Sundry Debtors"},
        )
        self.tally_agent = TallyAgent.objects.create(
            connection=self.connection, name="Agent A"
        )
        self.tally_agent.set_registration_key("reg-key-a")
        self.tally_agent.save()
        self.token = self.tally_agent.issue_token()
        self.tally_agent.save()

        self.other_connection = TallyCompanyConnection.objects.create(
            company=self.other_company,
            external_id="Tally-B",
            name="Tally B",
            status="CONNECTED",
        )
        self.other_tally_agent = TallyAgent.objects.create(
            connection=self.other_connection, name="Agent B"
        )
        self.other_token = self.other_tally_agent.issue_token()
        self.other_tally_agent.save()

    def agent_credentials(self, token=None):
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {token or self.token}"
        )

    def admin_credentials(self, user=None):
        self.client.credentials(**auth_header(user or self.admin))

    def start_sync(
        self,
        source,
        expected_batches=1,
        total=1,
        sync_id=None,
        expected_voucher_batches=0,
        total_voucher_count=0,
        sync_request_id=None,
    ):
        body = {
            "source_snapshot_at": source.isoformat(),
            "tally_company_identifier": self.connection.external_id,
            "expected_batches": expected_batches,
            "total_ledger_count": total,
            "expected_voucher_batches": expected_voucher_batches,
            "total_voucher_count": total_voucher_count,
        }
        if sync_id:
            body["sync_id"] = str(sync_id)
        if sync_request_id is not None:
            body["sync_request_id"] = sync_request_id
        return self.client.post("/api/tally/sync/start/", body, format="json")

    def upload_groups(self, sync_id, groups):
        return self.client.post(
            f"/api/tally/sync/{sync_id}/groups/",
            {"groups": groups},
            format="json",
        )

    def upload_ledgers(self, sync_id, batch_index, ledgers):
        return self.client.post(
            f"/api/tally/sync/{sync_id}/ledgers/",
            {"batch_index": batch_index, "ledgers": ledgers},
            format="json",
        )

    def upload_vouchers(self, sync_id, batch_index, vouchers):
        return self.client.post(
            f"/api/tally/sync/{sync_id}/vouchers/",
            {"batch_index": batch_index, "vouchers": vouchers},
            format="json",
        )

    def finalize(self, sync_id):
        return self.client.post(f"/api/tally/sync/{sync_id}/finalize/")

    def standard_groups(self):
        return [
            {
                "external_id": "g-root",
                "name": "Sundry Debtors",
                "path": "Sundry Debtors",
                "depth": 0,
            },
            {
                "external_id": "g-north",
                "name": "North",
                "parent_external_id": "g-root",
                "path": "Sundry Debtors/North",
                "depth": 1,
            },
        ]

    def ledger(self, external_id="l-1", name="Customer One", balance="100.00", group="g-root"):
        return {
            "external_id": external_id,
            "name": name,
            "group_external_id": group,
            "is_customer": True,
            "signed_closing_balance": balance,
        }

    def complete_sync(self, source, ledgers=None, *, sync_request_id=None):
        ledgers = ledgers or [self.ledger()]
        self.agent_credentials()
        started = self.start_sync(source, total=len(ledgers), sync_request_id=sync_request_id)
        self.assertEqual(started.status_code, status.HTTP_201_CREATED, started.data)
        sync_id = started.data["sync_id"]
        groups = self.upload_groups(sync_id, self.standard_groups())
        self.assertEqual(groups.status_code, status.HTTP_200_OK, groups.data)
        uploaded = self.upload_ledgers(sync_id, 0, ledgers)
        self.assertEqual(uploaded.status_code, status.HTTP_200_OK, uploaded.data)
        finished = self.finalize(sync_id)
        self.assertEqual(finished.status_code, status.HTTP_200_OK, finished.data)
        return sync_id


class ControlledTestImportTests(TallyTestBase):
    @override_settings(TALLY_TEST_IMPORT_ENABLED=False)
    def test_test_import_is_disabled_by_default(self):
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/invoice-sync/999999/test-import/",
            {"confirmation": True, "connection": self.connection.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("held", str(response.data).lower())

    @override_settings(TALLY_TEST_IMPORT_ENABLED=True)
    def test_production_connection_cannot_be_test_import_target(self):
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/invoice-sync/999999/test-import/",
            {"confirmation": True, "connection": self.connection.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("held", str(response.data).lower())


class LedgerSyncJobTests(TallyTestBase):
    def _request_job(self, **body):
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/ledger-sync/",
            {"customer": self.customer.id, **body},
            format="json",
        )
        self.client.credentials()
        return response

    def test_create_job_awaits_approval(self):
        response = self._request_job()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["status"], "AWAITING_APPROVAL")
        self.assertEqual(response.data["operation"], "CREATE")

    def test_duplicate_ledger_name_blocks_queueing(self):
        TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="dup-1",
            name="Existing Customer",
            is_customer=True,
        )
        response = self._request_job()
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["status"], "VALIDATION_REQUIRED")
        self.assertIn("duplicate_ledger_name", response.data["error_message"])
        self.admin_credentials()
        approved = self.client.post(
            f"/api/tally/ledger-sync/{response.data['id']}/approve/"
        )
        self.assertEqual(approved.status_code, status.HTTP_400_BAD_REQUEST)

    def test_resubmission_is_idempotent(self):
        first = self._request_job()
        second = self._request_job()
        self.assertEqual(first.data["id"], second.data["id"])

    def test_linked_customer_cannot_queue_update_job(self):
        ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="own-1",
            name="Existing Customer",
            is_customer=True,
            customer=self.customer,
        )
        response = self._request_job()
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
        self.assertFalse(TallyLedgerSyncJob.objects.filter(customer=self.customer).exists())
        ledger.refresh_from_db()
        self.assertEqual(ledger.customer_id, self.customer.id)

    def test_claim_requires_approval_and_report_enforces_readback_gate(self):
        job_id = self._request_job().data["id"]
        self.agent_credentials()
        empty = self.client.get("/api/tally/connector/ledger-sync/")
        self.assertIsNone(empty.data["job"])
        self.admin_credentials()
        approved = self.client.post(
            f"/api/tally/ledger-sync/{job_id}/approve/"
        )
        self.assertEqual(approved.status_code, status.HTTP_200_OK, approved.data)
        self.client.credentials()
        self.agent_credentials()
        from django.conf import settings
        original_outbound = settings.TALLY_OUTBOUND_WRITES_ENABLED
        original_ledger = settings.TALLY_LEDGER_WRITES_ENABLED
        settings.TALLY_OUTBOUND_WRITES_ENABLED = False
        settings.TALLY_LEDGER_WRITES_ENABLED = False
        try:
            claimed = self.client.get("/api/tally/connector/ledger-sync/")
            self.assertIsNotNone(claimed.data["job"])
            self.assertFalse(claimed.data["job"]["outbound_writes_enabled"])
            report_url = f"/api/tally/connector/ledger-sync/{job_id}/report/"
            no_readback = self.client.post(
                report_url, {"status": "SYNCED"}, format="json"
            )
            self.assertEqual(no_readback.status_code, status.HTTP_400_BAD_REQUEST)
            writes_disabled = self.client.post(
                report_url,
                {"status": "SYNCED", "tally_ledger_identifier": "guid-1"},
                format="json",
            )
            self.assertEqual(writes_disabled.status_code, status.HTTP_400_BAD_REQUEST)
            self.assertIn("held", str(writes_disabled.data).lower())
            validation_only = self.client.post(
                report_url, {"status": "VALIDATION_ONLY"}, format="json"
            )
            self.assertEqual(validation_only.status_code, status.HTTP_200_OK, validation_only.data)
            self.assertEqual(validation_only.data["status"], "VALIDATION_ONLY")
        finally:
            settings.TALLY_OUTBOUND_WRITES_ENABLED = original_outbound
            settings.TALLY_LEDGER_WRITES_ENABLED = original_ledger

    @override_settings(TALLY_OUTBOUND_WRITES_ENABLED=True)
    def test_unverified_report_and_manual_identifier_cannot_link_ledger(self):
        job_id = self._request_job().data["id"]
        self.admin_credentials()
        self.client.post(f"/api/tally/ledger-sync/{job_id}/approve/")
        self.client.credentials()
        self.agent_credentials()
        self.assertIsNotNone(
            self.client.get("/api/tally/connector/ledger-sync/").data["job"]
        )
        ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="guid-1",
            name="Existing Customer",
            is_customer=True,
        )
        reported = self.client.post(
            f"/api/tally/connector/ledger-sync/{job_id}/report/",
            {"status": "SYNCED", "tally_ledger_identifier": "guid-1"},
            format="json",
        )
        self.assertEqual(reported.status_code, status.HTTP_400_BAD_REQUEST, reported.data)
        ledger.refresh_from_db()
        self.assertIsNone(ledger.customer_id)
        TallyLedgerSyncJob.objects.filter(pk=job_id).update(status="UNKNOWN_OUTCOME")
        self.admin_credentials()
        reconciled = self.client.post(f"/api/tally/ledger-sync/{job_id}/reconcile/",
            {"matched": True, "tally_ledger_identifier": "guid-1"}, format="json")
        self.assertEqual(reconciled.status_code, 400, reconciled.data)
        self.assertEqual(TallyLedgerSyncJob.objects.get(pk=job_id).status, "UNKNOWN_OUTCOME")
        ledger.refresh_from_db()
        self.assertIsNone(ledger.customer_id)

    @override_settings(TALLY_TEST_IMPORT_ENABLED=False)
    def test_ledger_test_import_disabled_by_default(self):
        response = self._request_job(
            test_import=True,
            confirmation=True,
            connection=self.connection.id,
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("held", str(response.data).lower())

    @override_settings(TALLY_OUTBOUND_WRITES_ENABLED=True)
    def test_malformed_reports_are_rejected_and_exact_replay_is_idempotent(self):
        job_id = self._request_job().data["id"]
        self.admin_credentials()
        self.client.post(f"/api/tally/ledger-sync/{job_id}/approve/")
        self.client.credentials()
        self.agent_credentials()
        self.assertIsNotNone(
            self.client.get("/api/tally/connector/ledger-sync/").data["job"]
        )
        report_url = f"/api/tally/connector/ledger-sync/{job_id}/report/"
        self.assertEqual(
            self.client.post(report_url, {"status": "MAGIC"}, format="json").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        self.assertEqual(
            self.client.post(report_url, {"status": "SYNCED"}, format="json").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        synced = self.client.post(
            report_url, {"status": "SYNCED", "tally_ledger_identifier": "guid-9"},
            format="json",
        )
        self.assertEqual(synced.status_code, status.HTTP_400_BAD_REQUEST, synced.data)
        self.assertEqual(self.client.post(report_url, {"status": "VALIDATION_ONLY"}, format="json").status_code, 200)
        duplicate = self.client.post(
            report_url, {"status": "VALIDATION_ONLY"}, format="json",
        )
        self.assertEqual(duplicate.status_code, status.HTTP_200_OK)
        self.assertEqual(TallyLedgerSyncJob.objects.get(pk=job_id).actions.filter(action="CONNECTOR_RESULT").count(), 1)

    def test_expired_lease_sweeps_to_unknown_outcome_without_false_reconciliation(self):
        job_id = self._request_job().data["id"]
        self.admin_credentials()
        self.client.post(f"/api/tally/ledger-sync/{job_id}/approve/")
        self.client.credentials()
        self.agent_credentials()
        self.client.get("/api/tally/connector/ledger-sync/")
        TallyLedgerSyncJob.objects.filter(pk=job_id).update(
            claim_expires_at=timezone.now() - timedelta(minutes=1)
        )
        self.assertIsNone(
            self.client.get("/api/tally/connector/ledger-sync/").data["job"]
        )
        job = TallyLedgerSyncJob.objects.get(pk=job_id)
        self.assertEqual(job.status, "UNKNOWN_OUTCOME")
        self.assertEqual(job.error_code, "OUTCOME_UNKNOWN")
        self.admin_credentials()
        self.assertEqual(
            self.client.post(f"/api/tally/ledger-sync/{job_id}/retry/").status_code,
            status.HTTP_400_BAD_REQUEST,
        )
        reconciled = self.client.post(
            f"/api/tally/ledger-sync/{job_id}/reconcile/",
            {"matched": True, "tally_ledger_identifier": "guid-9"},
            format="json",
        )
        self.assertEqual(reconciled.status_code, status.HTTP_400_BAD_REQUEST, reconciled.data)
        self.assertEqual(TallyLedgerSyncJob.objects.get(pk=job_id).status, "UNKNOWN_OUTCOME")


class StockMasterConfigurationTests(TallyTestBase):
    def test_admin_can_create_configuration_for_own_connection(self):
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/stock-master-configurations/",
            {
                "connection": self.connection.id,
                "description": "Junior Shirt",
                "hsn": "62052000",
                "unit": "pcs",
                "category": "Kids Shirts",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["mapping_status"], "MAPPING_REQUIRED")
        self.assertTrue(
            TallyStockMasterConfiguration.objects.filter(
                company=self.company, category="Kids Shirts"
            ).exists()
        )

    def test_other_company_connection_is_rejected(self):
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/stock-master-configurations/",
            {
                "connection": self.other_connection.id,
                "description": "Wrong Company",
                "hsn": "62052000",
                "unit": "pcs",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class StockMasterBalanceMappingTests(TallyTestBase):
    def upload_masters(self, masters):
        self.agent_credentials()
        started = self.start_sync(timezone.now())
        self.assertEqual(started.status_code, status.HTTP_201_CREATED, started.data)
        return self.client.post(
            f"/api/tally/sync/{started.data['sync_id']}/stock-masters/",
            {"stock_masters": masters},
            format="json",
        )

    def test_upload_persists_guid_identity_and_balances(self):
        from decimal import Decimal

        response = self.upload_masters([{
            "external_id": "m-1",
            "name": "Juniour Shirt",
            "guid": "guid-1",
            "alter_id": "9",
            "unit": "pcs",
            "opening_balance": "1000.000000",
            "opening_unit": "pcs",
            "closing_balance": None,
        }])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        master = TallyStockMaster.objects.get(connection=self.connection, external_id="m-1")
        self.assertEqual(master.guid, "guid-1")
        self.assertEqual(master.alter_id, "9")
        self.assertEqual(master.opening_balance, Decimal("1000.000000"))
        self.assertEqual(master.opening_unit, "pcs")
        self.assertIsNone(master.closing_balance)

    def test_unknown_balance_never_overwrites_known_value(self):
        from decimal import Decimal

        base = {"external_id": "m-1", "name": "Juniour Shirt"}
        self.upload_masters([dict(base, closing_balance="5", closing_unit="pcs")])
        self.upload_masters([dict(base)])
        master = TallyStockMaster.objects.get(connection=self.connection, external_id="m-1")
        self.assertEqual(master.closing_balance, Decimal("5.000000"))
        self.upload_masters([dict(base, closing_balance="0")])
        master.refresh_from_db()
        self.assertEqual(master.closing_balance, Decimal("0"))

    def create_config(self, description, category=""):
        response = self.client.post(
            "/api/tally/stock-master-configurations/",
            {
                "connection": self.connection.id,
                "description": description,
                "category": category,
                "hsn": "6105",
                "unit": "NOS",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data["id"]

    def make_master(self, external_id="m-1", name="Shirts"):
        return TallyStockMaster.objects.create(
            company=self.company,
            connection=self.connection,
            external_id=external_id,
            name=name,
            hsn="6105",
            unit="NOS",
        )

    def test_verify_allows_compatible_categories_to_share_master(self):
        self.admin_credentials()
        master = self.make_master()
        first = self.create_config("Desc A", category="Cat A")
        second = self.create_config("Desc B", category="Cat B")
        verified = self.client.post(
            f"/api/tally/stock-master-configurations/{first}/verify/",
            {"stock_master": master.id},
            format="json",
        )
        self.assertEqual(verified.status_code, status.HTTP_200_OK, verified.data)
        verified = self.client.post(
            f"/api/tally/stock-master-configurations/{second}/verify/",
            {"stock_master": master.id},
            format="json",
        )
        self.assertEqual(verified.status_code, status.HTTP_200_OK, verified.data)
        self.assertEqual(
            TallyStockMasterConfiguration.objects.get(pk=second).mapping_status,
            "VERIFIED",
        )

    def test_auto_match_suggests_shared_master_without_verifying(self):
        self.admin_credentials()
        self.make_master()
        self.create_config("Shirts")
        self.create_config("Shirts Cat", category="Shirts")
        response = self.client.post(
            "/api/tally/stock-master-configurations/auto-match/",
            {"connection": self.connection.id, "apply": True, "create_categories": False},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        statuses = {d["description"]: d["status"] for d in response.data["details"]}
        self.assertEqual(statuses["Shirts"], "candidate")
        self.assertEqual(statuses["Shirts Cat"], "candidate")
        configs = TallyStockMasterConfiguration.objects.filter(connection=self.connection)
        self.assertEqual(configs.filter(verified_stock_master__isnull=False).count(), 2)
        self.assertFalse(configs.filter(mapping_status="VERIFIED").exists())

    def test_readiness_reports_stock_mapping_gaps(self):
        from apps.tally.services import accounting_config_readiness

        TallyStockMaster.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="m-1",
            name="No HSN",
            hsn="",
            unit="NOS",
        )
        TallyStockMaster.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="m-2",
            name="No Unit",
            hsn="6105",
            unit="",
        )
        codes = {
            issue["code"]: issue
            for issue in accounting_config_readiness(self.connection, {})["issues"]
        }
        self.assertIn("stock_mapping_coverage", codes)
        self.assertIn("stock_item_hsn_missing", codes)
        self.assertIn("stock_item_unit_missing", codes)
        self.assertIn("stock_balance_unknown", codes)
        for code in ("stock_mapping_coverage", "stock_item_hsn_missing",
                     "stock_item_unit_missing", "stock_balance_unknown"):
            self.assertFalse(codes[code]["invoice_blocking"])


class AgentRegistrationTests(TallyTestBase):
    def test_registration_preserves_admin_verified_test_company_guid(self):
        guid = "0d8bda67-9326-4c3a-8ce4-8c60862bbd4a"
        self.connection.is_test_company = True
        self.connection.verified_company_identifier = guid
        self.connection.test_connector_identifier = str(self.tally_agent.identifier)
        self.connection.save()
        self.tally_agent.set_registration_key("reg-key-a")
        self.tally_agent.token_hash = ""
        self.tally_agent.save()
        self.client.credentials()

        response = self.client.post(
            "/api/tally/agents/register/",
            {
                "agent_identifier": str(self.tally_agent.identifier),
                "registration_key": "reg-key-a",
                "tally_company_identifier": "Tally-A",
                "tally_company_name": "Tally A",
            },
            format="json",
        )

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.verified_company_identifier, guid)

    def test_registration_issues_token_once(self):
        self.tally_agent.set_registration_key("reg-key-a")
        self.tally_agent.token_hash = ""
        self.tally_agent.save()
        self.client.credentials()
        body = {
            "agent_identifier": str(self.tally_agent.identifier),
            "registration_key": "reg-key-a",
            "tally_company_identifier": "Tally-A",
            "tally_company_name": "Tally A",
            "machine_name": "PC-1",
        }
        response = self.client.post("/api/tally/agents/register/", body, format="json")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertTrue(response.data["token"].startswith("sfat_"))
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.verified_company_identifier, "Tally-A")

        repeated = self.client.post("/api/tally/agents/register/", body, format="json")
        self.assertEqual(repeated.status_code, status.HTTP_400_BAD_REQUEST)

    def test_registration_rejects_wrong_company(self):
        self.tally_agent.set_registration_key("reg-key-a")
        self.tally_agent.token_hash = ""
        self.tally_agent.save()
        self.client.credentials()
        response = self.client.post(
            "/api/tally/agents/register/",
            {
                "agent_identifier": str(self.tally_agent.identifier),
                "registration_key": "reg-key-a",
                "tally_company_identifier": "Tally-B",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.verified_company_identifier, "")

    def test_registration_rejects_mismatched_company_name(self):
        self.tally_agent.set_registration_key("reg-key-a")
        self.tally_agent.token_hash = ""
        self.tally_agent.save()
        self.client.credentials()
        response = self.client.post(
            "/api/tally/agents/register/",
            {
                "agent_identifier": str(self.tally_agent.identifier),
                "registration_key": "reg-key-a",
                "tally_company_identifier": "Tally-A",
                "tally_company_name": "Different Company",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.name, "Tally A")
        self.assertEqual(self.connection.verified_company_identifier, "")

    def test_cross_tenant_registration_verifies_only_own_connection(self):
        self.other_tally_agent.set_registration_key("reg-key-b")
        self.other_tally_agent.token_hash = ""
        self.other_tally_agent.save()
        self.client.credentials()
        rejected = self.client.post(
            "/api/tally/agents/register/",
            {
                "agent_identifier": str(self.other_tally_agent.identifier),
                "registration_key": "reg-key-b",
                "tally_company_identifier": "Tally-A",
            },
            format="json",
        )
        self.assertEqual(rejected.status_code, status.HTTP_400_BAD_REQUEST)
        self.connection.refresh_from_db()
        self.other_connection.refresh_from_db()
        self.assertEqual(self.connection.verified_company_identifier, "")
        self.assertEqual(self.other_connection.verified_company_identifier, "")

        accepted = self.client.post(
            "/api/tally/agents/register/",
            {
                "agent_identifier": str(self.other_tally_agent.identifier),
                "registration_key": "reg-key-b",
                "tally_company_identifier": "Tally-B",
            },
            format="json",
        )
        self.assertEqual(accepted.status_code, status.HTTP_200_OK, accepted.data)
        self.connection.refresh_from_db()
        self.other_connection.refresh_from_db()
        self.assertEqual(self.connection.verified_company_identifier, "")
        self.assertEqual(
            self.other_connection.verified_company_identifier, "Tally-B"
        )


class SyncFlowTests(TallyTestBase):
    def test_phase12_master_publication_keeps_sequence_and_rolls_back_customer_mutations(self):
        from apps.sync.models import SyncChange

        with self.captureOnCommitCallbacks(execute=True):
            self.complete_sync(timezone.now() - timedelta(minutes=2))
        before = list(Customer.objects.filter(company=self.company).order_by("pk").values_list("pk", "name", "tally_ledger_id"))
        prior = TallyOutstandingSnapshot.objects.get(connection=self.connection, status="COMPLETE")
        self.agent_credentials()
        sync_id = self.start_sync(timezone.now(), total=3).data["sync_id"]
        self.assertEqual(self.upload_groups(sync_id, self.standard_groups()).status_code, 200)
        records = [self.ledger("l-1", "Previously imported"), self.ledger("l-added", "Second"),
                   self.ledger("l-last", "Third")]
        self.assertEqual(self.upload_ledgers(sync_id, 0, records).status_code, 200)
        changes = SyncChange.objects.filter(company_id=self.company.pk, entity="customer")
        original_events = list(changes.values_list("seq", "entity_id", "scope", "commercial_scope"))
        called = []
        save = Customer.save

        def fail_second(instance, *args, **kwargs):
            called.append(instance.pk)
            if len(called) == 2:
                raise RuntimeError("fixture publication interrupted")
            return save(instance, *args, **kwargs)

        with mock.patch.object(Customer, "save", fail_second):
            failed = self.finalize(sync_id)
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(len(called), 2)
        prior.refresh_from_db()
        self.assertEqual(prior.status, "COMPLETE")
        self.assertEqual(TallySyncRun.objects.get(sync_id=sync_id).status, "RUNNING")
        self.assertEqual(list(changes.values_list("seq", "entity_id", "scope", "commercial_scope")), original_events)
        self.assertEqual(list(Customer.objects.filter(company=self.company).order_by("pk")
                              .values_list("pk", "name", "tally_ledger_id")), before)

        # The change table is optional bookkeeping. A rolled-back batch can use the ordinary per-row path.
        with (mock.patch.object(SyncChange.objects, "bulk_create", side_effect=RuntimeError("fixture change batch interrupted")),
              self.assertLogs("apps.sync.events", level="ERROR"),
              self.captureOnCommitCallbacks(execute=True)):
            response = self.finalize(sync_id)
        self.assertEqual(response.status_code, 200, response.data)
        published = list(changes.values_list("seq", "version", "entity_id", "action", "commercial_scope"))[len(original_events):]
        self.assertEqual(len(published), 3)
        self.assertEqual([row[0] for row in published], list(range(published[0][0], published[0][0] + 3)))
        self.assertTrue(all(row[0] == row[1] and row[4] == "legacy" for row in published))
        self.assertEqual({row[3] for row in published}, {"created", "updated"})
        no_replay = list(changes.values_list("seq", flat=True))
        self.assertEqual(self.finalize(sync_id).status_code, 200)
        self.assertEqual(list(changes.values_list("seq", flat=True)), no_replay)
        print("PHASE12A_MASTER_SAFETY " + json.dumps({
            "publication_failed_http": failed.status_code, "retry_http": response.status_code,
            "unchanged_previous_evidence_after_failure": True, "change_sequence": [row[0] for row in published],
            "published_customer_ids": [row[2] for row in published], "exact_replay_added_events": 0,
        }), flush=True)

    def test_master_sync_retains_signed_input_without_publishing_outstanding(self):
        now = timezone.now()
        self.complete_sync(
            now,
            [
                self.ledger("l-dr", "Debtor", "125.50", "g-root"),
                self.ledger("l-cr", "Advance", "-25.50", "g-north"),
                self.ledger("l-zero", "Zero", "0", "g-root"),
            ],
        )
        lines = {
            line.ledger.external_id: line
            for line in TallyCustomerOutstanding.objects.all()
        }
        self.assertEqual(lines["l-dr"].signed_balance, Decimal("125.50"))
        self.assertEqual(lines["l-cr"].signed_balance, Decimal("-25.50"))
        self.assertEqual(lines["l-zero"].signed_balance, Decimal("0.00"))
        self.assertTrue(all(line.receivable_amount is None and line.credit_amount is None for line in lines.values()))
        self.assertTrue(all(line.ledger.signed_closing_balance is None for line in lines.values()))

        self.admin_credentials()
        summary = self.client.get("/api/tally/outstanding/summary/")
        self.assertEqual(summary.status_code, status.HTTP_200_OK, summary.data)
        self.assertIsNone(summary.data["total_receivable"])
        self.assertIsNone(summary.data["total_credit"])
        self.assertEqual(summary.data["availability"], "UNAVAILABLE")

    def test_repeated_start_and_batch_are_idempotent(self):
        self.agent_credentials()
        source = timezone.now()
        started = self.start_sync(source)
        self.assertEqual(started.status_code, status.HTTP_201_CREATED)
        sync_id = started.data["sync_id"]

        again = self.start_sync(source, sync_id=sync_id)
        self.assertEqual(again.status_code, status.HTTP_200_OK)
        self.assertEqual(again.data["sync_id"], sync_id)

        groups = self.upload_groups(sync_id, self.standard_groups())
        self.assertEqual(groups.status_code, status.HTTP_200_OK)
        first = self.upload_ledgers(sync_id, 0, [self.ledger()])
        second = self.upload_ledgers(sync_id, 0, [self.ledger()])
        self.assertEqual(first.status_code, status.HTTP_200_OK)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertTrue(second.data["duplicate"])
        self.assertEqual(TallyCustomerOutstanding.objects.count(), 1)
        self.assertEqual(TallySyncRun.objects.get(sync_id=sync_id).received_batches, 1)

    def test_conflicting_batch_payload_is_rejected(self):
        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=1)
        sync_id = started.data["sync_id"]
        self.upload_groups(sync_id, self.standard_groups())
        self.upload_ledgers(sync_id, 0, [self.ledger(balance="10")])
        conflict = self.upload_ledgers(sync_id, 0, [self.ledger(balance="11")])
        self.assertEqual(conflict.status_code, status.HTTP_409_CONFLICT)

    def test_older_snapshot_cannot_replace_current(self):
        self.complete_sync(timezone.now())
        self.agent_credentials()
        stale = self.start_sync(timezone.now() - timezone.timedelta(hours=1))
        self.assertEqual(stale.status_code, status.HTTP_409_CONFLICT)

    def test_partial_failure_preserves_previous_snapshot(self):
        self.complete_sync(timezone.now() - timezone.timedelta(minutes=10))
        old_snapshots = TallyOutstandingSnapshot.objects.filter(status="COMPLETE")
        self.assertEqual(old_snapshots.count(), 1)

        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=2, expected_batches=2)
        sync_id = started.data["sync_id"]
        self.upload_groups(sync_id, self.standard_groups())
        self.upload_ledgers(sync_id, 0, [self.ledger("l-new", "New Customer", "500")])
        failed = self.client.post(
            f"/api/tally/sync/{sync_id}/fail/",
            {"errors": ["Tally closed"]},
            format="json",
        )
        self.assertEqual(failed.status_code, status.HTTP_200_OK)

        self.assertEqual(
            TallyOutstandingSnapshot.objects.filter(status="COMPLETE").count(), 1
        )
        self.admin_credentials()
        summary = self.client.get("/api/tally/outstanding/summary/")
        self.assertIsNone(summary.data["total_receivable"])
        self.assertEqual(old_snapshots.first().customer_outstandings.get().signed_balance, Decimal("100.00"))

    def test_finalize_rejects_incomplete_batches(self):
        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=2, expected_batches=2)
        sync_id = started.data["sync_id"]
        self.upload_groups(sync_id, self.standard_groups())
        self.upload_ledgers(sync_id, 0, [self.ledger("l-1")])
        response = self.finalize(sync_id)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("missing_batches", response.data)

    def test_unhandled_error_returns_json_not_html(self):
        # DRF delegates unexpected exceptions to Django, which renders an HTML
        # page. The API must always answer JSON so the connector never stores
        # a debug page as an error message.
        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=1)
        sync_id = started.data["sync_id"]
        self.upload_groups(sync_id, self.standard_groups())
        self.upload_ledgers(sync_id, 0, [self.ledger()])
        with mock.patch(
            "apps.tally.views.finalize_sync", side_effect=RuntimeError("boom")
        ):
            with self.assertLogs("config.api", level="ERROR"):
                response = self.finalize(sync_id)
        self.assertEqual(
            response.status_code, status.HTTP_500_INTERNAL_SERVER_ERROR
        )
        self.assertIn("application/json", response["Content-Type"])
        body = response.content.decode().lower()
        self.assertNotIn("<html", body)
        self.assertNotIn("traceback", body)
        self.assertIn("detail", response.data)
        run = TallySyncRun.objects.get(sync_id=sync_id)
        self.assertEqual(run.status, "RUNNING")

    def test_missing_and_builtin_groups_resolve_without_duplicates(self):
        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=2)
        sync_id = started.data["sync_id"]
        groups = self.upload_groups(sync_id, self.standard_groups())
        self.assertEqual(groups.status_code, status.HTTP_200_OK, groups.data)
        groups_again = self.upload_groups(sync_id, self.standard_groups())
        self.assertEqual(groups_again.status_code, status.HTTP_200_OK)

        connection_groups = TallyLedgerGroup.objects.filter(connection=self.connection)
        names = set(connection_groups.values_list("name", flat=True))
        for builtin in (
            "Cash-in-Hand",
            "Bank Accounts",
            "Sundry Debtors",
            "Sundry Creditors",
        ):
            self.assertIn(builtin, names)
        # Re-uploading the same groups must not create duplicates.
        self.assertEqual(connection_groups.count(), len(names))

        uploaded = self.upload_ledgers(
            sync_id,
            0,
            [
                self.ledger("l-builtin", "Built-in Customer", group="Sundry Creditors"),
                self.ledger("l-unknown", "Unknown Group Ledger", group="Mystery Group"),
            ],
        )
        self.assertEqual(uploaded.status_code, status.HTTP_200_OK, uploaded.data)
        builtin_ledger = TallyLedger.objects.get(external_id="l-builtin")
        self.assertEqual(builtin_ledger.parent_group.name, "Sundry Creditors")
        unknown_ledger = TallyLedger.objects.get(external_id="l-unknown")
        self.assertEqual(unknown_ledger.parent_group.name, "Mystery Group")

    def test_new_complete_sync_supersedes_previous_without_deleting_it(self):
        first = self.complete_sync(timezone.now() - timezone.timedelta(minutes=5))
        self.complete_sync(timezone.now(), [self.ledger("l-2", "Second", "75")])
        first_snapshot = TallyOutstandingSnapshot.objects.get(sync_run__sync_id=first)
        self.assertEqual(first_snapshot.status, "SUPERSEDED")
        self.assertEqual(TallyOutstandingSnapshot.objects.count(), 2)

    def test_missing_tally_records_do_not_delete_ledgers_or_customers(self):
        self.complete_sync(
            timezone.now() - timezone.timedelta(minutes=5),
            [self.ledger("l-old"), self.ledger("l-new", "New")],
        )
        self.complete_sync(timezone.now(), [self.ledger("l-new", "New")])
        self.assertTrue(TallyLedger.objects.filter(external_id="l-old").exists())
        self.assertTrue(Customer.objects.filter(pk=self.customer.pk).exists())
        self.assertEqual(Customer.objects.get(pk=self.customer.pk).agent_id, self.agent.id)

    def test_agent_token_cannot_sync_another_company(self):
        self.agent_credentials()
        response = self.client.post(
            "/api/tally/sync/start/",
            {
                "source_snapshot_at": timezone.now().isoformat(),
                "tally_company_identifier": "Tally-B",
                "expected_batches": 1,
                "total_ledger_count": 0,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class GroupAssignmentTests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.complete_sync(
            timezone.now(),
            [
                self.ledger("l-root", "Root Customer", "100", "g-root"),
                self.ledger("l-north", "North Customer", "50", "g-north"),
            ],
        )
        self.root = TallyLedgerGroup.objects.get(external_id="g-root")
        self.north = TallyLedgerGroup.objects.get(external_id="g-north")

    def test_assignment_uses_nested_groups_without_double_counting(self):
        self.admin_credentials()
        first = self.client.post(
            "/api/tally/assignments/",
            {"agent": self.agent.id, "group": self.root.id, "include_nested": True},
            format="json",
        )
        second = self.client.post(
            "/api/tally/assignments/",
            {"agent": self.agent.id, "group": self.north.id, "include_nested": True},
            format="json",
        )
        self.assertEqual(first.status_code, status.HTTP_201_CREATED, first.data)
        self.assertEqual(second.status_code, status.HTTP_201_CREATED, second.data)

        response = self.client.get(
            "/api/tally/outstanding/agents/", {"agent": self.agent.id}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(response.data["total_receivable"])
        from apps.tally.customer_workflow import authorized_customers
        customers = authorized_customers(self.agent_user).filter(source="TALLY")
        self.assertCountEqual(customers.values_list("name", flat=True), ("Root Customer", "North Customer"))

    def test_non_nested_assignment_only_counts_exact_group(self):
        self.admin_credentials()
        self.client.post(
            "/api/tally/assignments/",
            {"agent": self.agent.id, "group": self.root.id, "include_nested": False},
            format="json",
        )
        response = self.client.get(
            "/api/tally/outstanding/agents/", {"agent": self.agent.id}
        )
        self.assertIsNone(response.data["total_receivable"])
        from apps.tally.customer_workflow import authorized_customers
        self.assertEqual(list(authorized_customers(self.agent_user).filter(source="TALLY").values_list("name", flat=True)),
                         ["Root Customer"])

    def test_removing_assignment_does_not_delete_ledgers(self):
        self.admin_credentials()
        created = self.client.post(
            "/api/tally/assignments/",
            {"agent": self.agent.id, "group": self.root.id, "include_nested": True},
            format="json",
        )
        assignment_id = created.data["id"]
        ledger_count = TallyLedger.objects.count()
        removed = self.client.delete(f"/api/tally/assignments/{assignment_id}/")
        self.assertEqual(removed.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(TallyLedger.objects.count(), ledger_count)
        self.assertFalse(TallyAgentGroupAssignment.objects.filter(pk=assignment_id).exists())

    def test_bulk_assignment_replaces_only_assignment_rows(self):
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/assignments/bulk/",
            {
                "agent": self.agent.id,
                "assignments": [
                    {"group": self.root.id, "include_nested": True},
                    {"group": self.north.id, "include_nested": False},
                ],
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(len(response.data), 2)
        self.assertEqual(TallyLedger.objects.count(), 2)

    def test_cross_company_group_and_agent_are_blocked(self):
        other_group = TallyLedgerGroup.objects.create(
            company=self.other_company,
            connection=self.other_connection,
            external_id="other",
            name="Other",
            path="Other",
        )
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/assignments/",
            {"agent": self.agent.id, "group": other_group.id, "include_nested": True},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

        response = self.client.post(
            "/api/tally/assignments/",
            {"agent": self.other_agent.id, "group": self.root.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_other_admin_cannot_read_group_or_assign(self):
        self.admin_credentials(self.other_admin)
        groups = self.client.get("/api/tally/groups/")
        self.assertEqual(groups.status_code, status.HTTP_200_OK)
        self.assertEqual(groups.data["count"], 0)
        self.assertEqual(groups.data["results"], [])

        response = self.client.post(
            "/api/tally/assignments/",
            {"agent": self.agent.id, "group": self.root.id},
            format="json",
        )
        self.assertIn(
            response.status_code,
            (status.HTTP_403_FORBIDDEN, status.HTTP_404_NOT_FOUND),
        )

    def test_agent_sees_only_assigned_customers(self):
        self.admin_credentials()
        self.client.post(
            "/api/tally/assignments/",
            {"agent": self.agent.id, "group": self.north.id, "include_nested": True},
            format="json",
        )
        self.client.credentials(**auth_header(self.agent_user))
        response = self.client.get("/api/tally/outstanding/agent/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertIsNone(response.data["total_receivable"])
        self.assertEqual(response.data["lines"], [])
        from apps.tally.customer_workflow import authorized_customers
        self.assertEqual(list(authorized_customers(self.agent_user).filter(source="TALLY").values_list("name", flat=True)),
                         ["North Customer"])

    def test_assignment_assigns_synced_customer_ledgers(self):
        self.admin_credentials()
        self.client.post(
            "/api/tally/assignments/",
            {"agent": self.agent.id, "group": self.root.id, "include_nested": True},
            format="json",
        )
        root_ledger = TallyLedger.objects.get(external_id="l-root")
        north_ledger = TallyLedger.objects.get(external_id="l-north")
        self.assertEqual(root_ledger.customer.agent_id, self.agent.id)
        self.assertEqual(north_ledger.customer.agent_id, self.agent.id)


class CustomerProvisioningTests(TallyTestBase):
    def test_sync_creates_customers_from_all_customer_ledgers(self):
        self.complete_sync(
            timezone.now(),
            [
                self.ledger("l-one", "Customer One", "100", "g-root"),
                self.ledger("l-north", "North Customer", "50", "g-north"),
            ],
        )

        one = Customer.objects.get(name="Customer One")
        north = Customer.objects.get(name="North Customer")
        self.assertIsNone(one.agent_id)
        self.assertEqual(north.agent_id, None)
        self.assertEqual(TallyLedger.objects.get(external_id="l-one").customer_id, one.id)
        self.assertEqual(
            TallyLedger.objects.get(external_id="l-north").customer_id, north.id
        )

    def test_assignment_moves_ledger_customers_to_agent_and_back(self):
        self.complete_sync(
            timezone.now(),
            [
                self.ledger("l-one", "Customer One", "100", "g-root"),
                self.ledger("l-north", "North Customer", "50", "g-north"),
            ],
        )
        self.admin_credentials()
        created = self.client.post(
            "/api/tally/assignments/",
            {
                "agent": self.agent.id,
                "group": TallyLedgerGroup.objects.get(external_id="g-root").id,
                "include_nested": True,
            },
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED, created.data)
        self.assertEqual(Customer.objects.get(name="Customer One").agent_id, self.agent.id)
        self.assertEqual(
            Customer.objects.get(name="North Customer").agent_id, self.agent.id
        )

        removed = self.client.delete(f"/api/tally/assignments/{created.data['id']}/")
        self.assertEqual(removed.status_code, status.HTTP_204_NO_CONTENT)
        self.assertIsNone(Customer.objects.get(name="Customer One").agent_id)
        self.assertIsNone(Customer.objects.get(name="North Customer").agent_id)

    def test_non_nested_assignment_ignores_descendant_ledgers(self):
        self.complete_sync(
            timezone.now(),
            [
                self.ledger("l-one", "Customer One", "100", "g-root"),
                self.ledger("l-north", "North Customer", "50", "g-north"),
            ],
        )
        self.admin_credentials()
        self.client.post(
            "/api/tally/assignments/",
            {
                "agent": self.agent.id,
                "group": TallyLedgerGroup.objects.get(external_id="g-root").id,
                "include_nested": False,
            },
            format="json",
        )
        self.assertEqual(Customer.objects.get(name="Customer One").agent_id, self.agent.id)
        self.assertIsNone(Customer.objects.get(name="North Customer").agent_id)

    def test_existing_customer_with_orders_is_not_merged_by_name(self):
        existing = Customer.objects.create(
            name="Customer One", contact="333", agent=None
        )
        order = Order.objects.create(customer=existing, agent=self.agent, status="PENDING")

        self.complete_sync(timezone.now(), [self.ledger("l-one", "Customer One")])

        imported = Customer.objects.get(name="Customer One", source="TALLY")
        self.assertNotEqual(imported.id, existing.id)
        self.assertTrue(Order.objects.filter(pk=order.pk, customer=existing).exists())


class AdminProvisioningTests(TallyTestBase):
    def test_admin_provisions_agent_and_registers_with_returned_key(self):
        company = Brand.objects.create(name="First-time installation")
        admin = User.objects.create_user(username="first-admin", role="ADMIN", brand=company)
        self.admin_credentials(admin)
        response = self.client.post(
            "/api/tally/registration-keys/",
            {
                "external_id": "Tally-New",
                "tally_company_name": "New Co",
                "agent_name": "PC-New",
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        data = response.data

        connection = TallyCompanyConnection.objects.get(id=data["connection_id"])
        self.assertEqual(connection.company_id, company.id)
        self.assertEqual(connection.external_id, "Tally-New")
        self.assertTrue(connection.is_enabled)

        agent = TallyAgent.objects.get(identifier=data["agent_identifier"])
        self.assertEqual(agent.connection_id, connection.id)
        self.assertEqual(agent.name, "PC-New")
        self.assertTrue(agent.check_registration_key(data["registration_key"]))

        self.client.credentials()
        register = self.client.post(
            "/api/tally/agents/register/",
            {
                "agent_identifier": data["agent_identifier"],
                "registration_key": data["registration_key"],
                "tally_company_identifier": "Tally-New",
                "tally_company_name": "New Co",
            },
            format="json",
        )
        self.assertEqual(register.status_code, status.HTTP_200_OK, register.data)
        self.assertTrue(register.data["token"].startswith("sfat_"))

    def test_provisioning_is_scoped_to_admin_company(self):
        self.admin_credentials(self.other_admin)
        response = self.client.post(
            "/api/tally/registration-keys/",
            {"external_id": self.other_connection.external_id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        connection = TallyCompanyConnection.objects.get(
            id=response.data["connection_id"]
        )
        self.assertEqual(connection.company_id, self.other_company.id)
        self.assertEqual(connection.pk, self.other_connection.pk)
        foreign = self.client.post(
            "/api/tally/registration-keys/", {"external_id": self.connection.external_id}, format="json",
        )
        self.assertEqual(foreign.status_code, status.HTTP_403_FORBIDDEN)

    def test_provisioning_requires_admin(self):
        self.client.credentials(**auth_header(self.agent_user))
        response = self.client.post(
            "/api/tally/registration-keys/",
            {"external_id": "Tally-New"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_provisioning_selects_existing_connection_by_external_id(self):
        stale = TallyCompanyConnection.objects.create(
            company=self.company,
            external_id="xlapparals",
            status="PENDING",
            is_enabled=False,
            retired_at=timezone.now(),
        )
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/registration-keys/",
            {"external_id": "Tally-A"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.assertEqual(response.data["connection_id"], self.connection.id)
        self.assertEqual(self.company.tally_connections.count(), 2)
        stale.refresh_from_db()
        self.assertEqual(stale.external_id, "xlapparals")
        self.assertEqual(stale.status, "PENDING")

    def test_provisioning_new_external_id_cannot_create_a_replacement_connection(self):
        stale = TallyCompanyConnection.objects.create(
            company=self.company,
            external_id="xlapparals",
            status="PENDING",
        )
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/registration-keys/",
            {"external_id": "Stock_flow", "tally_company_name": "Stock_flow"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN, response.data)
        self.assertEqual(self.company.tally_connections.count(), 2)
        self.connection.refresh_from_db()
        stale.refresh_from_db()
        self.assertEqual(self.connection.external_id, "Tally-A")
        self.assertEqual(stale.external_id, "xlapparals")


class RegistrationDeploymentFlowTests(TallyTestBase):
    def test_provision_registration_and_api_key_sync_use_requested_connection(self):
        stale = TallyCompanyConnection.objects.create(
            company=self.company,
            external_id="xlapparals",
            status="PENDING",
            is_enabled=False,
            retired_at=timezone.now(),
        )
        self.admin_credentials()
        provision = self.client.post(
            "/api/tally/registration-keys/",
            {
                "external_id": self.connection.external_id,
                "tally_company_name": "Stock_flow",
                "agent_name": "PC-4B4",
            },
            format="json",
        )
        self.assertEqual(provision.status_code, status.HTTP_201_CREATED, provision.data)
        new_connection = TallyCompanyConnection.objects.get(
            id=provision.data["connection_id"]
        )
        self.assertEqual(new_connection.pk, self.connection.pk)
        self.assertNotEqual(new_connection.id, stale.id)

        self.client.credentials()
        registered = self.client.post(
            "/api/tally/agents/register/",
            {
                "agent_identifier": provision.data["agent_identifier"],
                "registration_key": provision.data["registration_key"],
                "tally_company_identifier": self.connection.external_id,
                "tally_company_name": "Stock_flow",
                "machine_name": "PC-4B4",
            },
            format="json",
        )
        self.assertEqual(registered.status_code, status.HTTP_200_OK, registered.data)
        agent = TallyAgent.objects.get(identifier=provision.data["agent_identifier"])
        self.assertEqual(agent.connection_id, new_connection.id)
        new_connection.refresh_from_db()
        self.assertEqual(new_connection.status, "CONNECTED")
        self.assertEqual(new_connection.verified_company_identifier, self.connection.external_id)
        stale.refresh_from_db()
        self.assertEqual(stale.verified_company_identifier, "")

        api_key = TallyConnectorApiKey(company=self.company, name="4B4 flow")
        raw_key = api_key.issue_key()
        api_key.save()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")
        started = self.client.post(
            "/api/tally/sync/start/",
            {
                "source_snapshot_at": timezone.now().isoformat(),
                "tally_company_identifier": self.connection.external_id,
                "agent_identifier": str(agent.identifier),
                "expected_batches": 1,
                "total_ledger_count": 0,
            },
            format="json",
        )
        self.assertEqual(started.status_code, status.HTTP_201_CREATED, started.data)
        run = TallySyncRun.objects.get(sync_id=started.data["sync_id"])
        self.assertEqual(run.connection_id, new_connection.id)
        self.assertEqual(run.agent_id, agent.id)


class TallyConnectorKeyTests(TallyTestBase):
    def create_key(self, user=None, **body):
        self.admin_credentials(user)
        response = self.client.post(
            "/api/tally/connector-keys/", body, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        return response.data

    def connector_credentials(self, raw_key):
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")

    def context(self, raw_key):
        self.connector_credentials(raw_key)
        return self.client.get("/api/tally/connector/context/")

    def test_admin_creates_and_lists_key_without_secret(self):
        data = self.create_key(name="ERP", expires_in_days=30)
        self.assertTrue(data["api_key"].startswith("sfk_"))
        self.assertEqual(data["status"], "active")
        self.assertIsNotNone(data["expires_at"])

        self.admin_credentials()
        listing = self.client.get("/api/tally/connector-keys/")
        self.assertEqual(listing.status_code, status.HTTP_200_OK, listing.data)
        self.assertEqual(len(listing.data), 1)
        self.assertNotIn("api_key", listing.data[0])
        self.assertNotIn("key_hash", listing.data[0])

        stored = TallyConnectorApiKey.objects.get(pk=data["id"])
        self.assertEqual(stored.company_id, self.company.id)
        self.assertNotEqual(stored.key_hash, data["api_key"])
        self.assertTrue(stored.check_key(data["api_key"]))

    def test_keys_are_tenant_scoped(self):
        data = self.create_key(name="Mine")
        self.admin_credentials(self.other_admin)
        listing = self.client.get("/api/tally/connector-keys/")
        self.assertEqual(listing.data, [])

        revoke = self.client.post(
            f"/api/tally/connector-keys/{data['id']}/revoke/", format="json"
        )
        self.assertEqual(revoke.status_code, status.HTTP_404_NOT_FOUND)
        rotate = self.client.post(
            f"/api/tally/connector-keys/{data['id']}/rotate/", format="json"
        )
        self.assertEqual(rotate.status_code, status.HTTP_404_NOT_FOUND)

    def test_connector_key_authentication_valid_invalid_revoked_expired(self):
        data = self.create_key(name="Valid")

        response = self.context(data["api_key"])
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["business"]["id"], self.company.id)
        self.assertEqual(response.data["business"]["name"], self.company.name)

        self.assertEqual(
            self.context("sfk_deadbeef_invalid").status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        self.admin_credentials()
        self.client.post(f"/api/tally/connector-keys/{data['id']}/revoke/")
        self.assertEqual(
            self.context(data["api_key"]).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

        expired = self.create_key(name="Expired")
        TallyConnectorApiKey.objects.filter(pk=expired["id"]).update(
            expires_at=timezone.now() - timezone.timedelta(minutes=1)
        )
        self.assertEqual(
            self.context(expired["api_key"]).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )

    def test_connector_maps_company_and_starts_sync_for_own_business_only(self):
        data = self.create_key(name="Sync")
        self.connector_credentials(data["api_key"])

        mapped = self.client.post(
            "/api/tally/connector/map/",
            {
                "tally_company_identifier": self.connection.external_id,
                "tally_company_name": "API Company",
            },
            format="json",
        )
        self.assertEqual(mapped.status_code, status.HTTP_200_OK, mapped.data)
        connection = TallyCompanyConnection.objects.get(
            pk=self.connection.pk, company=self.company
        )
        self.assertEqual(mapped.data["business"]["id"], self.company.id)

        started = self.client.post(
            "/api/tally/sync/start/",
            {
                "source_snapshot_at": timezone.now().isoformat(),
                "tally_company_identifier": self.connection.external_id,
                "expected_batches": 1,
                "total_ledger_count": 0,
            },
            format="json",
        )
        self.assertEqual(started.status_code, status.HTTP_201_CREATED, started.data)
        run = TallySyncRun.objects.get(sync_id=started.data["sync_id"])
        self.assertEqual(run.company_id, self.company.id)
        self.assertEqual(run.connection_id, connection.id)
        self.assertIsNone(run.agent_id)

        unmapped = self.client.post(
            "/api/tally/sync/start/",
            {
                "source_snapshot_at": timezone.now().isoformat(),
                "tally_company_identifier": "Not-Mapped",
                "expected_batches": 1,
                "total_ledger_count": 0,
            },
            format="json",
        )
        self.assertEqual(unmapped.status_code, status.HTTP_400_BAD_REQUEST)

        other = self.create_key(user=self.other_admin, name="Other")
        self.connector_credentials(other["api_key"])
        isolated = self.client.post(
            f"/api/tally/sync/{run.sync_id}/finalize/", format="json"
        )
        self.assertEqual(isolated.status_code, status.HTTP_404_NOT_FOUND)

    def test_connector_mapping_rejects_ambiguous_legacy_connections(self):
        data = self.create_key(name="Multiple connections")
        self.connector_credentials(data["api_key"])
        TallyCompanyConnection.objects.create(
            company=self.company,
            external_id="Tally-Other",
            name="Other Tally company",
            status="CONNECTED",
        )

        mapped = self.client.post(
            "/api/tally/connector/map/",
            {
                "tally_company_identifier": "Tally-New",
                "tally_company_name": "New Tally company",
            },
            format="json",
        )

        self.assertEqual(mapped.status_code, status.HTTP_403_FORBIDDEN, mapped.data)
        self.assertEqual(self.company.tally_connections.count(), 2)

    def test_admin_can_read_full_ledger_detail(self):
        self.admin_credentials()
        ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="ledger-detail",
            name="Detailed Ledger",
            group_path="Sundry Debtors",
            is_customer=True,
            address="123 Main Street",
            gstin="GST123",
            bank_name="Example Bank",
        )

        response = self.client.get(f"/api/tally/ledgers/{ledger.pk}/")

        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["name"], "Detailed Ledger")
        self.assertEqual(response.data["address"], "123 Main Street")
        self.assertEqual(response.data["gstin"], "GST123")
        self.assertEqual(response.data["bank_name"], "Example Bank")
        self.assertIn("raw_xml", response.data)
        self.assertIn("raw_json", response.data)

    def test_rotate_revokes_old_key_and_returns_new_key(self):
        data = self.create_key(name="Rotate")
        self.admin_credentials()
        rotated = self.client.post(
            f"/api/tally/connector-keys/{data['id']}/rotate/", {}, format="json"
        )
        self.assertEqual(rotated.status_code, status.HTTP_201_CREATED, rotated.data)
        self.assertTrue(rotated.data["api_key"].startswith("sfk_"))
        self.assertNotEqual(rotated.data["api_key"], data["api_key"])

        self.assertEqual(
            self.context(data["api_key"]).status_code,
            status.HTTP_401_UNAUTHORIZED,
        )
        self.assertEqual(
            self.context(rotated.data["api_key"]).status_code, status.HTTP_200_OK
        )

        self.admin_credentials()
        listing = self.client.get("/api/tally/connector-keys/")
        by_id = {row["id"]: row["status"] for row in listing.data}
        self.assertEqual(by_id[data["id"]], "revoked")
        self.assertEqual(by_id[rotated.data["id"]], "active")

    def test_connector_key_endpoints_require_admin(self):
        self.client.credentials(**auth_header(self.agent_user))
        response = self.client.post("/api/tally/connector-keys/", {}, format="json")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)


class StaleRunSweepTests(TallyTestBase):
    def test_stale_run_sweep_marks_running_as_failed(self):
        from apps.tally.services import sweep_stale_runs, run_timeout
        from django.utils import timezone
        from datetime import timedelta

        self.agent_credentials()
        started = self.start_sync(timezone.now() - run_timeout() - timedelta(minutes=5), total=1)
        self.assertEqual(started.status_code, status.HTTP_201_CREATED)
        sync_id = started.data["sync_id"]

        run = TallySyncRun.objects.get(sync_id=sync_id)
        run.started_at = timezone.now() - run_timeout() - timedelta(minutes=5)
        run.save(update_fields=["started_at"])

        self.agent_credentials()
        response = self.client.get("/api/tally/sync/status/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        run.refresh_from_db()
        self.assertEqual(run.status, "FAILED")

    def test_stale_run_sweep_does_not_touch_fresh_run(self):
        from apps.tally.services import sweep_stale_runs, run_timeout
        from django.utils import timezone
        from datetime import timedelta

        self.agent_credentials()
        started = self.start_sync(timezone.now() - timedelta(minutes=5), total=1)
        self.assertEqual(started.status_code, status.HTTP_201_CREATED)
        sync_id = started.data["sync_id"]

        run = TallySyncRun.objects.get(sync_id=sync_id)
        run.started_at = timezone.now() - timedelta(minutes=5)
        run.save(update_fields=["started_at"])

        self.agent_credentials()
        response = self.client.get("/api/tally/sync/status/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        run.refresh_from_db()
        self.assertEqual(run.status, "RUNNING")

    def test_stale_run_sweep_restores_connection_status(self):
        from apps.tally.services import sweep_stale_runs, run_timeout
        from django.utils import timezone
        from datetime import timedelta

        self.agent_credentials()
        started = self.start_sync(timezone.now() - run_timeout() - timedelta(minutes=5), total=1)
        self.assertEqual(started.status_code, status.HTTP_201_CREATED)
        sync_id = started.data["sync_id"]

        run = TallySyncRun.objects.get(sync_id=sync_id)
        run.started_at = timezone.now() - run_timeout() - timedelta(minutes=5)
        run.save(update_fields=["started_at"])

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.status, "SYNCING")

        self.agent_credentials()
        response = self.client.get("/api/tally/sync/status/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)

        self.connection.refresh_from_db()
        self.assertEqual(self.connection.status, "CONNECTED")


class StartSyncTests(TallyTestBase):
    def test_start_sync_new_creates_run_and_snapshot(self):
        self.agent_credentials()
        source = timezone.now()
        response = self.start_sync(source, total=1)
        self.assertEqual(response.status_code, status.HTTP_201_CREATED)
        self.assertIn("sync_id", response.data)

        run = TallySyncRun.objects.get(sync_id=response.data["sync_id"])
        self.assertEqual(run.status, "RUNNING")
        self.assertEqual(run.expected_batches, 1)
        self.assertEqual(run.total_ledger_count, 1)

        snapshot = TallyOutstandingSnapshot.objects.get(sync_run=run)
        self.assertEqual(snapshot.status, "PENDING")

    def test_start_sync_idempotent_repeat_returns_same_run(self):
        self.agent_credentials()
        source = timezone.now()
        first = self.start_sync(source, total=1)
        self.assertEqual(first.status_code, status.HTTP_201_CREATED)
        sync_id = first.data["sync_id"]

        second = self.start_sync(source, sync_id=sync_id, total=1)
        self.assertEqual(second.status_code, status.HTTP_200_OK)
        self.assertEqual(second.data["sync_id"], sync_id)

        self.assertEqual(TallySyncRun.objects.filter(sync_id=sync_id).count(), 1)

    def test_start_sync_conflicting_details_raises_conflict(self):
        self.agent_credentials()
        source = timezone.now()
        first = self.start_sync(source, total=1)
        sync_id = first.data["sync_id"]

        conflict = self.start_sync(source, sync_id=sync_id, total=2)
        self.assertEqual(conflict.status_code, status.HTTP_409_CONFLICT)

    def test_start_sync_older_snapshot_conflict(self):
        self.complete_sync(timezone.now() - timedelta(hours=1))
        self.agent_credentials()
        response = self.start_sync(timezone.now() - timedelta(hours=2), total=1)
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)


class UploadLedgersTests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.agent_credentials()
        self.started = self.start_sync(timezone.now(), total=2, expected_batches=2)
        self.sync_id = self.started.data["sync_id"]
        self.groups = self.upload_groups(self.sync_id, self.standard_groups())
        self.assertEqual(self.groups.status_code, status.HTTP_200_OK)

    def test_upload_ledgers_valid_batch(self):
        ledgers = [self.ledger("l-1", "Customer One", "100.00", "g-root")]
        response = self.upload_ledgers(self.sync_id, 0, ledgers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertFalse(response.data["duplicate"])

    def test_upload_ledgers_duplicate_same_hash_returns_duplicate(self):
        ledgers = [self.ledger("l-1", "Customer One", "100.00", "g-root")]
        self.upload_ledgers(self.sync_id, 0, ledgers)
        response = self.upload_ledgers(self.sync_id, 0, ledgers)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["duplicate"])

    def test_upload_ledgers_same_index_different_payload_raises_conflict(self):
        self.upload_ledgers(self.sync_id, 0, [self.ledger("l-1", "Customer One", "100.00", "g-root")])
        response = self.upload_ledgers(self.sync_id, 0, [self.ledger("l-1", "Customer One", "200.00", "g-root")])
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)

    def test_upload_ledgers_batch_index_out_of_range_raises_validation(self):
        ledgers = [self.ledger("l-1", "Customer One", "100.00", "g-root")]
        response = self.upload_ledgers(self.sync_id, 5, ledgers)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("batch_index", response.data)

    def test_upload_ledgers_unknown_group_creates_group(self):
        ledgers = [self.ledger("l-unknown", "Unknown Group Ledger", "100.00", "NonExistentGroup")]
        response = self.upload_ledgers(self.sync_id, 0, ledgers)
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        group = TallyLedgerGroup.objects.get(
            connection=self.connection, external_id="NonExistentGroup"
        )
        self.assertEqual(
            TallyLedger.objects.get(external_id="l-unknown").parent_group_id, group.id
        )


class FinalizeSyncTests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.agent_credentials()
        self.started = self.start_sync(timezone.now(), total=2, expected_batches=2)
        self.sync_id = self.started.data["sync_id"]
        self.groups = self.upload_groups(self.sync_id, self.standard_groups())
        self.assertEqual(self.groups.status_code, status.HTTP_200_OK)
        self.upload_ledgers(self.sync_id, 0, [self.ledger("l-1", "Customer One", "100.00", "g-root")])
        self.upload_ledgers(self.sync_id, 1, [self.ledger("l-2", "Customer Two", "200.00", "g-north")])

    def test_finalize_missing_batch_raises_validation(self):
        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=2, expected_batches=2)
        sync_id = started.data["sync_id"]
        self.upload_groups(sync_id, self.standard_groups())
        self.upload_ledgers(sync_id, 0, [self.ledger("l-1")])
        response = self.finalize(sync_id)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("missing_batches", response.data)

    def test_finalize_wrong_line_count_raises_validation(self):
        self.agent_credentials()
        started = self.start_sync(timezone.now(), total=5, expected_batches=1)
        sync_id = started.data["sync_id"]
        self.upload_groups(sync_id, self.standard_groups())
        self.upload_ledgers(sync_id, 0, [self.ledger("l-1"), self.ledger("l-2")])
        response = self.finalize(sync_id)
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("detail", response.data)

    def test_finalize_idempotent_repeat_returns_completed(self):
        self.finalize(self.sync_id)
        response = self.finalize(self.sync_id)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "COMPLETED")

    def test_finalize_supersedes_older_snapshots(self):
        self.complete_sync(timezone.now() - timedelta(minutes=10))
        self.finalize(self.sync_id)

        old_snapshots = TallyOutstandingSnapshot.objects.filter(
            connection=self.connection, status="SUPERSEDED"
        )
        self.assertEqual(old_snapshots.count(), 1)


class VoucherSyncTests(TallyTestBase):
    def test_generic_refresh_retains_previous_postings_until_atomic_publish(self):
        def stage(amount):
            self.agent_credentials()
            started = self.start_sync(timezone.now(), total=0, expected_voucher_batches=1, total_voucher_count=1)
            self.assertEqual(started.status_code, 201, started.data)
            sync_id = started.data["sync_id"]
            self.assertEqual(self.upload_ledgers(sync_id, 0, []).status_code, 200)
            posted = self.upload_vouchers(sync_id, 0, [{"external_id": "generic-staged",
                "entries": [{"ledger_name": "Legacy source", "amount": amount,
                             "bill_allocations": [{"bill_name": "Old reference", "amount": amount}]}]}])
            self.assertEqual(posted.status_code, 200, posted.data)
            return sync_id

        self.assertEqual(self.finalize(stage("12.34")).status_code, 200)
        voucher = TallyVoucher.objects.get(connection=self.connection, external_id="generic-staged")
        entry = voucher.entries.get()
        allocation_id = entry.bill_allocations.get().pk
        pending = stage("56.78")
        self.admin_credentials()
        self.assertEqual(self.client.get(f"/api/tally/vouchers/{voucher.pk}/").data["entries"][0]["amount"], "12.34")
        self.agent_credentials()
        self.assertEqual(self.client.post(f"/api/tally/sync/{pending}/fail/", {}, format="json").status_code, 200)
        pending = stage("90.12")
        self.assertEqual(self.finalize(pending).status_code, 200)
        self.assertEqual(voucher.entries.get().pk, entry.pk)
        self.assertEqual(voucher.entries.get().bill_allocations.get().pk, allocation_id)
        self.assertEqual(voucher.entries.get().amount, Decimal("90.12"))
        self.assertCountEqual([row.evidence["entries"][0]["amount"] for row in voucher.versions.all()], ["12.34", "90.12"])

    def test_finalize_requires_vouchers_and_detail_includes_entries(self):
        self.agent_credentials()
        started = self.start_sync(
            timezone.now(),
            total=1,
            expected_voucher_batches=1,
            total_voucher_count=1,
        )
        self.assertEqual(started.status_code, status.HTTP_201_CREATED, started.data)
        sync_id = started.data["sync_id"]

        groups = self.upload_groups(sync_id, self.standard_groups())
        self.assertEqual(groups.status_code, status.HTTP_200_OK, groups.data)
        ledger = self.upload_ledgers(sync_id, 0, [self.ledger()])
        self.assertEqual(ledger.status_code, status.HTTP_200_OK, ledger.data)

        early = self.finalize(sync_id)
        self.assertEqual(early.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("missing_voucher_batches", early.data)

        uploaded = self.upload_vouchers(
            sync_id,
            0,
            [
                {
                    "external_id": "v-1",
                    "alter_id": 10,
                    "voucher_number": "INV-1",
                    "voucher_date": "2026-11-01",
                    "voucher_type": "Sales",
                    "narration": "Test sale",
                    "party_ledger_name": "Customer One",
                    "source_transport": "XML",
                    "raw_xml": "<VOUCHER/>",
                    "entries": [
                        {
                            "ledger_name": "Customer One",
                            "amount": "100.00",
                            "is_deemed_positive": True,
                            "bill_name": "INV-1",
                            "due_date": "2026-12-01",
                            "bill_allocations": [
                                {
                                    "bill_name": "INV-1",
                                    "bill_type": "NEW REF",
                                    "amount": "100.00",
                                }
                            ],
                        }
                    ],
                }
            ],
        )
        self.assertEqual(uploaded.status_code, status.HTTP_200_OK, uploaded.data)
        self.assertEqual(uploaded.data["received_voucher_count"], 1)
        self.admin_credentials()
        self.assertFalse(TallyVoucher.objects.filter(connection=self.connection, external_id="v-1").exists())
        self.assertEqual(self.client.get("/api/tally/vouchers/").data["results"], [])
        self.assertFalse(self.client.get("/api/tally/outstanding/summary/").data["has_current_snapshot"])
        self.agent_credentials()

        finished = self.finalize(sync_id)
        self.assertEqual(finished.status_code, status.HTTP_200_OK, finished.data)
        self.assertEqual(finished.data["status"], "COMPLETED")
        self.assertEqual(finished.data["received_voucher_count"], 1)

        self.admin_credentials()
        voucher = TallyVoucher.objects.get(connection=self.connection, external_id="v-1")
        detail = self.client.get(f"/api/tally/vouchers/{voucher.id}/")
        self.assertEqual(detail.status_code, status.HTTP_200_OK, detail.data)
        self.assertEqual(detail.data["voucher_number"], "INV-1")
        self.assertEqual(detail.data["financial_verification"], "UNVERIFIED_GENERIC")
        self.assertEqual(len(detail.data["entries"]), 1)
        self.assertEqual(detail.data["entries"][0]["ledger_name"], "Customer One")
        self.assertEqual(
            detail.data["entries"][0]["bill_allocations"][0]["bill_name"],
            "INV-1",
        )


class BalanceNormalizationTests(TallyTestBase):
    def test_positive_balance_receivable_only(self):
        from apps.tally.services import _normalized_balance
        from decimal import Decimal

        receivable, credit = _normalized_balance(Decimal("100.00"), "DEBIT")
        self.assertEqual(receivable, Decimal("100.00"))
        self.assertEqual(credit, Decimal("0.00"))

    def test_negative_balance_credit_only(self):
        from apps.tally.services import _normalized_balance
        from decimal import Decimal

        receivable, credit = _normalized_balance(Decimal("-50.00"), "CREDIT")
        self.assertEqual(receivable, Decimal("0.00"))
        self.assertEqual(credit, Decimal("50.00"))

    def test_zero_balance_both_zero(self):
        from apps.tally.services import _normalized_balance
        from decimal import Decimal

        receivable, credit = _normalized_balance(Decimal("0.00"), "ZERO")
        self.assertEqual(receivable, Decimal("0.00"))
        self.assertEqual(credit, Decimal("0.00"))


class AuthorizationTests(TallyTestBase):
    def test_no_auth_returns_401(self):
        self.client.credentials()
        response = self.start_sync(timezone.now(), total=1)
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_normal_user_jwt_returns_403(self):
        self.client.credentials(**auth_header(self.agent_user))
        response = self.start_sync(timezone.now(), total=1)
        self.assertIn(response.status_code, (status.HTTP_401_UNAUTHORIZED, status.HTTP_403_FORBIDDEN))

    def test_key_for_another_company_returns_403(self):
        self.other_tally_agent.set_registration_key("reg-key-b")
        self.other_tally_agent.token_hash = ""
        self.other_tally_agent.save()
        other_token = self.other_tally_agent.issue_token()
        self.other_tally_agent.save()

        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {other_token}")
        response = self.client.post(
            "/api/tally/sync/start/",
            {
                "source_snapshot_at": timezone.now().isoformat(),
                "tally_company_identifier": "Tally-A",
                "expected_batches": 1,
                "total_ledger_count": 1,
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)


class AdminViewerTests(TallyTestBase):
    def test_groups_returns_401_unauthenticated(self):
        self.client.credentials()
        response = self.client.get("/api/tally/groups/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_groups_returns_403_agent_role(self):
        self.client.credentials(**auth_header(self.agent_user))
        response = self.client.get("/api/tally/groups/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

    def test_groups_returns_empty_for_company(self):
        self.admin_credentials()
        response = self.client.get("/api/tally/groups/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])

    def test_groups_with_search(self):
        self.complete_sync(timezone.now())
        self.admin_credentials()
        response = self.client.get("/api/tally/groups/?search=Sundry")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        results = response.data["results"]
        self.assertGreaterEqual(len(results), 1)

    def test_groups_pagination(self):
        self.complete_sync(timezone.now())
        self.admin_credentials()
        expected_count = TallyLedgerGroup.objects.filter(company=self.company).count()
        response = self.client.get("/api/tally/groups/?page_size=1")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], expected_count)
        self.assertLessEqual(len(response.data["results"]), 1)

    def test_groups_connection_filter(self):
        self.complete_sync(timezone.now())
        self.admin_credentials()
        expected_count = TallyLedgerGroup.objects.filter(
            company=self.company, connection=self.connection
        ).count()
        response = self.client.get(f"/api/tally/groups/?connection={self.connection.id}")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], expected_count)

    def test_ledgers_returns_empty_for_company(self):
        self.admin_credentials()
        response = self.client.get("/api/tally/ledgers/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 0)
        self.assertEqual(response.data["results"], [])

    def test_ledgers_with_search(self):
        self.complete_sync(timezone.now())
        self.admin_credentials()
        response = self.client.get("/api/tally/ledgers/?search=Customer")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(len(response.data["results"]), 1)

    def test_ledgers_connection_filter(self):
        self.complete_sync(timezone.now())
        self.admin_credentials()
        response = self.client.get(
            f"/api/tally/ledgers/?connection={self.connection.id}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 1)

    def test_sync_runs_returns_401_unauthenticated(self):
        self.client.credentials()
        response = self.client.get("/api/tally/sync-runs/")
        self.assertEqual(response.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_sync_runs_returns_empty_for_company(self):
        self.admin_credentials()
        response = self.client.get("/api/tally/sync-runs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["count"], 0)

    def test_sync_runs_shows_runs_for_company(self):
        self.complete_sync(timezone.now())
        self.admin_credentials()
        response = self.client.get("/api/tally/sync-runs/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertGreaterEqual(response.data["count"], 1)
        results = response.data["results"]
        self.assertIsNotNone(results[0]["sync_id"])
        self.assertIn("connection_name", results[0])
        self.assertIn("status", results[0])
        self.admin_credentials(self.other_admin)
        other_admin_response = self.client.get("/api/tally/sync-runs/")
        self.assertEqual(other_admin_response.data["count"], 0)

    def test_customer_outstanding_excludes_legacy_master_rows(self):
        self.complete_sync(timezone.now())
        self.admin_credentials()
        response = self.client.get("/api/tally/outstanding/customers/?search=Customer")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["count"], 0)

    def test_customer_outstanding_tenant_isolation(self):
        self.complete_sync(timezone.now())
        self.admin_credentials(self.other_admin)
        response = self.client.get("/api/tally/outstanding/customers/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["count"], 0)

    def test_admin_tenant_isolation(self):
        self.complete_sync(timezone.now())
        self.client.credentials(**auth_header(self.other_admin))
        groups_response = self.client.get("/api/tally/groups/")
        self.assertEqual(groups_response.status_code, status.HTTP_200_OK)
        self.assertEqual(groups_response.data["count"], 0)
        ledgers_response = self.client.get("/api/tally/ledgers/")
        self.assertEqual(ledgers_response.status_code, status.HTTP_200_OK)
        self.assertEqual(ledgers_response.data["count"], 0)


class AdminOverviewTests(TallyTestBase):
    def test_overview_reports_imported_master_counts(self):
        self.complete_sync(timezone.now())
        for external_id, unit in (("s-1", "pcs"), ("s-2", "pcs"), ("s-3", "")):
            TallyStockMaster.objects.create(
                company=self.company,
                connection=self.connection,
                external_id=external_id,
                name=external_id,
                unit=unit,
            )
        self.admin_credentials()
        response = self.client.get("/api/tally/overview/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(response.data["imported_customer_count"], 1)
        self.assertEqual(response.data["stock_master_count"], 3)
        self.assertEqual(response.data["unit_count"], 1)
        self.assertIn("outbound_writes_enabled", response.data)
        self.assertIn("test_import_enabled", response.data)

    def test_groups_expose_customer_count_and_assigned_agents(self):
        self.complete_sync(timezone.now())
        group = TallyLedgerGroup.objects.get(
            company=self.company, external_id="g-root"
        )
        TallyAgentGroupAssignment.objects.create(
            company=self.company,
            agent=self.agent,
            group=group,
            created_by=self.admin,
        )
        self.admin_credentials()
        response = self.client.get("/api/tally/groups/")
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        root = next(
            row for row in response.data["results"] if row["external_id"] == "g-root"
        )
        self.assertEqual(root["customer_count"], 1)
        self.assertEqual(len(root["assigned_agents"]), 1)
        self.assertEqual(root["assigned_agents"][0]["agent"], self.agent.id)

    def test_connection_patch_normalizes_accounting_config(self):
        self.admin_credentials()
        # Create imported masters so the configuration can be verified.
        voucher_type = TallyVoucherType.objects.create(
            company=self.company,
            connection=self.connection,
            name="Sales",
            external_id="vt-sales",
            numbering_method="Automatic",
            is_inventory_voucher=True,
        )
        # Ensure a ledger group exists for the ledger.
        group = TallyLedgerGroup.objects.create(
            company=self.company,
            connection=self.connection,
            name="Sales Group",
            external_id="group-sales",
            path="Primary -> Sales Accounts",
        )
        sales_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            name="Sales A/c",
            external_id="ledger-sales",
            parent_group=group,
            group_path=group.path,
        )
        tax_group = TallyLedgerGroup.objects.create(
            company=self.company, connection=self.connection,
            name="Duties & Taxes", external_id="group-tax",
            path="Current Liabilities/Duties & Taxes",
        )
        tax_ledger = TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            name="CGST", external_id="ledger-cgst", parent_group=tax_group,
            group_path=tax_group.path,
        )
        unit = TallyUnitOfMeasure.objects.create(
            company=self.company, connection=self.connection,
            external_id="unit-pcs", name="pcs",
        )
        TallyGstRate.objects.create(
            company=self.company, connection=self.connection,
            component="CGST", rate=Decimal("2.50"),
            effective_from=timezone.now().date(), source="CONFIG",
        )
        self.connection.verified_company_identifier = self.connection.external_id
        self.connection.save(update_fields=["verified_company_identifier"])
        response = self.client.patch(
            f"/api/tally/connections/{self.connection.id}/",
            {
                "accounting_config": {
                    "voucher_type": "Sales",
                    "voucher_type_id": voucher_type.pk,
                    "sales_ledger": "Sales A/c",
                    "sales_ledger_id": sales_ledger.pk,
                    "invoice_representation": "INVENTORY",
                    "tally_stock_deduction_allowed": True,
                    "unit_id": unit.pk,
                    "supplier_state": "Maharashtra",
                    "supplier_state_code": "27",
                    "supplier_gstin": "27ABCDE1234F1Z5",
                    "tax_ledgers": [
                        {"ledger_id": tax_ledger.pk, "rate": "2.50", "kind": "CGST"},
                    ],
                }
            },
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        config = response.data["accounting_config"]
        self.assertEqual(config["voucher_mode"], "INVENTORY")
        self.assertTrue(config["party_ledger_required"])
        self.assertEqual(config["tax_ledgers"], [{
            "ledger_id": tax_ledger.pk, "ledger": "CGST", "rate": "2.50", "kind": "CGST",
        }])
        self.assertTrue(response.data["accounting_configured"])
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.accounting_config, config)

    def test_connection_patch_cannot_edit_other_company(self):
        self.admin_credentials()
        response = self.client.patch(
            f"/api/tally/connections/{self.other_connection.id}/",
            {"accounting_config": {"voucher_type": "Sales"}},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)


class TallyManagementStage2Tests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.group = TallyLedgerGroup.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="group-1",
            name="Customers",
            path="Customers",
        )
        self.ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="ledger-1",
            name="A.B.C. GARMENTS KERALA",
            parent_group=self.group,
            group_path="Customers",
            is_customer=True,
            phone="333",
        )

    def test_group_assignment_and_removal_are_audited(self):
        self.admin_credentials()
        created = self.client.post(
            "/api/tally/assignments/",
            {"agent": self.agent.id, "group": self.group.id},
            format="json",
        )
        self.assertEqual(created.status_code, status.HTTP_201_CREATED)
        self.assertEqual(created.data["group"], self.group.id)
        self.assertEqual(
            self.client.get(f"/api/tally/groups/{self.group.id}/").data["ledger_count"],
            1,
        )
        removed = self.client.delete(
            f"/api/tally/assignments/{created.data['id']}/"
        )
        self.assertEqual(removed.status_code, status.HTTP_204_NO_CONTENT)
        self.assertEqual(
            TallyManagementAudit.objects.filter(
                action__in=("GROUP_AGENT_ASSIGNED", "GROUP_AGENT_REMOVED")
            ).count(),
            2,
        )

    def test_mapping_supports_different_names_and_unlinks(self):
        self.admin_credentials()
        linked = self.client.post(
            f"/api/tally/ledgers/{self.ledger.id}/link/",
            {"customer_id": self.customer.id},
            format="json",
        )
        self.assertEqual(linked.status_code, status.HTTP_200_OK, linked.data)
        self.ledger.refresh_from_db()
        self.assertEqual(self.ledger.customer_id, self.customer.id)
        self.assertEqual(
            self.client.get("/api/tally/customer-mapping/").data["ledgers"]["results"][0]["customer"],
            self.customer.id,
        )
        unlinked = self.client.post(
            f"/api/tally/ledgers/{self.ledger.id}/unlink/"
        )
        self.assertEqual(unlinked.status_code, status.HTTP_200_OK)
        self.assertIsNone(TallyManagementAudit.objects.filter(
            ledger=self.ledger, action="LEDGER_UNLINKED"
        ).first().new_customer_id)

    def test_mapping_is_connection_and_tenant_isolated(self):
        self.admin_credentials(self.other_admin)
        response = self.client.post(
            f"/api/tally/ledgers/{self.ledger.id}/link/",
            {"customer_id": self.customer.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_gstin_auto_match_normalizes_case_and_whitespace(self):
        self.customer.gst = " 27AAPFU0939F1ZV "
        self.customer.save(update_fields=["gst"])
        self.ledger.gstin = "27aapfu0939f1zv"
        self.ledger.save(update_fields=["gstin"])
        result = auto_link_ledgers(self.company.id, connection=self.connection)
        self.assertEqual(result["linked"], 1)
        self.ledger.refresh_from_db()
        self.assertEqual(self.ledger.customer_id, self.customer.id)
        self.assertEqual(self.ledger.mapping_method, "GSTIN_AUTO")
        self.assertEqual(self.ledger.mapping_status, "AUTO_LINKED")
        self.assertEqual(auto_link_ledgers(self.company.id, connection=self.connection)["unchanged"], 1)

    def test_invalid_or_missing_gstin_is_not_auto_linked(self):
        self.customer.gst = "27AAPFU0939F1Z0"
        self.customer.save(update_fields=["gst"])
        self.ledger.gstin = ""
        self.ledger.save(update_fields=["gstin"])
        result = auto_link_ledgers(self.company.id, connection=self.connection)
        self.assertEqual(result["linked"], 0)
        self.ledger.refresh_from_db()
        self.assertIsNone(self.ledger.customer_id)
        self.assertEqual(self.ledger.mapping_status, "UNMATCHED")

    def test_duplicate_gstin_is_ambiguous(self):
        duplicate = Customer.objects.create(
            name="Second Customer", contact="444", gst="27AAPFU0939F1ZV",
            agent=self.agent,
        )
        self.customer.gst = "27AAPFU0939F1ZV"
        self.customer.save(update_fields=["gst"])
        self.ledger.gstin = "27AAPFU0939F1ZV"
        self.ledger.save(update_fields=["gstin"])
        result = auto_link_ledgers(self.company.id, connection=self.connection)
        self.assertEqual(result["ambiguous"], 1)
        self.ledger.refresh_from_db()
        self.assertEqual(self.ledger.mapping_status, "AMBIGUOUS")
        self.assertIsNone(self.ledger.customer_id)

    def test_duplicate_ledger_gstin_is_ambiguous(self):
        self.customer.gst = "27AAPFU0939F1ZV"
        self.customer.save(update_fields=["gst"])
        self.ledger.gstin = "27AAPFU0939F1ZV"
        self.ledger.save(update_fields=["gstin"])
        tax_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="ledger-2",
            name="ABC Duplicate",
            parent_group=self.group,
            group_path="Customers",
            is_customer=True,
            gstin="27AAPFU0939F1ZV",
        )
        result = auto_link_ledgers(self.company.id, connection=self.connection)
        self.assertEqual(result["ambiguous"], 2)
        self.assertEqual(
            TallyLedger.objects.filter(mapping_status="AMBIGUOUS").count(), 2
        )

    def test_existing_mapping_is_a_conflict_for_a_different_customer(self):
        self.customer.gst = "27AAPFU0939F1ZV"
        self.customer.save(update_fields=["gst"])
        self.ledger.gstin = "27AAPFU0939F1ZV"
        self.ledger.customer = self.customer
        self.ledger.link_source = "MANUAL"
        self.ledger.save(update_fields=["gstin", "customer", "link_source"])
        other_customer = Customer.objects.create(
            name="Other Customer", contact="555", gst="",
            agent=self.agent,
        )
        self.ledger.customer = other_customer
        self.ledger.save(update_fields=["customer"])
        result = auto_link_ledgers(self.company.id, connection=self.connection)
        self.assertEqual(result["conflicts"], 1)
        self.ledger.refresh_from_db()
        self.assertEqual(self.ledger.customer_id, other_customer.id)
        self.assertEqual(self.ledger.mapping_status, "CONFLICT")

    def test_auto_match_endpoint_is_tenant_scoped(self):
        self.admin_credentials(self.other_admin)
        response = self.client.post(
            "/api/tally/customer-mapping/auto-match/",
            {"connection": self.connection.id},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_404_NOT_FOUND)

    def test_unmatched_suggestions_include_name_match_for_review(self):
        self.customer.name = "A B C Garments Kerala"
        self.customer.save(update_fields=["name"])
        self.admin_credentials()
        response = self.client.get(
            "/api/tally/ledgers/unmatched/", {"connection": self.connection.id}
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        suggestions = response.data["suggestions"]
        self.assertEqual(len(suggestions), 1)
        self.assertEqual(suggestions[0]["ledger_id"], self.ledger.id)
        self.assertEqual(suggestions[0]["suggestions"][0]["customer_id"], self.customer.id)
        self.assertIn("name", suggestions[0]["suggestions"][0]["evidence"])
        self.ledger.refresh_from_db()
        self.assertIsNone(self.ledger.customer_id)


class LedgerHierarchyClassificationTests(TallyTestBase):
    def sync_hierarchy(self, groups, ledgers):
        self.agent_credentials()
        response = self.start_sync(timezone.now(), total=len(ledgers))
        self.assertEqual(response.status_code, 201, response.data)
        sync_id = response.data["sync_id"]
        response = self.upload_groups(sync_id, groups)
        self.assertEqual(response.status_code, 200, response.data)
        response = self.upload_ledgers(sync_id, 0, ledgers)
        self.assertEqual(response.status_code, 200, response.data)
        response = self.finalize(sync_id)
        self.assertEqual(response.status_code, 200, response.data)

    def test_direct_and_nested_missing_gstin_are_customers_and_visible_in_mapping(self):
        groups = self.standard_groups() + [
            {"external_id": "g-city", "name": "Chennai", "parent_external_id": "g-north", "path": "Chennai"},
        ]
        ledgers = [
            self.ledger("direct"),
            self.ledger("nested", "Nested Customer", group="g-city"),
        ]
        for ledger in ledgers:
            ledger["is_customer"] = False  # Old connector flags are not authoritative.
            ledger["gstin"] = ""
        before = Customer.objects.count()
        self.sync_hierarchy(groups, ledgers)
        for ledger in TallyLedger.objects.filter(connection=self.connection):
            self.assertEqual(ledger.party_type, "CUSTOMER")
            self.assertTrue(ledger.is_customer)
            self.assertIsNotNone(ledger.customer_id)
        self.assertEqual(Customer.objects.count(), before + 2)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.agent_id, self.agent.id)
        self.admin_credentials()
        response = self.client.get("/api/tally/customer-mapping/", {"connection": self.connection.id})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data["ledgers"]["count"], 2)
        self.assertEqual({x["party_type"] for x in response.data["ledgers"]["results"]}, {"CUSTOMER"})
        result = auto_link_ledgers(self.company.id, self.connection)
        self.assertEqual(result["linked"], 0)
        self.assertEqual(result["skipped_invalid_or_missing"], 0)

    def test_parent_foreign_key_hierarchy_is_traversed_without_external_id(self):
        root = TallyLedgerGroup.objects.create(
            company=self.company, connection=self.connection,
            external_id="fk-root", name="Sundry Debtors", path="Sundry Debtors",
        )
        child = TallyLedgerGroup.objects.create(
            company=self.company, connection=self.connection,
            external_id="fk-child", name="Chennai", parent=root,
            path="Sundry Debtors/Chennai",
        )
        TallyLedger.objects.create(
            company=self.company, connection=self.connection,
            external_id="fk-ledger", name="No GSTIN", parent_group=child,
        )
        self.assertEqual(
            group_party_types(self.company.id, self.connection.id)["fk-child"],
            "CUSTOMER",
        )

    def test_parent_reference_by_name_and_case_is_resolved(self):
        groups = [
            {"external_id": "guid-root", "name": "Sundry Debtors",
             "path": "Sundry Debtors"},
            {"external_id": "guid-rasheed", "name": "Rasheed",
             "parent_external_id": "sundry debtors",
             "path": "Sundry Debtors/Rasheed"},
        ]
        self.sync_hierarchy(groups, [self.ledger("rasheed-ledger", group="guid-rasheed")])
        ledger = TallyLedger.objects.get(external_id="rasheed-ledger")
        self.assertEqual(ledger.party_type, "CUSTOMER")
        self.assertTrue(ledger.is_customer)
        rasheed = TallyLedgerGroup.objects.get(external_id="guid-rasheed")
        self.assertEqual(rasheed.parent.external_id, "guid-root")

    def test_supplier_and_misleading_ledger_or_path_names(self):
        groups = [
            {"external_id": "credit", "name": "Sundry Creditors"},
            {"external_id": "vendor", "name": "Vendors", "parent_external_id": "credit"},
            {"external_id": "other", "name": "Expenses", "path": "Sundry Debtors/Expenses"},
        ]
        self.sync_hierarchy(groups, [self.ledger("supplier", group="vendor"),
            self.ledger("other", name="Sundry Debtors Customer", group="other")])
        supplier = TallyLedger.objects.get(external_id="supplier")
        self.assertEqual(supplier.party_type, "SUPPLIER")
        self.assertFalse(supplier.is_customer)
        self.assertEqual(TallyLedger.objects.get(external_id="other").party_type, "OTHER")

    def test_group_move_reclassifies_existing_descendants_without_changing_links(self):
        groups = self.standard_groups() + [{"external_id": "credit", "name": "Sundry Creditors"}]
        self.sync_hierarchy(groups, [self.ledger(group="g-north")])
        ledger = TallyLedger.objects.get(connection=self.connection, external_id="l-1")
        ledger.customer = self.customer
        ledger.save()
        groups[1]["parent_external_id"] = "credit"
        # A stale display path must not override changed ancestry.
        self.sync_hierarchy(groups, [self.ledger(group="g-north")])
        ledger.refresh_from_db()
        self.assertEqual(ledger.party_type, "SUPPLIER")
        self.assertFalse(ledger.is_customer)
        self.assertEqual(ledger.customer_id, self.customer.id)
        self.assertEqual(TallyLedger.objects.filter(connection=self.connection).count(), 1)
        self.customer.refresh_from_db()
        self.assertEqual(self.customer.agent_id, self.agent.id)

    def test_ledger_move_updates_existing_classification(self):
        groups = self.standard_groups() + [{"external_id": "cash", "name": "Cash-in-Hand"}]
        self.sync_hierarchy(groups, [self.ledger()])
        self.sync_hierarchy(groups, [self.ledger(group="cash")])
        ledger = TallyLedger.objects.get(connection=self.connection, external_id="l-1")
        self.assertEqual(ledger.party_type, "OTHER")
        self.assertFalse(ledger.is_customer)

    def test_cycles_are_bounded_and_unknown(self):
        groups = [
            {"external_id": "a", "name": "A", "parent_external_id": "b"},
            {"external_id": "b", "name": "B", "parent_external_id": "a"},
            {"external_id": "self", "name": "Self", "parent_external_id": "self"},
        ]
        self.sync_hierarchy(groups, [self.ledger("cycle", group="a"), self.ledger("self", group="self")])
        self.assertFalse(TallyLedger.objects.filter(connection=self.connection, is_customer=True).exists())
        self.assertEqual(set(TallyLedger.objects.values_list("party_type", flat=True)), {"OTHER"})

    def test_tenant_and_tally_company_group_ids_do_not_leak(self):
        second_connection = TallyCompanyConnection.objects.create(
            company=self.company, external_id="second", name="Second", is_enabled=False)
        for connection in (self.other_connection, second_connection):
            group = TallyLedgerGroup.objects.create(company=connection.company, connection=connection,
                external_id="g-root", name="Sundry Debtors", path="Sundry Debtors")
            TallyLedger.objects.create(company=connection.company, connection=connection,
                external_id="l-1", name="Other ledger", parent_group=group,
                party_type="CUSTOMER", is_customer=True)
        self.sync_hierarchy([{"external_id": "g-root", "name": "Expenses", "parent_external_id": "foreign"}], [self.ledger()])
        self.assertEqual(TallyLedger.objects.get(connection=self.connection).party_type, "OTHER")
        for connection in (self.other_connection, second_connection):
            self.assertEqual(TallyLedger.objects.get(connection=connection).party_type, "CUSTOMER")
        self.admin_credentials()
        response = self.client.get("/api/tally/customer-mapping/", {"connection": self.other_connection.id})
        self.assertEqual(response.status_code, 404)


class BrandlessAgentVisibilityTests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.brandless_agent_user = User.objects.create_user(
            username="agent-unbranded",
            email="agent-unbranded@example.com",
            password="pass1234",
            role="AGENT",
        )
        self.brandless_agent = Agent.objects.create(
            user=self.brandless_agent_user, contact="444"
        )
        self.brandless_customer = Customer.objects.create(
            name="Unbranded Customer",
            contact="555",
            agent=self.brandless_agent,
        )
        self.group = TallyLedgerGroup.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="g-debtors",
            name="Sundry Debtors",
            path="Sundry Debtors",
        )
        self.ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="ledger-unbranded",
            name="Unbranded Customer",
            parent_group=self.group,
            group_path="Sundry Debtors",
            is_customer=True,
        )

    def test_assignment_rejects_unowned_agent(self):
        self.admin_credentials()
        response = self.client.get("/api/tally/agents/")
        self.assertNotIn("agent-unbranded", {row["username"] for row in response.data})
        response = self.client.post("/api/tally/assignments/", {
            "agent": self.brandless_agent.pk, "group": self.group.pk}, format="json")
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(TallyAgentGroupAssignment.objects.filter(
            agent=self.brandless_agent, group=self.group, company=self.company).exists())

    def test_manual_mapping_rejects_unowned_customer(self):
        self.admin_credentials()
        response = self.client.post(f"/api/tally/ledgers/{self.ledger.pk}/link/", {
            "customer_id": self.brandless_customer.pk}, format="json")
        self.assertEqual(response.status_code, 400)

    def test_auto_match_excludes_unowned_customers(self):
        self.brandless_customer.gst = "27AAPFU0939F1ZV"
        self.brandless_customer.save()
        self.ledger.gstin = "27AAPFU0939F1ZV"
        self.ledger.save()
        self.assertEqual(auto_link_ledgers(self.company.pk, self.connection)["linked"], 0)


class ImporterAttributionTests(TallyTestBase):
    def connector_key(self):
        self.admin_credentials()
        response = self.client.post(
            "/api/tally/connector-keys/", {"name": "Attribution"}, format="json"
        )
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        self.client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {response.data['api_key']}"
        )
        return response.data["api_key"]

    def start(self, **extra):
        payload = {
            "source_snapshot_at": timezone.now().isoformat(),
            "tally_company_identifier": self.connection.external_id,
            "expected_batches": 1,
            "total_ledger_count": 0,
        }
        payload.update(extra)
        return self.client.post("/api/tally/sync/start/", payload, format="json")

    def test_api_key_run_attributes_registered_agent(self):
        self.connector_key()
        response = self.start(agent_identifier=str(self.tally_agent.identifier))
        self.assertEqual(response.status_code, status.HTTP_201_CREATED, response.data)
        run = TallySyncRun.objects.get(sync_id=response.data["sync_id"])
        self.assertEqual(run.agent_id, self.tally_agent.id)

    def test_api_key_run_rejects_unknown_agent(self):
        self.connector_key()
        response = self.start(agent_identifier=str(uuid.uuid4()))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("agent_identifier", response.data)

    def test_agent_auth_rejects_mismatched_agent_identifier(self):
        token = self.tally_agent.issue_token()
        self.tally_agent.save()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        response = self.start(agent_identifier=str(uuid.uuid4()))
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("agent_identifier", response.data)


class ImporterDiagnosticsTests(TallyTestBase):
    def make_run(self):
        return TallySyncRun.objects.create(
            company=self.company,
            connection=self.connection,
            sync_id=uuid.uuid4(),
            source_snapshot_at=timezone.now(),
            expected_batches=1,
            total_ledger_count=0,
        )

    def test_upsert_preserves_unknown_inventory_capability(self):
        run = self.make_run()
        upsert_voucher_types(run, [{
            "external_id": "sales-guid",
            "name": "Sales",
            "numbering_method": "Default",
            "is_inventory_voucher": None,
        }])
        voucher = TallyVoucherType.objects.get(external_id="sales-guid")
        self.assertIsNone(voucher.is_inventory_voucher)

        upsert_voucher_types(run, [{"external_id": "sales-guid", "name": "Sales"}])
        voucher.refresh_from_db()
        self.assertIsNone(voucher.is_inventory_voucher)

        upsert_voucher_types(run, [{
            "external_id": "sales-guid",
            "name": "Sales",
            "is_inventory_voucher": False,
        }])
        voucher.refresh_from_db()
        self.assertIs(voucher.is_inventory_voucher, False)

    def test_readiness_reports_unverified_inventory_capability_as_warning(self):
        TallyVoucherType.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="sales-guid",
            name="Sales",
            numbering_method="Automatic",
            is_inventory_voucher=None,
        )
        readiness = accounting_config_readiness(
            self.connection, {"voucher_type": "Sales", "voucher_mode": "INVENTORY"}
        )
        issue = next(
            item for item in readiness["issues"]
            if item["code"] == "voucher_inventory_capability_unverified"
        )
        self.assertEqual(issue["severity"], "error")
        self.assertTrue(issue["invoice_blocking"])

    def test_readiness_reports_explicit_non_inventory_and_invalid_numbering(self):
        TallyVoucherType.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="sales-guid",
            name="Sales",
            numbering_method="Manual",
            is_inventory_voucher=False,
        )
        readiness = accounting_config_readiness(
            self.connection, {"voucher_type": "Sales", "voucher_mode": "INVENTORY"}
        )
        codes = {item["code"]: item for item in readiness["issues"]}
        self.assertIn("voucher_type_not_inventory", codes)
        self.assertTrue(codes["voucher_type_not_inventory"]["invoice_blocking"])
        self.assertIn("voucher_numbering_invalid", codes)
        self.assertTrue(codes["voucher_numbering_invalid"]["invoice_blocking"])

    def test_invoice_blocking_is_independent_of_severity(self):
        non_blocking_error = diagnostic(
            "connector_run_unattributed", "Run is unattributed", "error",
            invoice_blocking=False,
        )
        blocking_warning = diagnostic(
            "example_warning", "Warning", "warning", invoice_blocking=True,
        )
        self.assertFalse(non_blocking_error["invoice_blocking"])
        self.assertTrue(blocking_warning["invoice_blocking"])
        self.assertTrue(diagnostic("default_error", "Error")["invoice_blocking"])
        self.assertFalse(
            diagnostic("default_warning", "Warning", "warning")["invoice_blocking"]
        )
