from django.test import SimpleTestCase

from engines.naming.decision import CandidateEvidence, decide_document_number


class PrecisionGuardrailTests(SimpleTestCase):
    def test_independent_cross_dpi_strong_agreement_is_accepted(self):
        result = decide_document_number(
            [
                CandidateEvidence("12345", "tesseract", "tesseract:120:6:balanced", 91, "purchase_invoice_number"),
                CandidateEvidence("12345", "tesseract", "tesseract:170:6:balanced", 88, "purchase_invoice_number"),
            ],
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=50,
            minimum_distinct_dpis=2,
        )
        self.assertTrue(result.accepted)
        self.assertEqual(result.value, "12345")

    def test_competing_strong_primary_values_are_never_resolved_by_majority(self):
        result = decide_document_number(
            [
                CandidateEvidence("12345", "tesseract", "tesseract:120:6:balanced", 93, "purchase_invoice_number"),
                CandidateEvidence("12345", "tesseract", "tesseract:170:6:balanced", 90, "purchase_invoice_number"),
                CandidateEvidence("12346", "tesseract", "tesseract:260:6:balanced", 87, "purchase_invoice_number"),
            ],
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=50,
            minimum_distinct_dpis=2,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "conflicting_candidates")

    def test_two_runs_at_same_dpi_are_not_independent_resolution_evidence(self):
        result = decide_document_number(
            [
                CandidateEvidence("12345", "tesseract", "tesseract:120:6:balanced", 90, "purchase_invoice_number"),
                CandidateEvidence("12345", "tesseract", "tesseract:120:3:sharp", 91, "purchase_invoice_number"),
            ],
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=50,
            minimum_distinct_dpis=2,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "insufficient_independent_evidence")

    def test_low_confidence_single_read_is_not_automatically_accepted(self):
        result = decide_document_number(
            [CandidateEvidence("12345", "tesseract", "tesseract:170:6:balanced", 42, "purchase_invoice_number")],
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=50,
            minimum_distinct_dpis=2,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "low_confidence_evidence")

    def test_label_focus_run_cannot_replace_full_page_runs(self):
        result = decide_document_number(
            [
                CandidateEvidence("12345", "tesseract", "tesseract:120:6:balanced", 90, "purchase_invoice_number"),
                CandidateEvidence("12345", "tesseract", "tesseract:170:7:label_focus", 98, "purchase_invoice_number"),
            ],
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=50,
            minimum_distinct_dpis=2,
        )
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "insufficient_independent_evidence")
