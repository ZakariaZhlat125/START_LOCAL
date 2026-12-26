import unittest

from engines.naming.extraction import select_primary_candidates


class SaudiVatGuardTests(unittest.TestCase):
    def test_saudi_vat_number_is_removed_but_invoice_serial_remains(self):
        candidates = [
            {"field_key": "invoice_serial", "value": "310156950500003", "priority": 110},
            {"field_key": "invoice_serial", "value": "2615050000130", "priority": 110},
        ]
        selected = select_primary_candidates(candidates, "tax_invoice")
        self.assertEqual([item["value"] for item in selected], ["2615050000130"])

    def test_saudi_vat_number_is_removed_from_sales_invoice_too(self):
        candidates = [
            {"field_key": "invoice_serial", "value": "310156950500003", "priority": 110},
            {"field_key": "invoice_serial", "value": "2615050000130", "priority": 110},
        ]
        selected = select_primary_candidates(candidates, "sales_invoice")
        self.assertEqual([item["value"] for item in selected], ["2615050000130"])

    def test_valid_long_serial_not_matching_vat_shape_is_preserved(self):
        candidates = [
            {"field_key": "invoice_serial", "value": "2615050000130", "priority": 110},
        ]
        selected = select_primary_candidates(candidates, "tax_invoice")
        self.assertEqual([item["value"] for item in selected], ["2615050000130"])

    def test_other_fifteen_digit_serial_not_starting_and_ending_with_three_is_preserved(self):
        candidates = [
            {"field_key": "invoice_serial", "value": "410156950500004", "priority": 110},
        ]
        selected = select_primary_candidates(candidates, "tax_invoice")
        self.assertEqual([item["value"] for item in selected], ["410156950500004"])
