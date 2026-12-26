from datetime import date
from types import SimpleNamespace
import unittest

from engines.quality.rules import (
    duplicate_identifier_map,
    find_overlapping_ranges,
    is_saudi_vat_number,
    parse_document_date,
    validate_page_range,
)


class DocumentDateRulesTests(unittest.TestCase):
    def test_parses_arabic_digits_and_slash_date(self):
        self.assertEqual(parse_document_date("١٩/٠١/٢٠٢٦"), date(2026, 1, 19))

    def test_parses_iso_date(self):
        self.assertEqual(parse_document_date("2026-01-19"), date(2026, 1, 19))

    def test_rejects_impossible_date(self):
        self.assertIsNone(parse_document_date("44/20/2026"))

    def test_blank_date_is_unavailable_not_invalid(self):
        self.assertIsNone(parse_document_date(""))


class PageIntegrityRulesTests(unittest.TestCase):
    def test_valid_page_range(self):
        self.assertEqual(validate_page_range(2, 4, 10), (True, ""))

    def test_reversed_range_fails(self):
        ok, reason = validate_page_range(8, 7, 10)
        self.assertFalse(ok)
        self.assertEqual(reason, "source_page_range_reversed")

    def test_range_beyond_source_fails(self):
        ok, reason = validate_page_range(8, 12, 10)
        self.assertFalse(ok)
        self.assertEqual(reason, "source_end_after_last_page")

    def test_detects_overlapping_source_ranges(self):
        docs = [
            SimpleNamespace(pk=1, start_page=1, end_page=3),
            SimpleNamespace(pk=2, start_page=3, end_page=5),
            SimpleNamespace(pk=3, start_page=6, end_page=7),
        ]
        self.assertEqual(find_overlapping_ranges(docs), {1: [2], 2: [1]})


class BusinessIntegrityRulesTests(unittest.TestCase):
    def test_saudi_vat_shape_is_detected(self):
        self.assertTrue(is_saudi_vat_number("310156950500003"))

    def test_invoice_serial_not_matching_vat_shape_is_preserved(self):
        self.assertFalse(is_saudi_vat_number("2615050000130"))

    def test_duplicate_identifiers_are_grouped_by_document_type(self):
        docs = [
            SimpleNamespace(pk=1, document_number="505", document_type="purchase_invoice"),
            SimpleNamespace(pk=2, document_number="505", document_type="purchase_invoice"),
            SimpleNamespace(pk=3, document_number="505", document_type="sales_invoice"),
        ]
        self.assertEqual(
            duplicate_identifier_map(docs),
            {("purchase_invoice", "505"): [1, 2]},
        )


if __name__ == "__main__":
    unittest.main()
