from __future__ import annotations

import unittest
from dataclasses import asdict

from engines.naming.classification import classify_document_type
from engines.naming.decision import CandidateEvidence, decide_document_number
from engines.naming.extraction import extract_number_candidates, select_primary_candidates
from apps.documents.primary_policy import choose_primary_candidate


class PaperFamilyPatternTests(unittest.TestCase):
    def test_journal_entry_uses_journal_number_only(self):
        text = "قيد يومية رقم القيد: 576 رقم الحساب: 1200 إجمالي: 500"
        kind = classify_document_type(text)
        candidates = [asdict(item) for item in extract_number_candidates(text)]
        primary = select_primary_candidates(candidates, kind.code)
        self.assertEqual(kind.code, "journal_entry")
        self.assertEqual([(x["field_key"], x["normalized_value"]) for x in primary], [("journal_number", "576")])

    def test_tax_invoice_number_is_not_merged_into_generic_invoice_number(self):
        text = "فاتورة ضريبية رقم الفاتورة الضريبية: 26150500000130 الرقم الضريبي: 310156950500003"
        kind = classify_document_type(text)
        found = extract_number_candidates(text)
        self.assertEqual(kind.code, "tax_invoice")
        tax = [item for item in found if item.field_key == "tax_invoice_number"]
        vat = [item for item in found if item.field_key == "tax_registration_number"]
        self.assertEqual([item.normalized_value for item in tax], ["26150500000130"])
        self.assertEqual([item.normalized_value for item in vat], ["310156950500003"])
        primary = select_primary_candidates([asdict(item) for item in found], kind.code)
        self.assertEqual({item["normalized_value"] for item in primary}, {"26150500000130"})

    def test_generic_invoice_and_document_number_are_distinct_types(self):
        invoice = classify_document_type("رقم الفاتورة: 2577 تاريخ الفاتورة: 1/7/2026")
        document = classify_document_type("رقم المستند: 8129 تاريخ المستند: 1/7/2026")
        self.assertEqual(invoice.code, "invoice")
        self.assertEqual(document.code, "document")

    def test_supplier_invoice_reference_does_not_classify_document_as_purchase(self):
        kind = classify_document_type("رقم فاتورة المورد: 024061004 رقم المورد: 3741 الرقم الضريبي: 300472568400003")
        self.assertEqual(kind.code, "unknown")

    def test_independent_purchase_invoice_number_wins_over_supplier_reference(self):
        text = "رقم الفاتورة: 2577 اسم المورد: مصنع المقرمش رقم فاتورة المورد: 024061004 الرقم الضريبي: 300472568400003"
        kind = classify_document_type(text)
        primary = select_primary_candidates([asdict(item) for item in extract_number_candidates(text)], kind.code)
        self.assertEqual(kind.code, "purchase_invoice")
        self.assertEqual([item["normalized_value"] for item in primary], ["2577"])

    def test_all_zero_ocr_noise_is_rejected_but_short_sequence_numbers_remain_valid(self):
        zero = extract_number_candidates("رقم القيد: 0000")
        small = extract_number_candidates("رقم القيد: 7")
        self.assertEqual(zero, [])
        self.assertEqual([item.normalized_value for item in small], ["7"])

    def test_alias_labels_from_different_runs_remain_in_one_evidence_family(self):
        candidates = [
            {"field_key": "invoice_serial", "value": "26150500000130", "priority": 114, "source": "tesseract", "run_key": "tesseract:120:6:balanced"},
            {"field_key": "tax_invoice_number", "value": "26150500000130", "priority": 115, "source": "tesseract", "run_key": "tesseract:170:6:sharp"},
            {"field_key": "invoice_number", "value": "26150500000130", "priority": 105, "source": "tesseract", "run_key": "tesseract:260:6:balanced"},
        ]
        primary = select_primary_candidates(candidates, "tax_invoice")
        self.assertEqual(len(primary), 3)
        self.assertEqual({item["run_key"] for item in primary}, {item["run_key"] for item in candidates})

    def test_purchase_invoice_serial_alias_can_be_saved_as_primary_identifier(self):
        candidates = [{
            "field_key": "invoice_serial", "value": "901122", "priority": 114,
            "source": "tesseract", "confidence": 91,
        }]
        selected = choose_primary_candidate(candidates, "901122", "purchase_invoice")
        self.assertIsNotNone(selected)
        self.assertEqual(selected["field_key"], "invoice_serial")

    def test_explicit_purchase_number_survives_tax_invoice_heading_in_primary_policy(self):
        candidates = [{
            "field_key": "purchase_invoice_number", "value": "257602519", "priority": 116,
            "source": "tesseract", "confidence": 91,
        }]
        selected = choose_primary_candidate(candidates, "257602519", "tax_invoice")
        self.assertIsNotNone(selected)
        self.assertEqual(selected["field_key"], "purchase_invoice_number")


