from unittest import TestCase

from rest_framework.exceptions import ValidationError

from .optional_reference_repair import historical_reference_evidence
from .services import new_optional_invoice_reference


class OptionalReferenceRepairTests(TestCase):
    company = "0cb08f8c-463a-4ebd-9672-1cec700ff63c"
    snapshot = {"external_reference": "stockflow-invoice-1", "ledger_name": "Current buyer", "invoice_date": "2026-12-09"}

    def evidence(self, party, date):
        xml = f"""<ENVELOPE><HEADER><STATUS>1</STATUS></HEADER><BODY><DATA><COLLECTION>
          <VOUCHER><DATE>{date}</DATE><MASTERID>34335</MASTERID><GUID>{self.company}-0000861f</GUID>
          <REFERENCE>stockflow-invoice-1</REFERENCE><PARTYLEDGERNAME>{party}</PARTYLEDGERNAME></VOUCHER>
          </COLLECTION></DATA></BODY></ENVELOPE>"""
        return historical_reference_evidence(self.snapshot, self.company, xml.encode())

    def test_same_reference_is_recoverable_only_for_an_older_different_party(self):
        self.assertEqual(self.evidence("Earlier buyer", "20261101")["master_id"], 34335)
        with self.assertRaises(ValidationError):
            self.evidence("Current buyer", "20261101")
        with self.assertRaises(ValidationError):
            self.evidence("Earlier buyer", "20261209")

    def test_new_references_do_not_depend_on_reused_invoice_ids(self):
        first, second = new_optional_invoice_reference(), new_optional_invoice_reference()
        self.assertRegex(first, r"^SF[A-Z2-7]{16}$")
        self.assertNotEqual(first, second)
