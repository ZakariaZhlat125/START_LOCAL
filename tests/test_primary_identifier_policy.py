import unittest

from apps.documents.primary_policy import choose_primary_candidate


class PrimaryIdentifierPolicyTests(unittest.TestCase):
    def test_journal_number_wins_and_account_number_is_never_promoted(self):
        rows = [
            {"field_key": "journal_number", "value": "512", "priority": 115, "source": "tesseract", "confidence": 88},
            {"field_key": "account_number", "value": "512", "priority": 130, "source": "pdf_text", "confidence": 99},
        ]
        chosen = choose_primary_candidate(rows, "512", "journal_entry")
        self.assertEqual(chosen["field_key"], "journal_number")

    def test_sales_invoice_field_wins_over_generic_invoice_number(self):
        rows = [
            {"field_key": "invoice_number", "value": "S-501", "priority": 100, "source": "pdf_text"},
            {"field_key": "sales_invoice_number", "value": "S-501", "priority": 112, "source": "tesseract"},
        ]
        chosen = choose_primary_candidate(rows, "S-501", "sales_invoice")
        self.assertEqual(chosen["field_key"], "sales_invoice_number")

    def test_persian_and_arabic_digits_match_same_main_value(self):
        rows = [
            {"field_key": "journal_number", "value": "٥١٢", "priority": 115, "source": "pdf_text"},
        ]
        chosen = choose_primary_candidate(rows, "512", "journal_entry")
        self.assertIsNotNone(chosen)

    def test_same_value_from_multiple_runs_returns_only_one_candidate(self):
        rows = [
            {"field_key": "purchase_invoice_number", "value": "1008", "priority": 112, "source": "pdf_text", "confidence": 80},
            {"field_key": "purchase_invoice_number", "value": "1008", "priority": 112, "source": "tesseract", "confidence": 97},
        ]
        chosen = choose_primary_candidate(rows, "1008", "purchase_invoice")
        self.assertEqual(chosen["source"], "pdf_text")

    def test_secondary_supplier_reference_is_not_promoted(self):
        rows = [
            {"field_key": "supplier_invoice_reference", "value": "V-77", "priority": 140, "source": "pdf_text"},
        ]
        self.assertIsNone(choose_primary_candidate(rows, "V-77", "purchase_invoice"))

    def test_no_value_match_returns_none(self):
        rows = [{"field_key": "journal_number", "value": "512", "priority": 115}]
        self.assertIsNone(choose_primary_candidate(rows, "999", "journal_entry"))


if __name__ == "__main__":
    unittest.main()
