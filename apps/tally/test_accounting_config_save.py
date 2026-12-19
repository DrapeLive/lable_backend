from apps.tally import test_approval
from apps.tally.models import (
    TallyLedger,
    TallyLedgerGroup,
    TallyStockMaster,
    TallyUnitOfMeasure,
    TallyVoucherType,
)
from apps.tally.tests import TallyTestBase


class AccountingConfigSaveTests(test_approval.ApprovalReadinessTests):
    """Invoice Setup save must persist drafts; HSN/unit only block invoices."""

    def _patch(self, body):
        self.admin_credentials()
        return self.client.patch(
            f"/api/tally/connections/{self.connection.pk}/",
            {"accounting_config": body},
            format="json",
        )

    def _base(self, **updates):
        body = {
            "invoice_representation": "INVENTORY",
            "voucher_type_id": self.voucher.pk,
            "sales_ledger_id": self.sales_ledger.pk,
            "unit_id": self.unit.pk,
            "supplier_state": "Maharashtra",
            "supplier_state_code": "27",
            "supplier_gstin": "27ABCDE1234F1Z5",
            "tally_stock_deduction_allowed": True,
            "tax_ledgers": [
                {"ledger_id": self.cgst_ledger.pk, "rate": "2.5", "kind": "CGST"},
                {"ledger_id": self.sgst_ledger.pk, "rate": "2.5", "kind": "SGST"},
            ],
        }
        body.update(updates)
        return body

    def test_draft_save_with_hsn_less_master_succeeds_and_lists_blocker(self):
        master = TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="m-nohsn", name="Junior Shirt", hsn="", unit="pcs",
        )
        response = self._patch(self._base(invoice_stock_master_id=master.pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["saved"])
        self.assertFalse(response.data["ready"])
        codes = [issue["code"] for issue in response.data["blocking"]]
        self.assertIn("invoice_stock_master_incomplete", codes)
        blocker = next(
            issue for issue in response.data["blocking"]
            if issue["code"] == "invoice_stock_master_incomplete"
        )
        self.assertIn("Junior Shirt", blocker["message"])
        self.assertEqual(response.data["accounting_config_state"], "NEEDS_REVIEW")
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.accounting_config["invoice_stock_master_id"], master.pk)
        self.assertEqual(self.connection.accounting_config["invoice_stock_master_name"], "Junior Shirt")
        self.assertEqual(self.connection.accounting_config["unit"], "pcs")

    def test_valid_save_with_complete_master_is_verified(self):
        master = TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="m-done", name="Finished Shirt", hsn="62052000", unit="pcs",
        )
        response = self._patch(self._base(invoice_stock_master_id=master.pk))
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["ready"], response.data)
        self.assertEqual(response.data["accounting_config_state"], "VERIFIED")

    def test_partial_draft_save_persists_and_reloads(self):
        response = self._patch({
            "invoice_representation": "INVENTORY",
            "supplier_state": "Kerala",
            "supplier_state_code": "32",
            "tax_ledgers": [],
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data["ready"])
        codes = [issue["code"] for issue in response.data["blocking"]]
        self.assertIn("voucher_type_missing", codes)
        self.assertIn("sales_ledger_missing", codes)
        self.assertEqual(response.data["accounting_config_state"], "NEEDS_REVIEW")
        self.connection.refresh_from_db()
        self.assertEqual(self.connection.accounting_config["invoice_representation"], "INVENTORY")
        self.assertEqual(self.connection.accounting_config["supplier_state"], "Kerala")

    def test_invalid_state_code_still_rejected_on_save(self):
        response = self._patch(self._base(supplier_state_code="99"))
        self.assertEqual(response.status_code, 400)
