from datetime import date
from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase
from rest_framework.exceptions import ValidationError

from .sales_rules import RuleInput, overlaps, resolve


DAY = date(2026, 12, 11)


def rule(key, supply, **values):
    return {"id": key, "name": key, "supply": supply, "treatment": "TAXABLE", "rate": "5",
            "sales_ledger_id": 11, "voucher_type_id": 7, "voucher_class": "class", "registration_id": None,
            "enabled": True, "starts_on": None, "ends_on": None, **values}


class SalesRulesTests(SimpleTestCase):
    def setUp(self):
        self.local = rule("local", "INTRASTATE")
        self.interstate = rule("interstate", "INTERSTATE", sales_ledger_id=12)
        self.connection = SimpleNamespace(accounting_config={"gst_registration_id": 3}, sales_rules=[self.local, self.interstate])
        self.customer = SimpleNamespace(pk=1, gst_treatment="")
        self.local_place = ("Local", "32", "DOMESTIC", "TAXABLE", [])
        registration = SimpleNamespace(pk=3, gstin="32JIFPS9697D1ZK")
        registrations = self.enterContext(patch("apps.tally.sales_rules._registrations"))
        registrations.return_value.filter.return_value.first.return_value = registration
        self.gst = self.enterContext(patch("apps.tally.sales_rules.validate_customer_gst", return_value=self.local_place))

    def test_selects_jurisdiction_without_using_an_incompatible_customer_preference(self):
        with patch("apps.tally.dispatch_readiness.remembered_dispatch_masters", return_value=(12, 7)):
            self.assertEqual(resolve(self.connection, self.customer, DAY), self.local)
            self.gst.return_value = ("Another state", "33", "DOMESTIC", "TAXABLE", [])
            self.assertEqual(resolve(self.connection, self.customer, DAY), self.interstate)

    def test_requires_effective_rule_and_rejects_ambiguous_rates(self):
        from decimal import Decimal

        higher_rate = rule("other", "INTRASTATE", rate="18")
        self.connection.sales_rules.append(higher_rate)
        with self.assertRaisesMessage(ValidationError, "More than one Sales rule"):
            resolve(self.connection, self.customer, DAY)
        self.assertEqual(resolve(self.connection, self.customer, DAY, rates={Decimal(18)}), higher_rate)
        self.local["ends_on"] = "2026-12-10"
        with self.assertRaisesMessage(ValidationError, "Add or enable"):
            resolve(self.connection, self.customer, DAY, rates={Decimal(5)})

    def test_customer_preference_requires_compatible_imported_allocations(self):
        with (patch("apps.tally.dispatch_readiness.remembered_dispatch_masters", return_value=(91, 92)),
              patch("apps.tally.sales_rules._catalog", return_value={"verified": True}),
              patch("apps.tally.sales_rules.scoped_config") as validate):
            preferred = {**self.local, "sales_ledger_id": 91, "voucher_type_id": 92}
            self.assertEqual(resolve(self.connection, self.customer, DAY, context=object()), preferred)
            validate.assert_called_once_with(self.connection, preferred, catalog={"verified": True})
            validate.side_effect = ValidationError("Different tax allocations")
            self.assertEqual(resolve(self.connection, self.customer, DAY, context=object()), self.local)

    def test_rejects_wrong_gst_ledger_kinds_and_overlapping_rules(self):
        payload = {**self.local, "taxes": [{"ledger_id": 31, "kind": "IGST", "rate": "5"}]}
        serializer = RuleInput(data=payload)
        self.assertFalse(serializer.is_valid())
        self.assertTrue(overlaps(self.local, rule("duplicate", "INTRASTATE")))
        self.assertFalse(overlaps(self.local, self.interstate))
        self.assertFalse(overlaps(self.local, rule("future", "INTRASTATE", enabled=False)))
        payload.update(supply="INTERSTATE")
        serializer = RuleInput(data=payload)
        self.assertTrue(serializer.is_valid(), serializer.errors)

    def test_uses_recorded_place_even_when_imported_ledger_has_no_mailing_state_code(self):
        from .gst import validate_customer_gst

        self.gst.side_effect = validate_customer_gst
        self.customer.gst = "33ABCDE1234F1Z5"
        self.customer.gst_registration_type = "Regular"
        self.customer.state = self.customer.state_code = self.customer.place_of_supply_code = ""
        self.customer.supply_classification = "DOMESTIC"
        self.customer.place_of_supply = "Tamil Nadu"
        self.assertEqual(resolve(self.connection, self.customer, DAY), self.interstate)
        self.customer.place_of_supply_code = "32"
        with self.assertRaisesMessage(ValidationError, "verified GST details"):
            resolve(self.connection, self.customer, DAY)
        self.customer.place_of_supply = self.customer.place_of_supply_code = ""
        with self.assertRaisesMessage(ValidationError, "no place of supply"):
            resolve(self.connection, self.customer, DAY)
