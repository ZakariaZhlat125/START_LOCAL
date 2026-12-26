"""Regression tests for typed accounting identifiers."""
import unittest

from engines.naming.extraction import extract_number_candidates, select_primary_candidates
from engines.ocr.recognition import _append_candidates


class IdentifierExtractionTests(unittest.TestCase):
    def test_journal_number_is_primary_and_account_number_remains_secondary(self):
        rows = extract_number_candidates("رقم القيد: ٥١٢\nرقم الحساب: ٤٥٠")
        payloads = [row.__dict__ for row in rows]
        self.assertTrue(any(row.field_key == "journal_number" and row.normalized_value == "512" for row in rows))
        self.assertTrue(any(row.field_key == "account_number" and row.normalized_value == "450" for row in rows))
        primary = select_primary_candidates(payloads, "journal_entry")
        self.assertEqual({row["field_key"] for row in primary}, {"journal_number"})

    def test_sales_invoice_number_is_selected_as_sales_primary(self):
        rows = extract_number_candidates("رقم فاتورة المبيعات: S-501")
        payloads = [row.__dict__ for row in rows]
        primary = select_primary_candidates(payloads, "sales_invoice")
        self.assertEqual({row["field_key"] for row in primary}, {"sales_invoice_number"})

    def test_journal_daily_entry_label_is_supported(self):
        rows = extract_number_candidates("رقم قيد اليومية: 785")
        self.assertTrue(any(row.field_key == "journal_number" and row.normalized_value == "785" for row in rows))

    def test_purchase_order_is_kept_as_secondary(self):
        rows = extract_number_candidates("رقم أمر الشراء: PO-77")
        self.assertTrue(any(row.field_key == "purchase_order_number" for row in rows))
        self.assertEqual(select_primary_candidates([row.__dict__ for row in rows], "purchase_invoice"), [])

    def test_sales_invoice_label_is_valid_for_tax_invoice_classification(self):
        rows = extract_number_candidates("رقم فاتورة مبيعات: 9042")
        primary = select_primary_candidates([row.__dict__ for row in rows], "tax_invoice")
        self.assertEqual({row["field_key"] for row in primary}, {"sales_invoice_number"})


    def test_number_found_in_joined_following_line_uses_following_line_index(self):
        # The label is on line 2 of the joined search text, and the number is
        # on that same line. The candidate must not inherit line 1's confidence.
        text = "header" + "\n" + "Journal Number: 512"
        rows = extract_number_candidates(text)
        candidate = next(row for row in rows if row.field_key == "journal_number")
        self.assertEqual(candidate.normalized_value, "512")
        self.assertEqual(candidate.line_index, 1)

    def test_label_on_one_line_and_number_on_next_line_uses_number_line(self):
        rows = extract_number_candidates("Journal Number\n512")
        candidate = next(row for row in rows if row.field_key == "journal_number")
        self.assertEqual(candidate.normalized_value, "512")
        self.assertEqual(candidate.line_index, 1)

    def test_split_line_identifier_uses_following_line_confidence_and_box(self):
        rows = []
        _append_candidates(
            rows,
            "Journal Number\n512",
            "tesseract",
            "tesseract:120:6:balanced",
            70.0,
            (22.0, 96.0),
            ((1, 1, 10, 10), (1, 20, 10, 30)),
        )
        candidate = next(row for row in rows if row["field_key"] == "journal_number")
        self.assertEqual(candidate["confidence"], 96.0)
        self.assertEqual(candidate["line_box"], (1, 20, 10, 30))

    def test_tesseract_uses_confidence_and_box_from_identifier_line(self):
        rows = []
        text = "header" + "\n" + "Journal Number: 512"
        _append_candidates(
            rows,
            text,
            "tesseract",
            "tesseract:120:6:balanced",
            70.0,
            (22.0, 96.0),
            ((1, 1, 10, 10), (1, 20, 10, 30)),
        )
        candidate = next(row for row in rows if row["field_key"] == "journal_number")
        self.assertEqual(candidate["confidence"], 96.0)
        self.assertEqual(candidate["line_box"], (1, 20, 10, 30))


if __name__ == "__main__":
    unittest.main()
