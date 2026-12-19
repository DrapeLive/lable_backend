from copy import deepcopy
from datetime import timedelta
from decimal import Decimal

from django.test import override_settings
from django.utils import timezone
from apps.orders.serializers import DispatchInvoiceSerializer
from apps.tally.invoicing import group_invoice_items
from apps.tally.models import TallyConnectorApiKey, TallyStockMaster, TallyInvoiceSyncJob
from apps.tally.services import _outbound_invoice_snapshot, enqueue_dispatch_invoice
from apps.tally import test_approval
from apps.tally.tests import TallyTestBase


class PriceWiseInvoiceFlowTests(test_approval.ApprovalReadinessTests):

    def approve(self, invoice):
        self.admin_credentials()
        response = self.client.post(f"/api/orders/invoices/{invoice.pk}/", {}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        invoice.refresh_from_db()
        return response

    def test_readiness_resolves_unfrozen_items_without_writing(self):
        invoice = self.make_invoice(item_snapshot=[{
            "order_item_id": self.order_item.pk, "item_name": "Design A",
            "item_price": "100", "quantity": 10, "piece_count": 1,
        }])
        before = deepcopy(invoice.item_snapshot)
        self.admin_credentials()
        response = self.client.get(f"/api/tally/invoices/{invoice.pk}/readiness/", {"connection": self.connection.pk})
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["ready"], response.data)
        self.assertEqual(Decimal(response.data["total"]), Decimal("1050"))
        self.assertEqual(response.data["grouped_lines"][0]["stock_mapping_status"], "VERIFIED")
        invoice.refresh_from_db()
        self.assertEqual(invoice.item_snapshot, before)
        self.assertEqual(invoice.approved_tally_snapshot, {})

    def test_price_groups_merge_all_designs_and_sort_numerically(self):
        rows = [
            {"item_price": "350", "quantity": 1, "piece_count": 2, "item_name": "C"},
            {"item_price": "90", "quantity": 2, "piece_count": 3, "item_name": "A"},
            {"item_price": "90.00", "quantity": 1, "piece_count": 4, "item_name": "B"},
        ]
        lines = group_invoice_items(rows)
        self.assertEqual([Decimal(x["rate"]) for x in lines], [Decimal("90"), Decimal("350")])
        self.assertEqual(lines[0]["quantity_pieces"], 10)
        self.assertEqual(Decimal(lines[0]["amount"]), Decimal("900"))
        self.assertEqual([x["item_name"] for x in lines[0]["original_items"]], ["A", "B"])

    def test_distinct_rates_on_one_approved_stock_master_keep_item_references(self):
        rows = [
            {"order_item_id": 11, "item_name": "Variant A", "item_price": "330",
             "quantity": 55, "piece_count": 1, "verified_tally_stock_identity": "junior-guid",
             "tally_stock_item_name": "Juniour Shirt", "hsn": "62052000", "unit": "pcs",
             "stock_mapping_status": "VERIFIED"},
            {"order_item_id": 12, "item_name": "Variant B", "item_price": "350",
             "quantity": 20, "piece_count": 1, "verified_tally_stock_identity": "junior-guid",
             "tally_stock_item_name": "Juniour Shirt", "hsn": "62052000", "unit": "pcs",
             "stock_mapping_status": "VERIFIED"},
        ]
        lines = group_invoice_items(rows)
        self.assertEqual([(x["rate"], x["quantity_pieces"], x["amount"])
                          for x in lines], [("330", 55, "18150.00"), ("350", 20, "7000.00")])
        self.assertEqual([x["original_items"][0]["order_item_id"] for x in lines], [11, 12])
        self.assertEqual([x["tally_stock_item_name"] for x in lines], ["Juniour Shirt"] * 2)

    def test_shared_master_sends_tally_name_separately_from_identity(self):
        master = TallyStockMaster.objects.create(company=self.company, connection=self.connection,
            external_id="7c69f0d3-10bb-4315-8ec0-48659030aa22", name="Finished Shirts",
            hsn="62052000", unit="pcs")
        self.connection.accounting_config["invoice_stock_master_id"] = master.pk
        self.connection.save()
        invoice = self.make_invoice(item_snapshot=[
            {"item_price": "100", "quantity": 4, "piece_count": 1, "item_name": "A"},
            {"item_price": "100", "quantity": 6, "piece_count": 1, "item_name": "B"},
        ])
        response = self.approve(invoice)
        line = response.data["grouped_lines"][0]
        self.assertEqual(len(response.data["grouped_lines"]), 1)
        self.assertEqual(line["tally_stock_item_name"], "Finished Shirts")
        self.assertEqual(line["verified_tally_stock_identity"], master.external_id)
        self.assertEqual(line["quantity_pieces"], 10)

    def test_approval_freezes_customer_mapping_tax_and_accounting(self):
        invoice = self.make_invoice()
        preview = DispatchInvoiceSerializer(invoice).data
        self.approve(invoice)
        frozen = deepcopy(invoice.approved_tally_snapshot)
        self.assertEqual(Decimal(preview["total"]), invoice.total)
        self.assertEqual(invoice.tax, Decimal("50"))
        self.connection.accounting_config["sales_ledger"] = "Changed Sales"
        self.connection.accounting_config["tax_ledgers"] = []
        self.connection.save()
        self.customer.gst = ""
        self.customer.state_code = "07"
        self.customer.name = "Edited customer"
        self.customer.save()
        self.ledger_row.name = "Edited ledger"
        self.ledger_row.save()
        invoice.refresh_from_db()
        job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL", self.connection)
        self.assertEqual(job.invoice_snapshot, frozen)
        self.assertEqual(_outbound_invoice_snapshot(invoice, self.connection, self.ledger_row), frozen)

    def test_local_and_interstate_use_only_applicable_configured_taxes(self):
        self.connection.accounting_config["tax_ledgers"].append({
            "ledger": "Output IGST", "rate": "5", "kind": "IGST",
        })
        self.connection.save()
        invoice = self.make_invoice()
        local = _outbound_invoice_snapshot(invoice, self.connection, self.ledger_row)
        self.assertEqual([x["ledger"] for x in local["tax_allocations"]], ["Output CGST", "Output SGST"])
        self.customer.place_of_supply_code = "07"
        self.customer.place_of_supply = "Delhi"
        self.customer.save()
        interstate = _outbound_invoice_snapshot(invoice, self.connection, self.ledger_row)
        self.assertEqual([x["ledger"] for x in interstate["tax_allocations"]], ["Output IGST"])
        self.assertEqual(Decimal(local["total"]), Decimal(interstate["total"]))

    def test_invoice_is_tenant_scoped_even_after_approval(self):
        invoice = self.make_invoice()
        self.approve(invoice)
        TallyTestBase.admin_credentials(self, self.other_admin)
        self.assertEqual(self.client.get(f"/api/orders/invoices/{invoice.pk}/").status_code, 403)
        self.assertEqual(self.client.post(f"/api/orders/invoices/{invoice.pk}/", {}, format="json").status_code, 403)

    @override_settings(TALLY_OUTBOUND_WRITES_ENABLED=True)
    def test_historical_validation_only_stays_held_even_with_write_flag(self):
        invoice = self.make_invoice()
        self.approve(invoice)
        job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL", self.connection)
        frozen = deepcopy(job.invoice_snapshot)
        job.status = "VALIDATION_ONLY"
        job.save()
        same = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL", self.connection)
        self.assertEqual(same.pk, job.pk)
        self.assertEqual(same.status, "VALIDATION_ONLY")
        self.assertEqual(same.invoice_snapshot, frozen)
        self.assertEqual(TallyInvoiceSyncJob.objects.filter(invoice=invoice).count(), 1)

    def test_unknown_outcome_can_only_queue_read_only_reconciliation(self):
        invoice = self.make_invoice()
        self.approve(invoice)
        job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL", self.connection)
        job.status = "NEEDS_REVIEW"
        job.save()
        self.admin_credentials()
        path = f"/api/tally/invoice-sync/{job.pk}/retry/"
        self.assertEqual(self.client.post(path, {}, format="json").status_code, 400)
        response = self.client.post(path, {"reconcile_only": True}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertTrue(response.data["reconciliation_only"])
        self.agent_credentials()
        # Older connectors must never receive a read-only job as an ordinary write.
        self.assertIsNone(self.client.get("/api/tally/connector/invoice-sync/").data["job"])
        claim = self.client.get("/api/tally/connector/invoice-sync/", {"supports_invoice_reconciliation": "true"})
        self.assertEqual(claim.data["job"]["id"], job.pk)

    def test_claimed_invoice_accepts_connector_needs_review_report(self):
        invoice = self.make_invoice()
        self.approve(invoice)
        job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL", self.connection)
        job.reconciliation_only = True
        job.save(update_fields=["reconciliation_only"])
        self.agent_credentials()
        self.assertEqual(self.client.get("/api/tally/connector/invoice-sync/", {"supports_invoice_reconciliation": "true"}).data["job"]["id"], job.pk)
        response = self.client.post(f"/api/tally/connector/invoice-sync/{job.pk}/report/", {
            "status": "NEEDS_REVIEW", "error_code": "OUTCOME_UNKNOWN",
            "error_message": "Tally rejected import: CREATED=0",
            "tally_voucher_identifier": "", "tally_voucher_number": "",
            "tally_voucher_date": "", "reconciliation_details": None,
            "is_optional": None, "voucher_state": "", "reconciliation_status": "REQUIRED",
            "tally_company_identifier": self.connection.external_id,
        }, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        job.refresh_from_db()
        self.assertEqual(job.status, "NEEDS_REVIEW")
        self.assertEqual(job.error_code, "OUTCOME_UNKNOWN")
        self.assertFalse(job.tally_voucher_identifier)

    @override_settings(TALLY_TEST_IMPORT_ENABLED=True, TALLY_TEST_COMPANY_IDENTIFIERS=frozenset({"Tally-A"}))
    def test_other_job_for_same_invoice_cannot_be_claimed_after_first_claim(self):
        invoice = self.make_invoice()
        self.approve(invoice)
        standard = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL", self.connection)
        test_job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL", self.connection,
                                            job_type="TEST_IMPORT", confirmed_at=timezone.now())
        self.connection.is_test_company = True
        self.connection.verified_company_identifier = "Tally-A"
        self.connection.test_connector_identifier = str(self.tally_agent.identifier)
        self.connection.save()
        TallyInvoiceSyncJob.objects.filter(pk__in=[standard.pk, test_job.pk]).update(reconciliation_only=True)
        self.agent_credentials()
        url = "/api/tally/connector/invoice-sync/"
        self.assertEqual(self.client.get(url, {"supports_invoice_reconciliation": "true"}).data["job"]["id"], standard.pk)
        self.assertIsNone(self.client.get(url, {"supports_invoice_reconciliation": "true"}).data["job"])
        for status_value in ("NEEDS_REVIEW", "SYNCED"):
            standard.status = status_value
            standard.save(update_fields=["status"])
            self.assertIsNone(self.client.get(url, {"supports_invoice_reconciliation": "true"}).data["job"])
        test_job.refresh_from_db()
        self.assertEqual(test_job.status, "QUEUED")
        self.assertEqual(test_job.attempt_count, 0)

    def test_changed_job_snapshot_is_not_claimable(self):
        invoice = self.make_invoice()
        self.approve(invoice)
        job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL", self.connection)
        job.invoice_snapshot["tally_stock_deduction_allowed"] = not job.invoice_snapshot["tally_stock_deduction_allowed"]
        job.save(update_fields=["invoice_snapshot"])
        self.agent_credentials()
        self.assertIsNone(self.client.get("/api/tally/connector/invoice-sync/").data["job"])
        job.refresh_from_db()
        self.assertEqual(job.status, "QUEUED")
        self.assertEqual(job.attempt_count, 0)

    @override_settings(TALLY_OUTBOUND_WRITES_ENABLED=True)
    def test_claim_owner_and_duplicate_report_delivery(self):
        invoice = self.make_invoice()
        self.approve(invoice)
        job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL", self.connection)
        job.reconciliation_only = True
        job.save(update_fields=["reconciliation_only"])
        self.agent_credentials()
        self.client.get("/api/tally/connector/invoice-sync/", {"supports_invoice_reconciliation": "true"})
        other = TallyConnectorApiKey(company=self.company, name="Second connector")
        token = other.issue_key()
        other.save()
        body = {"status": "SYNCED", "reconciliation_status": "VERIFIED",
            "tally_company_identifier": self.connection.external_id,
            "tally_voucher_identifier": "voucher-1", "tally_voucher_number": "S-1",
            "tally_voucher_date": "2026-11-07", "voucher_state": "REGULAR_VERIFIED",
            "is_optional": False}
        path = f"/api/tally/connector/invoice-sync/{job.pk}/report/"
        self.agent_credentials(token)
        self.assertEqual(self.client.post(path, body, format="json").status_code, 403)
        self.agent_credentials()
        self.assertEqual(self.client.post(path, body, format="json").status_code, 200)
        self.assertEqual(self.client.post(path, body, format="json").status_code, 200)
        self.assertEqual(job.actions.filter(action="CONNECTOR_RESULT").count(), 1)

    def test_invoice_setup_rejects_foreign_master_and_invalid_tax_rate(self):
        master = TallyStockMaster.objects.create(company=self.other_company, connection=self.other_connection,
            external_id="foreign", name="Foreign", hsn="6205", unit="pcs")
        self.admin_credentials()
        body = deepcopy(self.connection.accounting_config)
        body["invoice_stock_master_id"] = master.pk
        response = self.client.patch(f"/api/tally/connections/{self.connection.pk}/",
            {"accounting_config": body}, format="json")
        self.assertEqual(response.status_code, 404)
        body.pop("invoice_stock_master_id")
        body["tax_ledgers"][0]["rate"] = "NaN"
        response = self.client.patch(f"/api/tally/connections/{self.connection.pk}/",
            {"accounting_config": body}, format="json")
        self.assertEqual(response.status_code, 400)
