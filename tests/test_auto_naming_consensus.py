from django.test import SimpleTestCase

from engines.naming.decision import CandidateEvidence, decide_document_number


class ConservativeAutoNamingConsensusTests(SimpleTestCase):
    def test_three_medium_reads_across_two_dpis_auto_approve(self):
        evidence = [
            CandidateEvidence("2602020000662", "tesseract", "tesseract:120:6:balanced", 68, "invoice_number"),
            CandidateEvidence("2602020000662", "tesseract", "tesseract:170:6:balanced", 72, "invoice_number"),
            CandidateEvidence("2602020000662", "tesseract", "tesseract:260:6:balanced", 65, "invoice_number"),
        ]
        result = decide_document_number(
            evidence,
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=50,
            minimum_distinct_dpis=2,
        )
        self.assertTrue(result.accepted)
        self.assertEqual(result.value, "2602020000662")
        self.assertEqual(result.agreement_count, 3)
        self.assertEqual(result.reason, "three_run_medium_cross_dpi_consensus")

    def test_two_medium_reads_are_not_enough(self):
        evidence = [
            CandidateEvidence("12345", "tesseract", "tesseract:120:6:balanced", 68, "invoice_number"),
            CandidateEvidence("12345", "tesseract", "tesseract:170:6:balanced", 72, "invoice_number"),
        ]
        result = decide_document_number(evidence, minimum_confidence=80, support_confidence=50)
        self.assertFalse(result.accepted)

    def test_competing_supported_number_blocks_medium_consensus(self):
        evidence = [
            CandidateEvidence("12345", "tesseract", "tesseract:120:6:balanced", 68, "invoice_number"),
            CandidateEvidence("12345", "tesseract", "tesseract:170:6:balanced", 72, "invoice_number"),
            CandidateEvidence("12345", "tesseract", "tesseract:260:6:balanced", 65, "invoice_number"),
            CandidateEvidence("12346", "tesseract", "tesseract:260:3:sharp", 61, "invoice_number"),
        ]
        result = decide_document_number(evidence, minimum_confidence=80, support_confidence=50)
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "conflicting_candidates")

    def test_three_unscored_reads_across_two_dpis_auto_approve(self):
        evidence = [
            CandidateEvidence("2602020000662", "tesseract", "tesseract:120:6:balanced", None, "invoice_number"),
            CandidateEvidence("2602020000662", "tesseract", "tesseract:120:3:sharp", None, "invoice_number"),
            CandidateEvidence("2602020000662", "tesseract", "tesseract:260:6:balanced", None, "invoice_number"),
        ]
        result = decide_document_number(
            evidence,
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=50,
            minimum_distinct_dpis=2,
        )
        self.assertTrue(result.accepted)
        self.assertEqual(result.value, "2602020000662")
        self.assertEqual(result.reason, "unscored_unanimous_cross_dpi_consensus")

    def test_unscored_conflict_is_never_auto_approved(self):
        evidence = [
            CandidateEvidence("12345", "tesseract", "tesseract:120:6:balanced", None, "invoice_number"),
            CandidateEvidence("12345", "tesseract", "tesseract:170:6:balanced", None, "invoice_number"),
            CandidateEvidence("12346", "tesseract", "tesseract:260:6:balanced", None, "invoice_number"),
        ]
        result = decide_document_number(evidence, minimum_confidence=80, support_confidence=50)
        self.assertFalse(result.accepted)
        self.assertEqual(result.reason, "conflicting_candidates")
