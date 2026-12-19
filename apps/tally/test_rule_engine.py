from decimal import Decimal
from django.test import override_settings, TestCase
from rest_framework.test import APIClient

from apps.tally.models import (
    TallyCompanyConnection,
    TallyMappingRule,
    TallyTaxLedgerRule,
    TallyVoucherType,
    TallyLedger,
    TallyManagementAudit,
    TallyStockMaster,
    TallyAgent,
)
from apps.tally.services import (
    accounting_config_readiness,
    resolve_mapping_rules,
    resolve_tax_ledger_rules,
    resolve_voucher_type,
    test_company_allowlisted as is_test_company_allowlisted,
    test_connection_authorized as is_test_connection_authorized,
)


@override_settings(SECURE_SSL_REDIRECT=False)
class RuleEngineTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        from apps.business.models import Brand
        User = get_user_model()
        
        self.company = Brand.objects.create(
            name="Test Company",
            phone="111",
            email="test@example.com",
            address_line1="Test",
        )
        self.admin = User.objects.create_user(
            username="admin",
            email="admin@example.com",
            password="pass1234",
            role="ADMIN",
            brand=self.company,
        )
        self.connection = TallyCompanyConnection.objects.create(
            company=self.company,
            external_id="Tally-Test-001",
            name="Test Tally",
            status="CONNECTED",
            verified_company_identifier="Tally-Test-001",
        )

    @override_settings(TALLY_RULE_ENGINE_ENABLED=False)
    def test_resolve_mapping_rules_empty_when_disabled(self):
        result = resolve_mapping_rules(type("Invoice", (), {"item_snapshot": []}), self.connection)
        self.assertIn("diagnostics", result)
        self.assertEqual(result["diagnostics"][0]["code"], "rule_engine_disabled")

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_resolve_mapping_rules_match_by_category(self):
        master = TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="tops-stock-master", name="Tops Imported",
            hsn="6105", unit="NOS",
        )
        rule = TallyMappingRule.objects.create(
            company=self.company,
            connection=self.connection,
            rule_name="Tops Category Rule",
            description="Map all tops items",
            match_condition={"category": "tops"},
            action={},
            stock_master=master,
            priority=10,
            mode="REQUIRED",
        )
        
        invoice = type("Invoice", (), {
            "item_snapshot": [{"category": "tops", "order_item_id": 1}]
        })
        
        result = resolve_mapping_rules(invoice, self.connection, line=0)
        self.assertEqual(result["matched_rules"], [rule.id])
        self.assertEqual(result["snapshot"]["resolved_values"]["verified_tally_identity"], master.external_id)

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_resolve_mapping_rules_no_match_blocks_required(self):
        TallyMappingRule.objects.create(
            company=self.company,
            connection=self.connection,
            rule_name="Bottoms Rule",
            match_condition={"category": "bottoms"},
            action={},
            priority=5,
            mode="REQUIRED",
        )
        
        invoice = type("Invoice", (), {
            "item_snapshot": [{"category": "tops"}]
        })
        
        result = resolve_mapping_rules(invoice, self.connection, line=0)
        self.assertEqual(result["matched_rules"], [])
        # Should block due to required rule not matching
        blocking_diagnostics = [d for d in result["diagnostics"] if d.get("invoice_blocking")]
        self.assertTrue(len(blocking_diagnostics) > 0)

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_mapping_rule_rejects_customer_ledger_as_sales_ledger(self):
        customer_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            name="Customer Party",
            external_id="customer-ledger",
            group_path="Sundry Debtors",
            is_customer=True,
        )
        TallyMappingRule.objects.create(
            company=self.company,
            connection=self.connection,
            rule_name="Invalid customer sales rule",
            match_condition={"category": "tops"},
            action={},
            ledger=customer_ledger,
            mode="REQUIRED",
        )
        invoice = type("Invoice", (), {
            "item_snapshot": [{"category": "tops"}],
        })()

        result = resolve_mapping_rules(invoice, self.connection, line=0)

        self.assertEqual(
            result["diagnostics"][0]["code"],
            "sales_ledger_classification_invalid",
        )
        self.assertTrue(result["diagnostics"][0]["invoice_blocking"])

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_resolve_mapping_rules_ambiguous_at_same_priority(self):
        first_master = TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="tops-one", name="Tops One", hsn="6105", unit="NOS",
        )
        second_master = TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="tops-two", name="Tops Two", hsn="6106", unit="NOS",
        )
        rule1 = TallyMappingRule.objects.create(
            company=self.company,
            connection=self.connection,
            rule_name="Rule A",
            match_condition={"category": "tops"},
            action={},
            stock_master=first_master,
            priority=10,
        )
        
        rule2 = TallyMappingRule.objects.create(
            company=self.company,
            connection=self.connection,
            rule_name="Rule B",
            match_condition={"category": "tops"},
            action={},
            stock_master=second_master,
            priority=10,
        )
        
        invoice = type("Invoice", (), {
            "item_snapshot": [{"category": "tops"}]
        })
        
        result = resolve_mapping_rules(invoice, self.connection, line=0)
        # Should detect ambiguity as error (blocking)
        ambiguous = [d for d in result["diagnostics"] if d["code"] == "mapping_rule_ambiguous"]
        self.assertTrue(len(ambiguous) > 0)
        self.assertTrue(ambiguous[0].get("invoice_blocking"))

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_resolve_tax_ledger_rules_requires_ledger_fk(self):
        # Create a ledger first using correct fields
        ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            name="CGST Input",
            external_id="CGST-INPUT-001",
        )
        
        rule = TallyTaxLedgerRule.objects.create(
            company=self.company,
            connection=self.connection,
            rule_name="CGST 2.5 Rule",
            tax_kind="CGST",
            rate_thresholds=[{"min_rate": 0, "max_rate": 5}],
            ledger=ledger,
        )
        
        result = resolve_tax_ledger_rules(self.connection, "CGST", Decimal("2.5"), "27")
        self.assertEqual(result["matched_rule_id"], rule.id)
        self.assertEqual(result["resolved_ledger"], "CGST Input")

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_resolve_tax_ledger_rules_missing_ledger_blocks(self):
        rule = TallyTaxLedgerRule.objects.create(
            company=self.company,
            connection=self.connection,
            rule_name="Incomplete CGST Rule",
            tax_kind="CGST",
            rate_thresholds=[{"min_rate": 0, "max_rate": 5}],
            ledger=None,  # Missing ledger
        )
        
        result = resolve_tax_ledger_rules(self.connection, "CGST", Decimal("2.5"), "27")
        # Should return no matched rule due to missing ledger
        self.assertIsNone(result["matched_rule_id"])
        blocking = [d for d in result["diagnostics"] if d.get("invoice_blocking")]
        self.assertTrue(len(blocking) > 0)

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_resolve_tax_ledger_rules_filters_tax_kind(self):
        other_ledger = TallyLedger.objects.create(
            company=self.company,
            connection=self.connection,
            name="IGST Output",
            external_id="IGST-OUTPUT-001",
        )
        TallyTaxLedgerRule.objects.create(
            company=self.company,
            connection=self.connection,
            rule_name="IGST Rule",
            tax_kind="IGST",
            rate_thresholds=[{"min_rate": 0, "max_rate": 5}],
            ledger=other_ledger,
        )
        result = resolve_tax_ledger_rules(self.connection, "CGST", Decimal("2.5"), "27")
        self.assertIsNone(result["matched_rule_id"])
        self.assertEqual(result["diagnostics"][0]["code"], "tax_ledger_rule_no_match")

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_resolve_voucher_type_without_config_blocks(self):
        self.connection.accounting_config = {}
        self.connection.save()
        
        result = resolve_voucher_type(self.connection)
        self.assertIsNone(result["voucher_type"])
        blocking = [d for d in result["diagnostics"] if d.get("invoice_blocking")]
        self.assertTrue(len(blocking) > 0)

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_resolve_voucher_type_fallback_removed(self):
        # Ensure no automatic fallback to document type mapping
        self.connection.accounting_config = {}
        self.connection.save()
        
        order = type("Order", (), {"document_type": "Sales Order"})()
        invoice = type("Invoice", (), {"dispatch_order": order})()
        
        result = resolve_voucher_type(self.connection, invoice)
        self.assertIsNone(result["voucher_type"])
        # Should NOT have silently mapped to "Sales"

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_voucher_capability_must_be_verified_for_inventory_invoice(self):
        self.connection.accounting_config = {
            "voucher_type": "Sales", "invoice_representation": "INVENTORY"
        }
        self.connection.save()
        TallyVoucherType.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="sales-voucher",
            name="Sales",
            is_inventory_voucher=None,
        )
        invoice = type("Invoice", (), {"item_snapshot": [{"item": "shirt"}]})()
        result = resolve_voucher_type(self.connection, invoice)
        self.assertIsNone(result["voucher_type"])
        self.assertEqual(result["diagnostics"][0]["code"], "voucher_inventory_capability_unverified")

    @override_settings(TALLY_RULE_ENGINE_ENABLED=True)
    def test_rule_isolation_by_connection(self):
        other_connection = TallyCompanyConnection.objects.create(
            company=self.company,
            external_id="Tally-Others",
            name="Other Tally",
            status="CONNECTED",
        )
        
        TallyMappingRule.objects.create(
            company=self.company,
            connection=other_connection,
            rule_name="Other Rule",
            match_condition={"category": "other"},
            action={},
        )
        
        invoice = type("Invoice", (), {
            "item_snapshot": [{"category": "other"}]
        })
        
        result = resolve_mapping_rules(invoice, self.connection, line=0)
        self.assertEqual(result["matched_rules"], [])

    @override_settings(
        TALLY_TEST_IMPORT_ENABLED=True,
        TALLY_TEST_COMPANY_IDENTIFIERS=frozenset({"0d8bda67-9326-4c3a-8ce4-8c60862bbd4a"}),
    )
    def test_test_company_allowlist_matches_exact_verified_guid(self):
        self.connection.is_test_company = True
        self.connection.verified_company_identifier = "0d8bda67-9326-4c3a-8ce4-8c60862bbd4a"
        self.connection.test_connector_identifier = "authorized-connector"
        self.connection.save()

        self.assertTrue(is_test_company_allowlisted(self.connection))
        self.assertTrue(is_test_connection_authorized(self.connection, "authorized-connector"))
        self.assertFalse(is_test_connection_authorized(self.connection, "another-connector"))
        readiness = accounting_config_readiness(self.connection, {})
        self.assertNotIn(
            "company_identity_mismatch", [issue["code"] for issue in readiness["issues"]]
        )
        self.connection.verified_company_identifier = "a4bc3e90-0425-43b8-99a4-00d8ff1e58c1"
        self.assertFalse(is_test_company_allowlisted(self.connection))

    def test_admin_records_xml_observed_company_guid_before_authorizing(self):
        agent = TallyAgent.objects.create(connection=self.connection, name="Local test connector")
        client = APIClient()
        client.force_authenticate(user=self.admin)
        path = f"/api/tally/connections/{self.connection.pk}/test-authorization/"
        rejected = client.patch(
            path,
            {
                "is_test_company": True,
                "agent": agent.pk,
                "confirmation": True,
                "observed_company_name": "Different company",
                "observed_company_guid": "0d8bda67-9326-4c3a-8ce4-8c60862bbd4a",
            },
            format="json",
        )
        self.assertEqual(rejected.status_code, 400)

        response = client.patch(
            path,
            {
                "is_test_company": True,
                "agent": agent.pk,
                "confirmation": True,
                "observed_company_name": self.connection.name,
                "observed_company_guid": "0d8bda67-9326-4c3a-8ce4-8c60862bbd4a",
            },
            format="json",
        )

        self.assertEqual(response.status_code, 200, response.data)
        self.connection.refresh_from_db()
        self.assertEqual(
            self.connection.verified_company_identifier,
            "0d8bda67-9326-4c3a-8ce4-8c60862bbd4a",
        )
        self.assertTrue(self.connection.is_test_company)
        self.assertEqual(self.connection.test_connector_identifier, str(agent.identifier))
        self.assertTrue(TallyManagementAudit.objects.filter(
            connection=self.connection, action="TEST_COMPANY_CONFIGURED"
        ).exists())
