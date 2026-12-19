from decimal import Decimal
from types import SimpleNamespace

from apps.tally.models import (
    TallyCompanyConnection,
    TallyStockGroup,
    TallyStockMaster,
    TallyStockMasterConfiguration,
)
from apps.tally.services import upsert_stock_groups, upsert_stock_masters
from apps.tally.tests import TallyTestBase


class StockMasterHsnImportTests(TallyTestBase):
    def test_stock_group_hsn_is_stored_for_inheritance(self):
        run = SimpleNamespace(company=self.company, connection=self.connection)

        self.assertEqual(upsert_stock_groups(run, [{
            "external_id": "shirts-group",
            "name": "Shirts",
            "parent_external_id": "",
            "path": "Shirts",
            "depth": 0,
            "guid": "shirts-group-guid",
            "hsn": "62052000",
        }]), 1)

        group = TallyStockGroup.objects.get(connection=self.connection, external_id="shirts-group")
        self.assertEqual(group.hsn, "62052000")

    def test_reimport_preserves_hsn_source_unit_and_raw_gst_details(self):
        raw_xml = (
            '<STOCKITEM NAME="Juniour Shirt"><GUID>junior-guid</GUID>'
            '<PARENT>&#x4; Primary</PARENT><BASEUNITS>pcs</BASEUNITS>'
            '<GSTHSNCODE>&#x4; Not Found</GSTHSNCODE><GSTDETAILS.LIST>'
            '<TAXABILITY>Taxable</TAXABILITY><RATEDETAILS.LIST>'
            '<GSTRATEDUTYHEAD>CGST</GSTRATEDUTYHEAD><GSTRATE>2.50</GSTRATE>'
            '</RATEDETAILS.LIST></GSTDETAILS.LIST></STOCKITEM>'
        )
        run = SimpleNamespace(company=self.company, connection=self.connection)

        received = upsert_stock_masters(run, [{
            "external_id": "junior-guid",
            "name": "Juniour Shirt",
            "hsn": "",
            "hsn_source": "NONE",
            "unit": "pcs",
            "gst_classification": "Taxable",
            "parent_group": "Primary",
            "guid": "junior-guid",
            "alter_id": "275",
            "opening_balance": Decimal("1000"),
            "opening_unit": "pcs",
            "closing_balance": Decimal("1000"),
            "closing_unit": "pcs",
            "raw_xml": raw_xml,
        }])

        item = TallyStockMaster.objects.get(connection=self.connection, external_id="junior-guid")
        self.assertEqual(received, 1)
        self.assertEqual(item.hsn, "")
        self.assertEqual(item.hsn_source, "NONE")
        self.assertEqual(item.unit, "pcs")
        self.assertEqual(item.gst_classification, "Taxable")
        self.assertIn("<GSTRATE>2.50</GSTRATE>", item.raw_xml)

    def test_not_found_export_does_not_overwrite_existing_hsn_or_source(self):
        existing = TallyStockMaster.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="junior-guid",
            name="Juniour Shirt",
            hsn="62052000",
            hsn_source="STOCK_ITEM",
            unit="pcs",
        )
        run = SimpleNamespace(company=self.company, connection=self.connection)

        upsert_stock_masters(run, [{
            "external_id": existing.external_id,
            "name": existing.name,
            "hsn": "",
            "hsn_source": "NONE",
            "unit": "pcs",
            "raw_xml": "<STOCKITEM><GSTHSNCODE>&#x4; Not Found</GSTHSNCODE></STOCKITEM>",
        }])

        existing.refresh_from_db()
        self.assertEqual(existing.hsn, "62052000")
        self.assertEqual(existing.hsn_source, "STOCK_ITEM")

    def test_reimport_updates_previously_missing_hsn_from_verified_master(self):
        master = TallyStockMaster.objects.create(
            company=self.company, connection=self.connection,
            external_id="junior-guid", name="Juniour Shirt",
            hsn="", hsn_source="UNKNOWN", unit="pcs",
        )
        run = SimpleNamespace(company=self.company, connection=self.connection)

        upsert_stock_masters(run, [{
            "external_id": master.external_id,
            "name": master.name,
            "hsn": "62052000",
            "hsn_source": "STOCK_ITEM",
            "unit": "pcs",
        }])

        master.refresh_from_db()
        self.assertEqual(master.hsn, "62052000")
        self.assertEqual(master.hsn_source, "STOCK_ITEM")

    def test_legacy_importer_does_not_erase_known_missing_hsn_source(self):
        existing = TallyStockMaster.objects.create(
            company=self.company,
            connection=self.connection,
            external_id="junior-guid",
            name="Juniour Shirt",
            hsn="",
            hsn_source="NONE",
            unit="pcs",
        )
        run = SimpleNamespace(company=self.company, connection=self.connection)

        upsert_stock_masters(run, [{
            "external_id": existing.external_id,
            "name": existing.name,
            "hsn": "",
            "hsn_source": "UNKNOWN",
            "unit": "pcs",
        }])

        existing.refresh_from_db()
        self.assertEqual(existing.hsn, "")
        self.assertEqual(existing.hsn_source, "NONE")

    def test_same_tally_identity_is_isolated_by_connection(self):
        other_connection = TallyCompanyConnection.objects.create(
            company=self.company,
            external_id="Tally-Other",
            name="Other Tally",
        )
        other_item = TallyStockMaster.objects.create(
            company=self.company,
            connection=other_connection,
            external_id="junior-guid",
            name="Other Company Item",
            hsn="12345678",
            hsn_source="STOCK_ITEM",
            unit="pcs",
        )
        run = SimpleNamespace(company=self.company, connection=self.connection)

        upsert_stock_masters(run, [{
            "external_id": "junior-guid",
            "name": "Juniour Shirt",
            "hsn": "",
            "hsn_source": "NONE",
            "unit": "pcs",
        }])

        self.assertTrue(TallyStockMaster.objects.filter(
            connection=self.connection, external_id="junior-guid"
        ).exists())
        other_item.refresh_from_db()
        self.assertEqual(other_item.name, "Other Company Item")
        self.assertEqual(other_item.hsn, "12345678")
