import unittest

from engines.naming.decision import CandidateEvidence, decide_document_number
from engines.naming.extraction import extract_number_candidates
from engines.naming.normalization import normalize_arabic_text, normalize_number, safe_document_number


class NormalizationTests(unittest.TestCase):
    def test_arabic_indic_digits_are_normalized(self):
        self.assertEqual(normalize_number("١٢٩"), "129")
        self.assertEqual(normalize_number("۱۲۹"), "129")

    def test_arabic_letter_variants_are_normalized(self):
        self.assertEqual(normalize_arabic_text("إلى آفاق"), "الي افاق")
        self.assertEqual(normalize_arabic_text("الفاتورة"), "الفاتوره")

    def test_slashes_are_normalized_safely_for_document_names(self):
        self.assertEqual(normalize_number("INV/2026/129"), "INV-2026-129")
        self.assertEqual(safe_document_number("INV/2026/129"), "INV-2026-129")


class ExtractionTests(unittest.TestCase):
    def test_extracts_invoice_number_with_arabic_label(self):
        found = extract_number_candidates("رقم الفاتورة : ١٢٩")
        self.assertEqual([item.normalized_value for item in found], ["129"])

    def test_extracts_english_invoice_number(self):
        found = extract_number_candidates("Invoice Number: INV-12345")
        self.assertEqual([item.normalized_value for item in found], ["INV-12345"])

    def test_vat_registration_number_is_retained_as_secondary_not_primary(self):
        from dataclasses import asdict
        from engines.naming.extraction import select_primary_candidates

        found = extract_number_candidates("الرقم الضريبي: 310156950500003")

        # The new multi-identifier design retains labelled VAT data as a
        # searchable secondary identifier, but it must never become the
        # document's primary invoice number.
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].field_key, "tax_registration_number")
        self.assertEqual(found[0].label_kind, "secondary")
        self.assertEqual(
            select_primary_candidates([asdict(found[0])], "tax_invoice"),
            [],
        )

    def test_does_not_select_unlabelled_numbers(self):
        found = extract_number_candidates("Date 2026-12-03 Total 129.00")
        self.assertEqual(found, [])


class DecisionTests(unittest.TestCase):
    def test_conflict_always_forces_review_even_if_majority_agrees(self):
        evidence = [
            CandidateEvidence("129", "tesseract", "220:3"),
            CandidateEvidence("129", "tesseract", "300:6"),
            CandidateEvidence("429", "tesseract", "220:6"),
        ]
        decision = decide_document_number(evidence, minimum_ocr_runs=2)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "conflicting_candidates")

    def test_two_independent_ocr_runs_can_agree(self):
        evidence = [
            CandidateEvidence("129", "tesseract", "220:3"),
            CandidateEvidence("129", "tesseract", "300:6"),
        ]
        decision = decide_document_number(evidence, minimum_ocr_runs=2)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.value, "129")

    def test_pdf_text_and_ocr_agreement_can_be_accepted(self):
        evidence = [
            CandidateEvidence("129", "pdf_text", "pdf_text"),
            CandidateEvidence("129", "tesseract", "220:3"),
        ]
        decision = decide_document_number(evidence, minimum_ocr_runs=2)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.reason, "pdf_text_and_ocr_agreement")

    def test_single_read_is_not_enough(self):
        evidence = [CandidateEvidence("129", "tesseract", "220:3")]
        decision = decide_document_number(evidence, minimum_ocr_runs=2)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "insufficient_independent_evidence")


if __name__ == "__main__":
    unittest.main()

class SampleCorpusTests(unittest.TestCase):
    """Grounded OCR snippets transcribed from the four uploaded sample PDFs."""

    def _primary(self, text):
        from engines.naming.classification import classify_document_type
        from engines.naming.extraction import select_primary_candidates
        kind = classify_document_type(text)
        candidates = [item.__dict__ for item in extract_number_candidates(text)]
        primary = select_primary_candidates(candidates, kind.code)
        return kind, primary

    def test_daily_journal_uses_journal_entry_number(self):
        text = "نوع الوثيقة : قيد يومية قيد يومية رقم القيد : 576 تاريخ المستند : 29/06/2026"
        kind, primary = self._primary(text)
        self.assertEqual(kind.code, "journal_entry")
        self.assertEqual([item["value"] for item in primary], ["576"])

    def test_purchase_invoice_does_not_use_supplier_or_tax_references(self):
        text = (
            "HALA TRADING COMPANY رقم الفاتورة : 2577 تاريخ الفاتورة : 01/07/2026\n"
            "اسم المورد : مصنع المقرمش الاول للتعبئة والتغليف\n"
            "رقم فاتورة المورد : 024061004 رقم المورد : 3741 الرقم الضريبي : 300472568400003"
        )
        kind, primary = self._primary(text)
        self.assertEqual(kind.code, "purchase_invoice")
        self.assertEqual([item["value"] for item in primary], ["2577"])

    def test_purchase_return_prefers_return_number_over_attachment_invoice(self):
        text = (
            "فواتير مردود المشتريات Purchase Returns Invoices\n"
            "07/01/2026 : رقم المردود : 47 نوع المردود : آجل\n"
            "مرجع من فاتورة 81"
        )
        kind, primary = self._primary(text)
        self.assertEqual(kind.code, "purchase_return")
        self.assertEqual([item["value"] for item in primary], ["47"])

    def test_sales_tax_invoice_supports_reversed_bilingual_serial_label(self):
        text = "Tax Invoice\n26150500000130 : Invoice Serial / تسلسل الفاتورة\nInvoice Date 25/02/2026"
        kind, primary = self._primary(text)
        self.assertEqual(kind.code, "tax_invoice")
        self.assertEqual([item["value"] for item in primary], ["26150500000130"])

    def test_supplier_invoice_reference_is_not_a_primary_document_number(self):
        found = extract_number_candidates("رقم فاتورة المورد : 024061004 رقم المورد : 3741")
        self.assertEqual(found, [])

