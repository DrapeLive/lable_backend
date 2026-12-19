from uuid import uuid4

from apps.business.datasets import advance_workspace_revision, operating_context
from apps.business.test_phase_one_cutover import headers

from .models import TallyLedger, TallyLedgerGroup
from .test_activation import ActivationFixture


class AccountingPreferencesTests(ActivationFixture):
    def test_only_workspace_approved_schedule_operations_can_change(self):
        url = f"/api/tally/connections/{self.first.pk}/schedule/"
        workspace = headers(self.brand)
        key = f"{self.brand.pk}:{operating_context(self.brand.pk).event_scope}"
        admin = self.admin_api()
        with self.settings(TALLY_SCHEDULE_INTERVALS={key: {"master": 600, "invoice_poll": 60}}):
            self.assertEqual(admin.get(url, **workspace).data["intervals"]["master"], 600)
            self.assertEqual(admin.patch(url, {"intervals": {"outstanding": 600}}, format="json", **workspace).status_code, 400)
            self.assertEqual(admin.patch(url, {"intervals": {"master": 10}}, format="json", **workspace).status_code, 400)
            result = admin.patch(url, {"intervals": {"master": 300, "invoice_poll": None}}, format="json", **workspace)
            self.assertEqual(result.status_code, 200, result.data)
            self.assertEqual(admin.get(url, **workspace).data["intervals"], {"master": 300, "invoice_poll": None})
            self.assertEqual(self.admin_api(self.agent.user).get(url, **workspace).status_code, 403)
            advance_workspace_revision(tenant=self.brand, expected_revision=1)
            self.assertEqual(admin.get(url, **workspace).status_code, 409)
            self.assertEqual(admin.get(url, **headers(self.brand)).data["intervals"], {})

    def test_customer_sales_preference_validates_master_and_workspace(self):
        group = TallyLedgerGroup.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
                                                name="Sales Accounts", path="Sales Accounts")
        sales = TallyLedger.objects.create(company=self.brand, connection=self.first, external_id=str(uuid4()),
                                           name="Retail sales", parent_group=group)
        admin = self.admin_api()
        workspace = headers(self.brand)
        url = f"/api/tally/customers/{self.customer.pk}/sales-preference/"
        rejected = admin.patch(url, {"sales_ledger_id": self.ledger.pk}, format="json", **workspace)
        self.assertEqual(rejected.status_code, 400)
        saved = admin.patch(url, {"sales_ledger_id": sales.pk}, format="json", **workspace)
        self.assertEqual(saved.status_code, 200, saved.data)
        self.assertEqual(admin.get(url, **workspace).data["preference"]["ledger_id"], sales.pk)
        self.assertEqual(self.admin_api(self.agent.user).get(url, **workspace).status_code, 403)
        advance_workspace_revision(tenant=self.brand, expected_revision=1)
        self.assertEqual(admin.get(url, **workspace).status_code, 409)
        self.assertEqual(admin.get("/api/tally/ledgers/", **workspace).status_code, 409)