class DominantEvidenceTests(unittest.TestCase):
    def test_dominant_8219_style_consensus_can_overcome_two_weaker_outliers(self):
        evidence = [
            CandidateEvidence("17", "tesseract", "tesseract:170:3:sharp", 92.14, "invoice_number"),
            CandidateEvidence("17", "tesseract", "tesseract:260:6:balanced", 90.47, "invoice_number"),
            CandidateEvidence("17", "tesseract", "tesseract:120:3:sharp", 89.00, "invoice_serial"),
            CandidateEvidence("17", "tesseract", "tesseract:260:3:sharp", 88.50, "invoice_number"),
            CandidateEvidence("47", "tesseract", "tesseract:170:6:balanced", 74.19, "invoice_number"),
            CandidateEvidence("47", "tesseract", "tesseract:120:6:balanced", 73.83, "invoice_serial"),
        ]
        decision = decide_document_number(
            evidence, minimum_ocr_runs=2, minimum_confidence=80,
            support_confidence=50, minimum_distinct_dpis=2,
        )
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.value, "17")
        self.assertEqual(decision.reason, "dominant_cross_dpi_consensus")

    def test_two_strong_different_values_remain_a_hard_conflict(self):
        evidence = [
            CandidateEvidence("17", "tesseract", "tesseract:120:6:balanced", 92, "invoice_number"),
            CandidateEvidence("17", "tesseract", "tesseract:170:6:balanced", 91, "invoice_number"),
            CandidateEvidence("47", "tesseract", "tesseract:260:6:balanced", 91, "invoice_number"),
        ]
        decision = decide_document_number(evidence, 2, 80, 50, 2)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "conflicting_candidates")

    def test_repeated_weak_competitor_without_twelve_point_margin_stays_in_review(self):
        evidence = [
            CandidateEvidence("17", "tesseract", "tesseract:120:6:balanced", 86, "invoice_number"),
            CandidateEvidence("17", "tesseract", "tesseract:170:6:balanced", 85, "invoice_number"),
            CandidateEvidence("17", "tesseract", "tesseract:260:6:balanced", 84, "invoice_number"),
            CandidateEvidence("47", "tesseract", "tesseract:120:3:sharp", 78, "invoice_number"),
            CandidateEvidence("47", "tesseract", "tesseract:170:3:sharp", 77, "invoice_number"),
        ]
        decision = decide_document_number(evidence, 2, 80, 50, 2)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "conflicting_candidates")

    def test_purchase_invoice_does_not_fall_back_to_generic_document_number(self):
        candidates = [{
            "field_key": "document_number", "value": "8129", "normalized_value": "8129",
            "priority": 95,
        }]
        self.assertEqual(select_primary_candidates(candidates, "purchase_invoice"), [])

    def test_unknown_type_does_not_choose_between_journal_and_invoice_families(self):
        candidates = [
            {"field_key": "journal_number", "value": "576", "normalized_value": "576"},
            {"field_key": "invoice_number", "value": "2577", "normalized_value": "2577"},
        ]
        self.assertEqual(select_primary_candidates(candidates, "unknown"), [])

    def test_unknown_type_can_use_one_unambiguous_document_number_family(self):
        candidates = [{
            "field_key": "document_number", "value": "8129", "normalized_value": "8129",
        }]
        self.assertEqual(select_primary_candidates(candidates, "unknown"), candidates)

    def test_unknown_type_does_not_merge_journal_and_return_number_families(self):
        candidates = [
            {"field_key": "journal_number", "value": "576", "normalized_value": "576"},
            {"field_key": "return_number", "value": "47", "normalized_value": "47"},
        ]
        self.assertEqual(select_primary_candidates(candidates, "unknown"), [])


if __name__ == "__main__":
    unittest.main()

class AdditionalSaudiPaperPatternTests(unittest.TestCase):
    def test_tax_invoice_ocr_variants_keep_tax_field_distinct(self):
        for label in ("رقم الفاتورة الضريبية", "رقم فاتوره ضريبيه", "tax invoice number"):
            with self.subTest(label=label):
                candidates = extract_number_candidates(f"فاتورة ضريبية {label}: 26150500000130 الرقم الضريبي: 310156950500003")
                tax_candidates = [item for item in candidates if item.field_key == "tax_invoice_number"]
                vat_candidates = [item for item in candidates if item.field_key == "tax_registration_number"]
                self.assertEqual([item.normalized_value for item in tax_candidates], ["26150500000130"])
                self.assertEqual([item.normalized_value for item in vat_candidates], ["310156950500003"])

    def test_generic_invoice_label_does_not_match_tax_invoice_label(self):
        candidates = extract_number_candidates("رقم الفاتورة الضريبية: 26150500000130")
        fields = {item.field_key for item in candidates}
        self.assertIn("tax_invoice_number", fields)
        self.assertNotIn("invoice_number", fields)

    def test_same_digits_from_journal_and_invoice_are_not_cross_confirmed(self):
        evidence = [
            CandidateEvidence("576", "tesseract", "tesseract:120:6:balanced", 94, "journal_number"),
            CandidateEvidence("576", "tesseract", "tesseract:170:6:balanced", 93, "invoice_number"),
            CandidateEvidence("576", "tesseract", "tesseract:260:6:balanced", 92, "journal_number"),
        ]
        result = decide_document_number(evidence, 2, 80, 50, 2)
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "conflicting_candidates")