class MetadataTests(unittest.TestCase):
    def test_supplier_name_stops_before_supplier_invoice_reference(self):
        from engines.naming.metadata import extract_document_metadata
        data = extract_document_metadata(
            "تاريخ الفاتورة : 01/07/2026\n"
            "اسم المورد : مصنع المقرمش الأول للتعبئة والتغليف "
            "رقم فاتورة المورد : 024061004 رقم المورد : 3741 "
            "الرقم الضريبي : 300472568400003"
        )
        self.assertEqual(data["document_date_text"], "01/07/2026")
        self.assertEqual(data["supplier_name"], "مصنع المقرمش الاول للتعبئه والتغليف")
        self.assertEqual(data["supplier_invoice_reference"], "024061004")

    def test_return_date_is_supported(self):
        from engines.naming.metadata import extract_document_metadata
        data = extract_document_metadata("تاريخ المردود : 07/01/2026 رقم المردود : 47")
        self.assertEqual(data["document_date_text"], "07/01/2026")


class StrictThresholdTests(unittest.TestCase):
    def test_three_matching_configurations_are_required_when_configured(self):
        evidence = [
            CandidateEvidence("2577", "tesseract", "170:6:balanced", 88),
            CandidateEvidence("2577", "tesseract", "170:11:sharp", 82),
        ]
        decision = decide_document_number(evidence, minimum_ocr_runs=3, minimum_confidence=35)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "insufficient_independent_evidence")

    def test_label_focus_is_not_counted_as_a_third_full_page_run(self):
        evidence = [
            CandidateEvidence("2577", "tesseract", "170:6:balanced", 88),
            CandidateEvidence("2577", "tesseract", "170:11:sharp", 82),
            CandidateEvidence("2577", "tesseract", "220:7:label_focus", 94),
        ]
        decision = decide_document_number(evidence, minimum_ocr_runs=3, minimum_confidence=35)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "insufficient_independent_evidence")

    def test_label_focus_disagreement_still_forces_review(self):
        evidence = [
            CandidateEvidence("2577", "tesseract", "170:6:balanced", 88),
            CandidateEvidence("2577", "tesseract", "170:11:sharp", 82),
            CandidateEvidence("2577", "tesseract", "220:6:balanced", 86),
            CandidateEvidence("2579", "tesseract", "220:7:label_focus", 94),
        ]
        decision = decide_document_number(evidence, minimum_ocr_runs=3, minimum_confidence=35)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "conflicting_candidates")


class OCRMetadataEdgeCaseTests(unittest.TestCase):
    def test_supplier_name_stops_before_normalized_currency_label(self):
        from engines.naming.metadata import extract_document_metadata
        data = extract_document_metadata(
            "اسم المورد : مصنع المقرمش الاول للتعبئة والتغليف العمله : SAR رقم المورد : 3741"
        )
        self.assertEqual(data["supplier_name"], "مصنع المقرمش الاول للتعبئه والتغليف")


class OCRLabelNoiseTests(unittest.TestCase):
    def test_sales_serial_survives_common_bilingual_ocr_label_errors(self):
        text = "2615050000130 | :Imvoice Serial / تسلسل الفقورة"
        found = extract_number_candidates(text)
        self.assertEqual(len(found), 1)
        self.assertEqual(found[0].field_key, "invoice_serial")
        self.assertEqual(found[0].normalized_value, "2615050000130")

    def test_low_confidence_evidence_is_not_automatically_accepted(self):
        evidence = [
            CandidateEvidence("2577", "tesseract", "120:6:balanced", 57),
            CandidateEvidence("2577", "tesseract", "120:3:sharp", 63),
            CandidateEvidence("2577", "tesseract", "170:6:balanced", 68),
        ]
        decision = decide_document_number(evidence, minimum_ocr_runs=3, minimum_confidence=60)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "low_confidence_evidence")


