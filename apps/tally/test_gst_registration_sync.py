from datetime import date, timedelta
from types import SimpleNamespace

from django.test import TestCase
from django.utils import timezone

from apps.tally.models import TallyGstRegistration
from apps.tally.serializers import TallyMasterExtractionBatchSerializer
from apps.tally.services import resolve_supplier_registration, upsert_gst_registrations
from apps.tally.tests import TallyTestBase


class GstRegistrationSerializerTests(TestCase):
    def test_accepts_valid_payload(self):
        data = {
            "stock_groups": [],
            "units": [],
            "voucher_types": [],
            "gst_registrations": [
                {
                    "external_id": "Kerala Registration:20260401",
                    "name": "Kerala Registration",
                    "gstin": "32AAAFX2362C1ZP",
                    "state": "Kerala",
                    "registration_type": "Regular",
                    "effective_from": "2026-04-01",
                    "is_active": True,
                    "gstr1_periodicity": "Monthly",
                }
            ],
        }
        serializer = TallyMasterExtractionBatchSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(serializer.validated_data["gst_registrations"][0]["gstin"], "32AAAFX2362C1ZP")

    def test_skips_rows_without_gstin(self):
        data = {
            "gst_registrations": [
                {"external_id": "empty:1", "gstin": ""},
                {"external_id": "valid:1", "gstin": "27AAAAA1234F1Z5"},
            ]
        }
        serializer = TallyMasterExtractionBatchSerializer(data=data)
        self.assertTrue(serializer.is_valid(), serializer.errors)
        self.assertEqual(len(serializer.validated_data["gst_registrations"]), 1)


class GstRegistrationSyncTests(TallyTestBase):
    def setUp(self):
        super().setUp()
        self.connection.accounting_config = {}
        self.connection.save()
        self.run = SimpleNamespace(connection=self.connection, company=self.company)

    def _create(self, **overrides):
        defaults = {
            "company": self.company,
            "connection": self.connection,
            "external_id": "reg-1",
            "name": "Registration",
            "gstin": "32AAAFX2362C1ZP",
            "state": "Kerala",
            "registration_type": "Regular",
            "effective_from": date.today(),
            "is_active": True,
            "gstr1_periodicity": "Monthly",
            "verified_at": timezone.now(),
        }
        defaults.update(overrides)
        return TallyGstRegistration.objects.create(**defaults)

    def test_upsert_creates_and_updates(self):
        received = upsert_gst_registrations(self.run, [
            {"external_id": "reg-1", "gstin": "32AAAFX2362C1ZP", "name": "Kerala Registration",
             "state": "Kerala", "registration_type": "Regular", "effective_from": date.today(),
             "is_active": True, "gstr1_periodicity": "Monthly"},
        ])
        self.assertEqual(received, 1)
        self.assertEqual(TallyGstRegistration.objects.count(), 1)

        received = upsert_gst_registrations(self.run, [
            {"external_id": "reg-1", "gstin": "32AAAFX2362C1ZP", "name": "Kerala Registration",
             "state": "Kerala", "registration_type": "Regular", "effective_from": date.today(),
             "is_active": True, "gstr1_periodicity": "Monthly"},
        ])
        self.assertEqual(received, 1)
        self.assertEqual(TallyGstRegistration.objects.count(), 1)

    def test_upsert_skips_empty_gstin(self):
        received = upsert_gst_registrations(self.run, [
            {"external_id": "empty", "gstin": ""},
        ])
        self.assertEqual(received, 0)
        self.assertEqual(TallyGstRegistration.objects.count(), 0)

    def test_resolver_prefers_verified_registration(self):
        self._create(effective_from=date.today())
        resolved = resolve_supplier_registration(self.connection, {})
        self.assertEqual(resolved["source"], "tally")
        self.assertEqual(resolved["gstin"], "32AAAFX2362C1ZP")
        self.assertEqual(resolved["state"], "Kerala")
        self.assertEqual(resolved["state_code"], "32")

    def test_resolver_skips_future_effective_date(self):
        self._create(effective_from=date.today() + timedelta(days=10))
        resolved = resolve_supplier_registration(self.connection, {})
        self.assertEqual(resolved["source"], "none")
        self.assertEqual(resolved["gstin"], "")

    def test_resolver_ambiguous_when_multiple(self):
        self._create(external_id="reg-1", gstin="32AAAFX2362C1ZP", state="Kerala")
        self._create(external_id="reg-2", gstin="27AAAAA1234F1Z5", state="Maharashtra")
        resolved = resolve_supplier_registration(self.connection, {})
        self.assertEqual(resolved["source"], "ambiguous")
        self.assertEqual(len(resolved["candidates"]), 2)

    def test_resolver_uses_state_code_to_disambiguate(self):
        self._create(external_id="reg-1", gstin="32AAAFX2362C1ZP", state="Kerala")
        self._create(external_id="reg-2", gstin="27AAAAA1234F1Z5", state="Maharashtra")
        resolved = resolve_supplier_registration(
            self.connection, {"supplier_state_code": "27"}
        )
        self.assertEqual(resolved["source"], "tally")
        self.assertEqual(resolved["gstin"], "27AAAAA1234F1Z5")

    def test_resolver_manual_override_wins(self):
        self._create()
        resolved = resolve_supplier_registration(
            self.connection, {"supplier_gstin": "27AAAAA1234F1Z5"}
        )
        self.assertEqual(resolved["source"], "config")
        self.assertEqual(resolved["gstin"], "27AAAAA1234F1Z5")
        self.assertEqual(resolved["state_code"], "")

    def test_resolver_skips_inactive_registration(self):
        self._create(is_active=False)
        resolved = resolve_supplier_registration(self.connection, {})
        self.assertEqual(resolved["source"], "none")