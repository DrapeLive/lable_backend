from datetime import timedelta
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.test import override_settings
from django.utils import timezone
from apps.business.models import Brand
from apps.customers.models import Customer
from apps.orders.models import Order, OrderItem, DispatchInvoice
from .tests import TallyTestBase
from .models import TallyConnectorApiKey, TallyLedger, TallySyncRequest, TallySyncRun, TallyInvoiceSyncJob, TallyVoucherType, TallyStockMaster, TallyInvoiceSyncAction
from .services import enqueue_dispatch_invoice, _outbound_invoice_snapshot, invoice_validation_errors, _snapshot_references_stale_masters, _caller_details


@override_settings(
    PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"],
    TALLY_OUTBOUND_WRITES_ENABLED=False,
)
class SyncAuditTests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.customer.state = "Maharashtra"
        self.customer.state_code = "27"
        self.customer.gst = "27ABCDE1234F1Z5"
        self.customer.gst_registration_type = "REGULAR"
        self.customer.save()
        self.connection.accounting_config = {"voucher_type": "Sales", "sales_ledger": "Sales",
            "voucher_mode": "INVENTORY", "invoice_representation": "INVENTORY",
            "unit": "pcs", "supplier_state": "Maharashtra",
            "supplier_state_code": "27", "supplier_gstin": "27ABCDE1234F1Z5",
            "tax_ledgers": [
                {"ledger": "Output CGST", "rate": "2.5", "kind": "CGST"},
                {"ledger": "Output SGST", "rate": "2.5", "kind": "SGST"}]}
        self.connection.verified_company_identifier = self.connection.external_id
        self.connection.save()
        self.ledger_row = TallyLedger.objects.create(company=self.company, connection=self.connection,
            external_id="party", name="Customer", customer=self.customer, is_customer=True,
            group_path="Sundry Debtors")
        self.sales_ledger_row = TallyLedger.objects.create(company=self.company, connection=self.connection,
            external_id="sales", name="Sales", group_path="Primary -> Sales Accounts")
        TallyVoucherType.objects.create(company=self.company, connection=self.connection,
            external_id="vt-sales", name="Sales", is_inventory_voucher=True, numbering_method="Automatic")

    def api_key_credentials(self):
        api_key = TallyConnectorApiKey(company=self.company, name="API test")
        raw_key = api_key.issue_key()
        api_key.save()
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {raw_key}")
        return raw_key

    def invoice(self):
        order = Order.objects.create(customer=self.customer, agent=self.agent, status="DISPATCHED")
        return DispatchInvoice.objects.create(original_order=order, dispatch_order=order, customer=self.customer,
            invoice_number="INV-A", sequence=1, subtotal=Decimal("55380"), tax=Decimal("2769"), total=Decimal("58149"),
            review_status="APPROVED", dispatched_at=timezone.now(), item_snapshot=[
                {"item_price": str(rate), "quantity": qty, "piece_count": 1, "tax": "0",
                 "stock_mapping_status": "VERIFIED", "verified_tally_stock_identity": "Junior Shirt - Size 20 x 36",
                 "stock_item_description": "Junior Shirt - Size 20 x 36", "hsn": "62052000", "unit": "pcs"}
                for rate, qty in [(330, 9), (340, 80), (350, 53), (360, 9), (380, 9)]])

    def test_sync_request_is_durable_idempotent_and_offline_is_visible(self):
        self.admin_credentials()
        first = self.client.post("/api/tally/sync-requests/", {"connection": self.connection.pk}, format="json")
        second = self.client.post("/api/tally/sync-requests/", {"connection": self.connection.pk}, format="json")
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 200)
        self.assertEqual(first.data["id"], second.data["id"])
        self.assertFalse(first.data["connector_online"])
        self.assertEqual(TallySyncRequest.objects.count(), 1)

    def test_delete_connection_endpoint(self):
        self.admin_credentials()
        fresh_conn = self.company.tally_connections.create(name="To Delete", external_id="to-delete-1")
        
        # Fresh connection can be deleted
        res = self.client.delete(f"/api/tally/connections/{fresh_conn.pk}/")
        self.assertEqual(res.status_code, 204)

        # Connection with imported ledgers cannot be deleted
        res_blocked = self.client.delete(f"/api/tally/connections/{self.connection.pk}/")
        self.assertEqual(res_blocked.status_code, 400)
        self.assertIn("imported ledgers", str(res_blocked.data))

    def test_connector_poll_and_completed_run_are_required(self):
        self.admin_credentials()
        row = self.client.post("/api/tally/sync-requests/", {"connection": self.connection.pk}, format="json").data
        self.agent_credentials()
        poll = self.client.get("/api/tally/connector/sync-requests/")
        self.assertEqual(poll.status_code, 200)
        self.assertTrue(poll.data["request"]["connector_online"])
        url = f"/api/tally/connector/sync-requests/{row['id']}/report/"
        self.assertEqual(self.client.post(url, {"status": "COMPLETED"}, format="json").status_code, 400)
        unrelated_run = self.complete_sync(timezone.now(), [self.ledger(external_id="unbound")])
        self.assertEqual(self.client.post(url, {
            "status": "COMPLETED", "sync_run": str(unrelated_run),
        }, format="json").status_code, 400)
        bound_run = self.complete_sync(timezone.now(), [self.ledger(external_id="new")],
                                       sync_request_id=row["id"])
        self.assertEqual(self.client.post(url, {
            "status": "COMPLETED", "sync_run": str(unrelated_run),
        }, format="json").status_code, 400)
        response = self.client.post(url, {"status": "COMPLETED"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["sync_run"], TallySyncRun.objects.get(sync_id=bound_run).pk)
        self.assertEqual(response.data["progress"]["status"], "COMPLETED")
        self.assertEqual(self.client.post(url, {"status": "COMPLETED"}, format="json").status_code, 200)

    def test_sync_id_reuse_cannot_return_another_tenants_run(self):
        existing = self.complete_sync(timezone.now())
        self.agent_credentials(self.other_token)
        response = self.client.post("/api/tally/sync/start/", {
            "tally_company_identifier": self.other_connection.external_id,
            "source_snapshot_at": timezone.now().isoformat(),
            "expected_batches": 1, "total_ledger_count": 1, "sync_id": str(existing),
        }, format="json")
        self.assertEqual(response.status_code, 409, response.data)
        self.assertNotIn(str(existing), str(response.data))

    def test_api_key_connector_can_claim_and_report_sync_request(self):
        self.admin_credentials()
        row = self.client.post("/api/tally/sync-requests/", {"connection": self.connection.pk}, format="json").data
        self.api_key_credentials()
        poll = self.client.get(
            "/api/tally/connector/sync-requests/",
            {"tally_company_identifier": self.connection.external_id},
        )
        self.assertEqual(poll.status_code, 200, poll.data)
        self.assertEqual(poll.data["request"]["id"], row["id"])
        self.assertEqual(poll.data["request"]["status"], "CLAIMED")

        response = self.client.post(
            f"/api/tally/connector/sync-requests/{row['id']}/report/",
            {
                "status": "FAILED",
                "error_message": "connector failed",
                "tally_company_identifier": self.connection.external_id,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "FAILED")

    def test_api_key_connector_can_claim_and_report_invoice_job(self):
        job = enqueue_dispatch_invoice(self.invoice(), self.admin, "MANUAL")
        job.reconciliation_only = True
        job.save(update_fields=["reconciliation_only"])
        self.api_key_credentials()
        poll = self.client.get(
            "/api/tally/connector/invoice-sync/",
            {"tally_company_identifier": self.connection.external_id, "supports_invoice_reconciliation": "true"},
        )
        self.assertEqual(poll.status_code, 200, poll.data)
        self.assertEqual(poll.data["job"]["id"], job.pk)
        self.assertEqual(poll.data["job"]["status"], "CLAIMED")

        response = self.client.post(
            f"/api/tally/connector/invoice-sync/{job.pk}/report/",
            {
                "status": "FAILED",
                "error_message": "connector failed",
                "tally_company_identifier": self.connection.external_id,
            },
            format="json",
        )
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "FAILED")

    def test_expired_admin_claim_unblocks_sync_request(self):
        row = TallySyncRequest.objects.create(
            company=self.company,
            connection=self.connection,
            status="CLAIMED",
            claimed_at=timezone.now() - timedelta(minutes=20),
            claim_expires_at=timezone.now() - timedelta(minutes=5),
        )
        self.admin_credentials()
        listed = self.client.get(f"/api/tally/sync-requests/?connection={self.connection.pk}")
        self.assertEqual(listed.data["results"][0]["status"], "FAILED")
        response = self.client.post("/api/tally/sync-requests/", {"connection": self.connection.pk}, format="json")
        self.assertEqual(response.status_code, 201)
        self.assertNotEqual(response.data["id"], row.pk)
        self.assertEqual(response.data["status"], "QUEUED")

    def test_connector_failure_and_wrong_tenant(self):
        row = TallySyncRequest.objects.create(
            company=self.company, connection=self.connection, status="CLAIMED",
            claimed_by=str(self.tally_agent.identifier), claimed_at=timezone.now(),
            claim_expires_at=timezone.now() + timedelta(minutes=1),
        )
        self.agent_credentials(self.other_token)
        url = f"/api/tally/connector/sync-requests/{row.pk}/report/"
        self.assertEqual(self.client.post(url, {"status": "FAILED"}, format="json").status_code, 404)
        self.agent_credentials()
        response = self.client.post(url, {"status": "FAILED", "error_message": "Tally HTTP port unavailable"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["error_message"], "Connector reported an unsuccessful or uncertain operation.")

    def test_rate_tax_fixture_and_verified_masters(self):
        invoice = self.invoice()
        snapshot = _outbound_invoice_snapshot(invoice, self.connection, self.ledger_row)
        self.assertEqual(len(snapshot["grouped_lines"]), 5)
        self.assertEqual(sum(Decimal(x["amount"]) for x in snapshot["grouped_lines"]), Decimal("55380"))
        self.assertEqual([Decimal(t["amount"]) for t in snapshot["tax_allocations"]], [Decimal("1384.50"), Decimal("1384.50")])
        self.assertEqual(invoice_validation_errors(snapshot), [])
        job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL")
        self.assertEqual(job.status, "QUEUED")
        job.status = "NEEDS_REVIEW"
        job.save()
        self.assertEqual(enqueue_dispatch_invoice(invoice, self.admin, "MANUAL").status, "NEEDS_REVIEW")

    def test_missing_approval_mapping_tax_configuration_blocks_queue(self):
        invoice = self.invoice()
        invoice.review_status = "AWAITING_REVIEW"
        invoice.save()
        self.assertIsNone(enqueue_dispatch_invoice(invoice, self.admin, "MANUAL"))
        invoice.review_status = "APPROVED"
        invoice.item_snapshot[0]["stock_mapping_status"] = "MAPPING_REQUIRED"
        invoice.save()
        self.connection.accounting_config["tax_ledgers"] = []
        self.connection.save()
        job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL")
        self.assertEqual(job.status, "MAPPING_REQUIRED")
        self.assertIn("verified_stock_master_hsn_unit", job.error_message)
        self.assertIn("explicit_tax_allocations", job.error_message)

    def test_expired_claim_is_not_replayed_and_unsafe_retry_is_rejected(self):
        from apps.sync.models import PendingPublicationChanges

        job = enqueue_dispatch_invoice(self.invoice(), self.admin, "MANUAL")
        job.status = "CLAIMED"
        job.claim_expires_at = timezone.now() - timedelta(minutes=1)
        job.save()
        self.agent_credentials()
        pending = PendingPublicationChanges.objects.filter(company_id=self.company.pk)
        before = pending.count()
        response = self.client.get("/api/tally/connector/invoice-sync/")
        self.assertIsNone(response.data["job"])
        self.assertEqual(pending.count(), before + 1)
        event, = pending.latest("pk").entries
        self.assertEqual((event["entity"], event["scope"], event["entity_id"]),
                         ("invoice", "administrators", str(self.connection.pk)))
        self.assertIsNone(self.client.get("/api/tally/connector/invoice-sync/").data["job"])
        self.assertEqual(pending.count(), before + 1)
        job.refresh_from_db()
        self.assertEqual(job.status, "NEEDS_REVIEW")
        self.admin_credentials()
        self.assertEqual(self.client.post(f"/api/tally/invoice-sync/{job.pk}/retry/").status_code, 400)

    def test_synced_cannot_be_reported_when_writes_are_disabled(self):
        job = enqueue_dispatch_invoice(self.invoice(), self.admin, "MANUAL")
        self.agent_credentials()
        path = "/api/tally/connector/invoice-sync/"
        self.assertIsNone(self.client.get(path, {"supports_invoice_reconciliation": "true"}).data["job"])
        # Model a prior, still-live execution claim across a rolling upgrade.
        job.status = "CLAIMED"
        job.claimed_by = str(self.tally_agent.identifier)
        job.claim_expires_at = timezone.now() + timedelta(minutes=1)
        job.save()
        response = self.client.post(f"{path}{job.pk}/report/", {
            "status": "SYNCED", "tally_voucher_identifier": "123",
            "tally_voucher_number": "S-1", "voucher_state": "REGULAR_VERIFIED", "is_optional": False,
        }, format="json")
        self.assertEqual(response.status_code, 400, response.data)
        job.refresh_from_db()
        self.assertEqual(job.status, "CLAIMED")
        self.assertFalse(job.tally_voucher_identifier)

    def test_grouping_preserves_unit_and_master_identity(self):
        invoice = self.invoice()
        invoice.item_snapshot = [invoice.item_snapshot[0], {**invoice.item_snapshot[0], "unit": "boxes"}]
        lines = _outbound_invoice_snapshot(invoice, self.connection, self.ledger_row)["grouped_lines"]
        self.assertEqual(len(lines), 2)
        self.assertEqual({line["unit"] for line in lines}, {"pcs", "boxes"})

    def test_packing_bounds_and_dispatch_with_no_packed_sets_create_no_invoice(self):
        order = Order.objects.create(customer=self.customer, agent=self.agent, status="PENDING")
        item = OrderItem.objects.create(order=order, quantity=2, packed_quantity=0, item_type="gents", size_group="M,L,XL", item_price=10)
        self.admin_credentials()
        for value in (-1, 7):
            response = self.client.patch(f"/api/orders/order-items/{item.pk}/", {"packed_quantity": value}, format="json")
            self.assertEqual(response.status_code, 400, response.data)
        response = self.client.post(f"/api/orders/{order.pk}/dispatch/", {}, format="json")
        self.assertEqual(response.status_code, 400)
        self.assertFalse(DispatchInvoice.objects.filter(dispatch_order=order).exists())
        self.client.force_authenticate(self.agent_user)
        self.assertEqual(self.client.post(f"/api/orders/{order.pk}/dispatch/", {}, format="json").status_code, 403)

    def test_duplicate_dispatch_has_one_immutable_invoice(self):
        brand = Brand.objects.create(name="Standalone duplicate tenant")
        admin = get_user_model().objects.create_user(
            username="standalone-admin", email="standalone@example.com", password="pass1234",
            role="ADMIN", brand=brand,
        )
        customer = Customer.objects.create(name="Standalone buyer", company=brand)
        order = Order.objects.create(customer=customer, status="PACKED")
        OrderItem.objects.create(order=order, quantity=2, packed_quantity=6, item_type="gents", size_group="M,L,XL", item_price=10)
        self.admin_credentials(admin)
        url = f"/api/orders/{order.pk}/dispatch/"
        self.assertEqual(self.client.post(url, {}, format="json").status_code, 200)
        invoice = DispatchInvoice.objects.get(dispatch_order=order)
        frozen = invoice.item_snapshot
        self.assertEqual(self.client.post(url, {}, format="json").status_code, 400)
        invoice.refresh_from_db()
        self.assertEqual(invoice.item_snapshot, frozen)
        self.assertEqual(DispatchInvoice.objects.filter(dispatch_order=order).count(), 1)

    @override_settings(TALLY_OUTBOUND_WRITES_ENABLED=True)
    def test_invoice_report_requires_verified_readback_and_rejects_duplicates(self):
        job = enqueue_dispatch_invoice(self.invoice(), self.admin, "MANUAL")
        job.reconciliation_only = True
        job.save(update_fields=["reconciliation_only"])
        self.agent_credentials()
        self.assertIsNotNone(self.client.get("/api/tally/connector/invoice-sync/", {"supports_invoice_reconciliation": "true"}).data["job"])
        report_url = f"/api/tally/connector/invoice-sync/{job.pk}/report/"
        self.assertEqual(self.client.post(report_url, {"status": "MAGIC"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(report_url, {"status": "SYNCED"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(report_url,
            {"status": "SYNCED", "tally_voucher_identifier": "123"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(report_url,
            {"status": "SYNCED", "reconciliation_status": "VERIFIED"}, format="json").status_code, 400)
        self.assertEqual(self.client.post(report_url,
            {"status": "SYNCED", "tally_voucher_identifier": "123", "reconciliation_status": "VERIFIED"},
            format="json").status_code, 400)
        synced = self.client.post(report_url,
            {"status": "SYNCED", "tally_voucher_identifier": "123", "reconciliation_status": "VERIFIED",
             "tally_voucher_number": "INV-TALLY-001", "tally_voucher_date": "2026-11-03",
             "voucher_state": "REGULAR_VERIFIED", "is_optional": False},
            format="json")
        self.assertEqual(synced.status_code, 200, synced.data)
        self.assertEqual(synced.data["tally_voucher_number"], "INV-TALLY-001")
        self.assertEqual(synced.data["tally_voucher_date"], "2026-11-03")
        self.assertIsNotNone(synced.data["verified_at"])
        self.assertEqual(self.client.post(report_url,
            {"status": "SYNCED", "tally_voucher_identifier": "123", "reconciliation_status": "VERIFIED",
             "tally_voucher_number": "INV-TALLY-001", "voucher_state": "REGULAR_VERIFIED",
             "is_optional": False},
            format="json").status_code, 200)

    @override_settings(TALLY_OUTBOUND_WRITES_ENABLED=True)
    def test_invoice_report_needs_review_without_voucher_number(self):
        job = enqueue_dispatch_invoice(self.invoice(), self.admin, "MANUAL")
        job.reconciliation_only = True
        job.save(update_fields=["reconciliation_only"])
        self.agent_credentials()
        self.client.get("/api/tally/connector/invoice-sync/", {"supports_invoice_reconciliation": "true"})  # claim
        report_url = f"/api/tally/connector/invoice-sync/{job.pk}/report/"
        response = self.client.post(report_url,
            {"status": "NEEDS_REVIEW", "tally_voucher_identifier": "123",
             "tally_voucher_number": "", "reconciliation_status": "UNVERIFIED",
             "reconciliation_details": {"reason": "created but number not read back"}},
            format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["status"], "NEEDS_REVIEW")
        self.assertEqual(response.data["reconciliation_status"], "REQUIRED")

    def test_snapshot_invalidated_when_ledger_deleted(self):
        invoice = self.invoice()
        snapshot = _outbound_invoice_snapshot(invoice, self.connection, self.ledger_row)
        snapshot["ledger_id"] = self.ledger_row.pk
        snapshot["grouped_lines"] = [{"amount": str(invoice.subtotal), "stock_master_id": None}]
        self.assertFalse(_snapshot_references_stale_masters(snapshot, self.connection))
        self.ledger_row.delete()
        self.assertTrue(_snapshot_references_stale_masters(snapshot, self.connection))

    def test_snapshot_invalidated_when_stock_master_deleted(self):
        master = TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="m-stale", name="Stale Item", hsn="6105", unit="NOS",
        )
        invoice = self.invoice()
        snapshot = _outbound_invoice_snapshot(invoice, self.connection, self.ledger_row)
        snapshot["grouped_lines"] = [{"amount": "100", "stock_master_id": master.pk}]
        self.assertFalse(_snapshot_references_stale_masters(snapshot, self.connection))
        master.delete()
        self.assertTrue(_snapshot_references_stale_masters(snapshot, self.connection))

    @override_settings(TALLY_TEST_IMPORT_ENABLED=True, TALLY_TEST_COMPANY_IDENTIFIERS=["test-conn"])
    def test_poll_returns_none_when_snapshot_is_stale(self):
        self.connection.is_test_company = True
        self.connection.test_connector_identifier = "test-conn"
        self.connection.save()
        job = enqueue_dispatch_invoice(self.invoice(), self.admin, "MANUAL")
        self.assertEqual(job.status, "QUEUED")
        self.assertIsNotNone(job.invoice_snapshot)
        master = TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="m-expired", name="Expired", hsn="6105", unit="NOS",
        )
        job.invoice_snapshot["grouped_lines"][0]["stock_master_id"] = master.pk
        job.save(update_fields=["invoice_snapshot"])
        master.delete()
        self.agent_credentials()
        poll = self.client.get("/api/tally/connector/invoice-sync/")
        self.assertIsNone(poll.data["job"])
        job.refresh_from_db()
        self.assertEqual(job.status, "QUEUED")
        self.assertTrue(_snapshot_references_stale_masters(job.invoice_snapshot, self.connection))
        self.assertEqual(job.attempt_count, 0)

    @override_settings(TALLY_OUTBOUND_WRITES_ENABLED=True)
    def test_enqueue_invalidates_old_job_and_creates_fresh_one_after_master_delete(self):
        invoice = self.invoice()
        master = TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="m-refresh", name="Refresh Item", hsn="6105", unit="NOS",
        )
        job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL")
        self.assertEqual(job.status, "QUEUED")
        job.invoice_snapshot["grouped_lines"][0]["stock_master_id"] = master.pk
        job.save(update_fields=["invoice_snapshot"])
        master.delete()
        # Enqueue marks the stale job NEEDS_REVIEW but does NOT refresh in-place;
        # it returns None because the same idempotency key cannot create a duplicate row.
        new_job = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL")
        job.refresh_from_db()
        self.assertIsNone(new_job)
        self.assertEqual(job.status, "NEEDS_REVIEW")
        self.assertEqual(job.error_code, "snapshot_refresh_required")
        # Immutable snapshot is preserved — the stale stock_master_id survives deletion
        # as part of the audit trail even though the referenced row no longer exists.
        self.assertIn("stock_master_id", job.invoice_snapshot["grouped_lines"][0])
        # Audit trail records the invalidation event.
        action = TallyInvoiceSyncAction.objects.filter(job=job, action="SNAPSHOT_INVALIDATED").first()
        self.assertIsNotNone(action)
        self.assertEqual(action.previous_status, "QUEUED")
        self.assertEqual(action.new_status, "NEEDS_REVIEW")
        # Re-enqueue again still returns None — no duplicate import possible.
        third = enqueue_dispatch_invoice(invoice, self.admin, "MANUAL")
        self.assertIsNone(third)
        self.assertEqual(TallyInvoiceSyncJob.objects.filter(invoice=invoice).count(), 1)

    def test_caller_details_preserves_agent_identity(self):
        # _caller_details extracts auditable metadata without requiring a Django User.
        from django.contrib.auth import get_user_model
        User = get_user_model()
        self.assertEqual(_caller_details(None), {"caller_type": "none", "caller_id": None, "caller_identifier": ""})
        user = self.admin
        meta = _caller_details(user)
        self.assertEqual(meta["caller_type"], "user")
        self.assertEqual(meta["caller_id"], user.pk)
        api_key = TallyConnectorApiKey(company=self.company, name="meta-test")
        api_key.issue_key()
        api_key.save()
        meta_key = _caller_details(api_key)
        self.assertEqual(meta_key["caller_type"], "TallyConnectorApiKey")
        self.assertIsNotNone(meta_key["caller_identifier"])
        agent = self.tally_agent
        meta_agent = _caller_details(agent)
        self.assertEqual(meta_agent["caller_type"], "TallyAgent")  # model __class__.__name__
        self.assertEqual(meta_agent["caller_identifier"], str(agent.identifier)[:120])

    @override_settings(TALLY_OUTBOUND_WRITES_ENABLED=True)
    def test_connector_report_400_on_malformed_inputs(self):
        """Dedicated HTTP regression test: connector report endpoint must reject malformed payloads with 400."""
        job = enqueue_dispatch_invoice(self.invoice(), self.admin, "MANUAL")
        job.reconciliation_only = True
        job.save(update_fields=["reconciliation_only"])
        self.agent_credentials()
        # Poll once to claim the job so report can proceed past claim-check
        self.client.get("/api/tally/connector/invoice-sync/", {"supports_invoice_reconciliation": "true"})
        url = f"/api/tally/connector/invoice-sync/{job.pk}/report/"
        # Invalid status value → 400
        self.assertEqual(self.client.post(url, {"status": "INVALID_STATE"}, format="json").status_code, 400)
        # SYNCED without tally_voucher_identifier → 400
        self.assertEqual(self.client.post(url, {
            "status": "SYNCED", "reconciliation_status": "VERIFIED",
            "tally_voucher_number": "V-001", "tally_voucher_date": "2026-11-12",
            "voucher_state": "REGULAR_VERIFIED", "is_optional": False,
        }, format="json").status_code, 400)
        # SYNCED with wrong voucher_state → 400
        self.assertEqual(self.client.post(url, {
            "status": "SYNCED", "tally_voucher_identifier": "id-1",
            "reconciliation_status": "VERIFIED", "tally_voucher_number": "V-001",
            "tally_voucher_date": "2026-11-12", "voucher_state": "OPTIONAL_PENDING",
            "is_optional": True,
        }, format="json").status_code, 400)