class ActualSampleOcrNoiseTests(unittest.TestCase):
    def test_journal_number_skips_spurious_zero_before_real_number(self):
        text = "نوع الوثيقة : قيد يومية قيد يومية ارقم القيد :0 576 تاريخ السند : 29/06/2026 رقم المرجع : عدد مرفقات"
        found = extract_number_candidates(text)
        primary = [item for item in found if item.field_key == "journal_number"]
        self.assertEqual([item.normalized_value for item in primary], ["576"])


class ConfidenceAwareDecisionTests(unittest.TestCase):
    def test_weak_ocr_outlier_does_not_veto_two_strong_matching_reads(self):
        evidence = [
            CandidateEvidence("576", "tesseract", "tesseract:120:6:balanced", 81.2),
            CandidateEvidence("576", "tesseract", "tesseract:170:6:sharp", 78.0),
            CandidateEvidence("8576", "tesseract", "tesseract:170:3:balanced", 18.0),
        ]
        decision = decide_document_number(evidence, minimum_ocr_runs=2, minimum_confidence=60)
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.value, "576")

    def test_strong_ocr_conflict_still_requires_review(self):
        evidence = [
            CandidateEvidence("576", "tesseract", "tesseract:120:6:balanced", 81.2),
            CandidateEvidence("8576", "tesseract", "tesseract:170:6:sharp", 78.0),
        ]
        decision = decide_document_number(evidence, minimum_ocr_runs=2, minimum_confidence=60)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "conflicting_candidates")


class SaudiInvoiceSerialTests(unittest.TestCase):
    def test_saudi_vat_number_is_not_promoted_to_invoice_serial(self):
        from engines.naming.extraction import select_primary_candidates
        candidates = [
            {"field_key": "invoice_serial", "value": "310156950500003", "priority": 110},
            {"field_key": "invoice_serial", "value": "2615050000130", "priority": 110},
        ]
        selected = select_primary_candidates(candidates, "tax_invoice")
        self.assertEqual([item["value"] for item in selected], ["2615050000130"])


class TieredConfidenceDecisionTests(unittest.TestCase):
    def test_two_reads_with_one_strong_read_can_override_one_medium_noise_read(self):
        evidence = [
            CandidateEvidence("576", "tesseract", "tesseract:120:6:balanced", 81.2),
            CandidateEvidence("576", "tesseract", "tesseract:260:6:sharp", 56.8),
            CandidateEvidence("876", "tesseract", "tesseract:170:6:balanced", 72.7),
        ]
        decision = decide_document_number(
            evidence, minimum_ocr_runs=2, minimum_confidence=80, support_confidence=50
        )
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.value, "576")

    def test_two_medium_reads_of_competing_number_keep_document_in_review(self):
        evidence = [
            CandidateEvidence("576", "tesseract", "tesseract:120:6:balanced", 81.2),
            CandidateEvidence("576", "tesseract", "tesseract:260:6:sharp", 56.8),
            CandidateEvidence("876", "tesseract", "tesseract:170:6:balanced", 72.7),
            CandidateEvidence("876", "tesseract", "tesseract:170:3:sharp", 68.0),
        ]
        decision = decide_document_number(
            evidence, minimum_ocr_runs=2, minimum_confidence=80, support_confidence=50
        )
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "conflicting_candidates")

