"""Regression tests for barcode normalization and safe retry behavior."""
import unittest
from unittest.mock import call, patch

from engines.barcode import reader


class BarcodeNormalizationTests(unittest.TestCase):
    def test_arabic_and_persian_digits_normalize_without_losing_zeroes(self):
        self.assertEqual(reader.normalize_barcode_value("٠٠٠۰۱۱۱۲۲۲"), "0000111222")

    def test_whitespace_and_zero_width_characters_are_removed(self):
        self.assertEqual(reader.normalize_barcode_value("00 0011\u200b1222"), "0000111222")

    def test_textual_prefix_is_preserved(self):
        self.assertEqual(reader.normalize_barcode_value("AB-٠٠١٢"), "AB-0012")

    def test_wrong_low_resolution_decode_triggers_high_resolution_retry(self):
        page = object()
        with patch.object(reader, "scan_page_barcodes", side_effect=[(["WRONG"], True), (["0000111222"], False)]) as scan:
            values = reader._scan_page_with_retry(page, "0000111222", 120, 190, 260, 9_000_000)
        self.assertIn("0000111222", values)
        self.assertEqual(scan.call_count, 2)
        self.assertEqual(scan.call_args_list[1], call(page, dpi=190, max_pixels=9_000_000))

    def test_unrelated_content_barcode_does_not_trigger_high_resolution_retry(self):
        page = object()
        with patch.object(reader, "scan_page_barcodes", return_value=(["INVOICE-123"], False)) as scan:
            values = reader._scan_page_with_retry(page, "0000111222", 120, 190, 260, 9_000_000)
        self.assertEqual(values, ["INVOICE-123"])
        self.assertEqual(scan.call_count, 1)


if __name__ == "__main__":
    unittest.main()
