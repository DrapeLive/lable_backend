from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch

from django.test import override_settings
from rest_framework.exceptions import ValidationError

from .models import TallyGstRate, TallyStockMaster
from .serializers import TallyStockMasterBatchSerializer
from .services import upsert_stock_masters, resolve_gst_rate_for_invoice
from .tests import TallyTestBase


@override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.MD5PasswordHasher"])
class R12XIntegrityTests(TallyTestBase):
    def payload(self, component="CGST", rate="2.50"):
        return {"external_id": "shirt", "name": "Juniour Shirt", "hsn": "62052000", "unit": "pcs",
                "gst_rates": [{"component": component, "rate": rate, "effective_from": "20260101",
                               "source": "STOCK_ITEM", "source_priority": 10}]}

    def ingest(self, items):
        serializer = TallyStockMasterBatchSerializer(data={"stock_masters": items})
        serializer.is_valid(raise_exception=True)
        return upsert_stock_masters(SimpleNamespace(company=self.company, connection=self.connection),
                                    serializer.validated_data["stock_masters"])

    def test_serializer_preserves_dates_components_and_new_master_identity(self):
        self.ingest([self.payload()])
        row = TallyGstRate.objects.get()
        self.assertEqual(row.stock_master.external_id, "shirt")
        self.assertEqual(row.effective_from, date(2026, 1, 1))
        self.assertEqual(row.rate, Decimal("2.50"))

    def test_failed_batch_rolls_back_prior_master_and_rate_replacement(self):
        self.ingest([self.payload()])
        original = TallyGstRate.objects.get().pk
        invalid = self.payload()
        invalid["external_id"] = "second"
        invalid["gst_rates"][0]["rate"] = "NaN"
        with self.assertRaises(ValidationError):
            upsert_stock_masters(SimpleNamespace(company=self.company, connection=self.connection),
                                 [self.payload(rate="3.00"), invalid])
        self.assertEqual(TallyGstRate.objects.get().pk, original)
        self.assertEqual(TallyGstRate.objects.get().rate, Decimal("2.50"))
        self.assertFalse(TallyStockMaster.objects.filter(external_id="second").exists())

    def test_empty_rate_snapshot_clears_stale_evidence(self):
        self.ingest([self.payload()])
        item = self.payload()
        item["gst_rates"] = []
        self.ingest([item])
        self.assertFalse(TallyGstRate.objects.exists())

    def test_separate_stock_masters_can_have_same_component_and_date(self):
        second = self.payload(rate="6.00")
        second["external_id"] = "second"
        self.ingest([self.payload(), second])
        self.assertEqual(TallyGstRate.objects.count(), 2)

    def test_date_context_priority_and_conflict(self):
        self.ingest([self.payload()])
        master = TallyStockMaster.objects.get()
        TallyGstRate.objects.create(company=self.company, connection=self.connection, stock_master=master,
            component="CGST", rate=6, effective_from=date(2026, 1, 1), source="STOCK_GROUP", source_priority=50)
        resolve = lambda when: resolve_gst_rate_for_invoice(self.connection, master, when, "CGST", "DOMESTIC", "32")
        self.assertEqual(resolve("2026-11-11"), (Decimal("2.50"), []))
        self.assertEqual(resolve("2025-11-11"), (None, []))
        self.assertEqual(resolve("not-a-date"), (None, []))
        TallyGstRate.objects.create(company=self.company, connection=self.connection, stock_master=master,
            component="CGST", rate=4, effective_from=date(2026, 6, 1), source="STOCK_ITEM", source_priority=10)
        self.assertIsNone(resolve("2026-11-11")[0])
        self.assertTrue(resolve("2026-11-11")[1])

    def test_mismatched_tenant_is_rejected(self):
        with self.assertRaises(ValidationError):
            upsert_stock_masters(SimpleNamespace(company=self.other_company, connection=self.connection), [self.payload()])
        self.assertFalse(TallyStockMaster.objects.exists())

    def test_string_false_cannot_authorize_deduction(self):
        self.admin_credentials()
        response = self.client.patch(f"/api/tally/connections/{self.connection.pk}/",
            {"accounting_config": {"tally_stock_deduction_allowed": "false"}}, format="json")
        self.assertEqual(response.status_code, 400)