class CrossDpiApprovalTests(unittest.TestCase):
    def test_same_dpi_psm_variants_are_not_two_independent_confirmations(self):
        evidence = [
            CandidateEvidence("2577", "tesseract", "tesseract:120:6:balanced", 91.0),
            CandidateEvidence("2577", "tesseract", "tesseract:120:3:sharp", 89.0),
        ]
        decision = decide_document_number(evidence, minimum_ocr_runs=2, minimum_confidence=80)
        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "insufficient_independent_evidence")

    def test_uploaded_journal_sample_is_auto_named_from_strong_plus_support_read(self):
        evidence = [
            CandidateEvidence("576", "tesseract", "tesseract:120:6:balanced", 81.2, "journal_number"),
            CandidateEvidence("576", "tesseract", "tesseract:260:6:sharp", 56.8, "journal_number"),
            CandidateEvidence("876", "tesseract", "tesseract:170:6:balanced", 72.7, "journal_number"),
            CandidateEvidence("8576", "tesseract", "tesseract:170:3:sharp", 49.5, "journal_number"),
        ]
        decision = decide_document_number(
            evidence, minimum_ocr_runs=2, minimum_confidence=80, support_confidence=50
        )
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.value, "576")

    def test_uploaded_purchase_and_return_samples_are_auto_named(self):
        cases = [
            (
                "2577",
                [
                    CandidateEvidence("2577", "tesseract", "tesseract:120:6:balanced", 89.8, "invoice_number"),
                    CandidateEvidence("2577", "tesseract", "tesseract:260:3:sharp", 91.7, "invoice_number"),
                ],
            ),
            (
                "47",
                [
                    CandidateEvidence("47", "tesseract", "tesseract:120:6:balanced", 88.6, "return_number"),
                    CandidateEvidence("47", "tesseract", "tesseract:260:3:sharp", 85.7, "return_number"),
                ],
            ),
        ]
        for expected, evidence in cases:
            with self.subTest(expected=expected):
                decision = decide_document_number(
                    evidence, minimum_ocr_runs=2, minimum_confidence=80, support_confidence=50
                )
                self.assertTrue(decision.accepted)
                self.assertEqual(decision.value, expected)

    def test_uploaded_sales_sample_ignores_medium_false_read_and_accepts_cross_dpi_serial(self):
        evidence = [
            CandidateEvidence("2615050000130", "tesseract", "tesseract:170:3:balanced", 91.0, "invoice_serial"),
            CandidateEvidence("2615050000130", "tesseract", "tesseract:260:3:sharp", 91.0, "invoice_serial"),
            CandidateEvidence("72615050000130", "tesseract", "tesseract:120:3:balanced", 74.4, "invoice_serial"),
        ]
        decision = decide_document_number(
            evidence, minimum_ocr_runs=2, minimum_confidence=80, support_confidence=50
        )
        self.assertTrue(decision.accepted)
        self.assertEqual(decision.value, "2615050000130")

class UnscoredConsensusDecisionTests(unittest.TestCase):

    def test_three_unscored_matching_runs_across_two_dpis_are_accepted(self):
        evidence = [
            CandidateEvidence(
                "2602020000662", "tesseract",
                "tesseract:120:6:balanced", None, "invoice_number"
            ),
            CandidateEvidence(
                "2602020000662", "tesseract",
                "tesseract:120:3:sharp", None, "invoice_number"
            ),
            CandidateEvidence(
                "2602020000662", "tesseract",
                "tesseract:260:6:balanced", None, "invoice_number"
            ),
        ]

        decision = decide_document_number(
            evidence,
            minimum_ocr_runs=2,
            minimum_confidence=80,
            support_confidence=40,
            minimum_distinct_dpis=2,
        )

        self.assertTrue(decision.accepted)
        self.assertEqual(decision.value, "2602020000662")
        self.assertEqual(decision.agreement_count, 3)
        self.assertEqual(
            decision.reason,
            "unscored_unanimous_cross_dpi_consensus",
        )

    def test_three_unscored_runs_at_one_dpi_are_not_accepted(self):
        evidence = [
            CandidateEvidence(
                "129", "tesseract",
                "tesseract:120:6:balanced", None, "invoice_number"
            ),
            CandidateEvidence(
                "129", "tesseract",
                "tesseract:120:3:sharp", None, "invoice_number"
            ),
            CandidateEvidence(
                "129", "tesseract",
                "tesseract:120:11:balanced", None, "invoice_number"
            ),
        ]

        decision = decide_document_number(
            evidence,
            minimum_confidence=80,
            support_confidence=40,
        )

        self.assertFalse(decision.accepted)
        self.assertEqual(
            decision.reason,
            "insufficient_independent_evidence",
        )

    def test_unscored_conflicting_numbers_are_never_accepted(self):
        evidence = [
            CandidateEvidence(
                "129", "tesseract",
                "tesseract:120:6:balanced", None, "invoice_number"
            ),
            CandidateEvidence(
                "129", "tesseract",
                "tesseract:120:3:sharp", None, "invoice_number"
            ),
            CandidateEvidence(
                "429", "tesseract",
                "tesseract:260:6:balanced", None, "invoice_number"
            ),
        ]

        decision = decide_document_number(
            evidence,
            minimum_confidence=80,
            support_confidence=40,
        )

        self.assertFalse(decision.accepted)
        self.assertEqual(decision.reason, "conflicting_candidates")

    def test_label_focus_does_not_count_as_a_full_page_run(self):
        evidence = [
            CandidateEvidence(
                "129", "tesseract",
                "tesseract:120:6:balanced", None, "invoice_number"
            ),
            CandidateEvidence(
                "129", "tesseract",
                "tesseract:120:3:sharp", None, "invoice_number"
            ),
            CandidateEvidence(
                "129", "tesseract",
                "tesseract:260:6:label_focus", None, "invoice_number"
            ),
        ]

        decision = decide_document_number(
            evidence,
            minimum_confidence=80,
            support_confidence=40,
        )

        self.assertFalse(decision.accepted)    
