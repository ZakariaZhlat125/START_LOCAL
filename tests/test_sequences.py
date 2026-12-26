import unittest

from engines.naming.sequences import analyze_upload_sequence, extract_range_hint


class SequenceHintTests(unittest.TestCase):
    def test_extracts_arabic_digit_range_from_filename(self):
        self.assertEqual(
            extract_range_hint("قيود يوميه من٥١٣الي٥٩٢ يوم 16-11.pdf"),
            (513, 592),
        )

    def test_ignores_oversized_ranges(self):
        self.assertIsNone(extract_range_hint("ملف من 1 الى 50000.pdf"))

    def test_no_hint_is_reported_explicitly(self):
        result = analyze_upload_sequence("archive.pdf", [])
        self.assertEqual(result["status"], "no_range_hint")


class SequenceAuditTests(unittest.TestCase):
    def test_reports_missing_number_without_renaming(self):
        records = [
            {"ordinal": 1, "document_number": "513", "document_type": "journal_entry"},
            {"ordinal": 2, "document_number": "514", "document_type": "journal_entry"},
            {"ordinal": 3, "document_number": "516", "document_type": "journal_entry"},
        ]
        result = analyze_upload_sequence("قيود يوميه من513الي516.pdf", records)
        self.assertEqual(result["status"], "audited")
        self.assertEqual(result["missing_count"], 1)
        self.assertEqual(result["missing_ranges"], [{"start": 515, "end": 515}])
        self.assertEqual(result["verified_in_range_count"], 3)

    def test_audits_descending_source_order(self):
        records = [
            {"ordinal": 1, "document_number": "47", "document_type": "purchase_return"},
            {"ordinal": 2, "document_number": "46", "document_type": "purchase_return"},
            {"ordinal": 3, "document_number": "45", "document_type": "purchase_return"},
        ]
        result = analyze_upload_sequence("مردودات من1الي47.pdf", records)
        self.assertEqual(result["source_order"], "descending")

    def test_reports_order_deviation(self):
        records = [
            {"ordinal": 1, "document_number": "513", "document_type": "journal_entry"},
            {"ordinal": 2, "document_number": "515", "document_type": "journal_entry"},
            {"ordinal": 3, "document_number": "514", "document_type": "journal_entry"},
            {"ordinal": 4, "document_number": "516", "document_type": "journal_entry"},
            {"ordinal": 5, "document_number": "517", "document_type": "journal_entry"},
        ]
        result = analyze_upload_sequence("قيود يومية من513الي517.pdf", records)
        self.assertEqual(result["source_order"], "ascending")
        self.assertEqual(result["out_of_order"][0]["number"], 514)

    def test_long_sales_serial_does_not_match_short_file_range(self):
        records = [
            {"ordinal": 1, "document_number": "26150500000130", "document_type": "tax_invoice"},
        ]
        result = analyze_upload_sequence("مبيعات من1الي130.pdf", records)
        self.assertEqual(result["status"], "range_not_applicable")

    def test_review_documents_are_excluded_from_coverage(self):
        records = [
            {"ordinal": 1, "document_number": "513", "document_type": "journal_entry", "review_required": False},
            {"ordinal": 2, "document_number": "", "document_type": "journal_entry", "review_required": True},
        ]
        result = analyze_upload_sequence("قيود يومية من513الي514.pdf", records)
        self.assertEqual(result["review_documents"], 1)
        self.assertEqual(result["verified_in_range_count"], 1)
        self.assertEqual(result["missing_count"], 1)

    def test_no_accepted_ids_is_not_misreported_as_inapplicable(self):
        records = [{"ordinal": 1, "document_number": "", "document_type": "journal_entry", "review_required": True}]
        result = analyze_upload_sequence("قيود يومية من513الي592.pdf", records)
        self.assertEqual(result["status"], "no_verified_identifiers")

    def test_duplicate_candidates_are_reported_separately(self):
        records = [
            {"ordinal": 1, "document_number": "513", "document_type": "journal_entry"},
            {"ordinal": 2, "document_number": "514", "document_type": "journal_entry"},
        ]
        duplicate_candidates = [{"normalized_value": "514"}]
        result = analyze_upload_sequence(
            "قيود يومية من513الي514.pdf",
            records,
            duplicate_candidates=duplicate_candidates,
        )
        self.assertEqual(result["duplicate_numbers"], [514])


if __name__ == "__main__":
    unittest.main()
