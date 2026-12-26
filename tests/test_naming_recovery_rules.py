"""Regression tests for safe recovery of explicitly labelled invoice IDs."""
from __future__ import annotations

import unittest

from engines.naming.decision import CandidateEvidence, decide_document_number
from engines.naming.extraction import extract_number_candidates, select_primary_candidates
from engines.pdf.sections import build_sections
from apps.ingestion.constants import SINGLE_DOCUMENT_MODE


class LabelledInvoiceRecoveryTests(unittest.TestCase):
    def payloads(self, text: str):
        return [
            {
                "field_key": item.field_key,
                "value": item.normalized_value,
                "priority": item.priority,
                "source": "tesseract",
            }
            for item in extract_number_candidates(text)
        ]

    def test_unknown_type_keeps_explicit_purchase_invoice_number(self):
        rows = self.payloads("رقم فاتورة المشتريات: 257602519")
        primary = select_primary_candidates(rows, "unknown")
        self.assertEqual({row["field_key"] for row in primary}, {"purchase_invoice_number"})
        self.assertEqual({row["value"] for row in primary}, {"257602519"})

    def test_unknown_type_keeps_explicit_sales_invoice_number(self):
        rows = self.payloads("رقم فاتورة المبيعات: 44021")
        primary = select_primary_candidates(rows, "unknown")
        self.assertEqual({row["field_key"] for row in primary}, {"sales_invoice_number"})

    def test_tax_invoice_title_does_not_hide_explicit_purchase_invoice_field(self):
        rows = self.payloads("TAX INVOICE\nرقم فاتورة المشتريات: 257602519")
        primary = select_primary_candidates(rows, "tax_invoice")
        self.assertEqual({row["field_key"] for row in primary}, {"purchase_invoice_number"})

    def test_invoice_serial_is_valid_primary_for_purchase_invoice(self):
        rows = self.payloads("Purchase Invoice\nInvoice Serial: 901122")
        primary = select_primary_candidates(rows, "purchase_invoice")
        self.assertEqual({row["field_key"] for row in primary}, {"invoice_serial"})

    def test_medium_consensus_accepts_ocr_label_variants_for_same_invoice_value(self):
        evidence = [
            CandidateEvidence("257602519", "tesseract", "tesseract:120:6:balanced", 62, "purchase_invoice_number"),
            CandidateEvidence("257602519", "tesseract", "tesseract:170:6:balanced", 68, "invoice_number"),
            CandidateEvidence("257602519", "tesseract", "tesseract:260:6:balanced", 66, "invoice_serial"),
        ]
        result = decide_document_number(
            evidence,
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=50,
            minimum_distinct_dpis=2,
        )
        self.assertTrue(result.accepted, result)
        self.assertEqual(result.value, "257602519")
        self.assertEqual(result.reason, "three_run_medium_cross_dpi_consensus")

    def test_different_invoice_values_still_force_review(self):
        evidence = [
            CandidateEvidence("257602519", "tesseract", "tesseract:120:6:balanced", 62, "purchase_invoice_number"),
            CandidateEvidence("257602519", "tesseract", "tesseract:170:6:balanced", 68, "invoice_number"),
            CandidateEvidence("257602518", "tesseract", "tesseract:260:6:balanced", 66, "invoice_serial"),
        ]
        result = decide_document_number(
            evidence,
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=50,
            minimum_distinct_dpis=2,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "conflicting_candidates")

    def test_primary_selection_preserves_invoice_label_variants_across_ocr_runs(self):
        rows = [
            {"field_key": "purchase_invoice_number", "value": "257602519", "priority": 112,
             "run_key": "tesseract:120:6:balanced", "source": "tesseract", "confidence": 62},
            {"field_key": "invoice_number", "value": "257602519", "priority": 100,
             "run_key": "tesseract:170:6:balanced", "source": "tesseract", "confidence": 68},
            {"field_key": "invoice_serial", "value": "257602519", "priority": 110,
             "run_key": "tesseract:260:6:balanced", "source": "tesseract", "confidence": 66},
        ]
        primary = select_primary_candidates(rows, "purchase_invoice")
        self.assertEqual(len(primary), 3)
        decision = decide_document_number(
            [CandidateEvidence(row["value"], row["source"], row["run_key"], row["confidence"], row["field_key"])
             for row in primary],
            minimum_ocr_runs=2, minimum_confidence=80,
            support_confidence=50, minimum_distinct_dpis=2,
        )
        self.assertTrue(decision.accepted, decision)
        self.assertEqual(decision.value, "257602519")

    def test_different_values_across_invoice_label_variants_still_force_review(self):
        rows = [
            {"field_key": "purchase_invoice_number", "value": "257602519", "priority": 112,
             "run_key": "tesseract:120:6:balanced", "source": "tesseract", "confidence": 62},
            {"field_key": "invoice_number", "value": "257602519", "priority": 100,
             "run_key": "tesseract:170:6:balanced", "source": "tesseract", "confidence": 68},
            {"field_key": "invoice_serial", "value": "257602518", "priority": 110,
             "run_key": "tesseract:260:6:balanced", "source": "tesseract", "confidence": 66},
        ]
        primary = select_primary_candidates(rows, "purchase_invoice")
        self.assertEqual(len(primary), 3)
        decision = decide_document_number(
            [CandidateEvidence(row["value"], row["source"], row["run_key"], row["confidence"], row["field_key"])
             for row in primary],
            minimum_ocr_runs=2, minimum_confidence=80,
            support_confidence=50, minimum_distinct_dpis=2,
        )
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "conflicting_candidates")

    def test_competing_invoice_numbers_in_one_ocr_run_are_not_hidden_by_priority(self):
        rows = [
            {"field_key": "purchase_invoice_number", "value": "257602519", "priority": 112,
             "run_key": "tesseract:120:6:balanced", "source": "tesseract", "confidence": 90},
            {"field_key": "invoice_number", "value": "257602518", "priority": 100,
             "run_key": "tesseract:120:6:balanced", "source": "tesseract", "confidence": 92},
        ]
        primary = select_primary_candidates(rows, "purchase_invoice")
        self.assertEqual({row["value"] for row in primary}, {"257602519", "257602518"})
        decision = decide_document_number(
            [CandidateEvidence(row["value"], row["source"], row["run_key"], row["confidence"], row["field_key"])
             for row in primary],
            minimum_ocr_runs=2, minimum_confidence=80,
            support_confidence=50, minimum_distinct_dpis=2,
        )
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "conflicting_candidates")

    def test_same_digits_from_unrelated_primary_fields_do_not_auto_approve(self):
        evidence = [
            CandidateEvidence("576", "tesseract", "tesseract:120:6:balanced", 91, "journal_number"),
            CandidateEvidence("576", "tesseract", "tesseract:170:6:balanced", 93, "invoice_number"),
        ]
        result = decide_document_number(
            evidence,
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=50,
            minimum_distinct_dpis=2,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "conflicting_candidates")


class UploadSplitModeTests(unittest.TestCase):
    def test_single_document_mode_uses_a_reserved_non_barcode_marker(self):
        self.assertEqual(SINGLE_DOCUMENT_MODE, "__SMARTARCHIVE_SINGLE_DOCUMENT__")
        self.assertNotEqual(SINGLE_DOCUMENT_MODE, "0000111222")

    def test_no_separators_preserves_the_entire_pdf_as_one_section(self):
        sections = build_sections(273, [])
        self.assertEqual(len(sections), 1)
        self.assertEqual((sections[0].start_index, sections[0].end_index), (0, 272))
        self.assertEqual(sections[0].page_count, 273)


if __name__ == "__main__":
    unittest.main()
