from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings
from PIL import Image

from engines.ocr.tesseract import OCRAttempt
from engines.ocr.recognition import recognize_first_page


class _FakePage:
    def get_text(self, _kind):
        return ""


def _fake_candidate(target, text, source, run_key, confidence,
                    line_confidences=(), line_boxes=(), line_word_confidences=()):
    if not text:
        return
    word_confidence = (
        line_confidences[0]
        if line_confidences
        else confidence
    )
    target.append({
        "source": source,
        "run_key": run_key,
        "value": "12345",
        "display_value": "12345",
        "label": "Invoice No",
        "context": "Invoice No 12345",
        "confidence": word_confidence,
        "field_key": "invoice_number",
        "priority": 100,
        "line_box": line_boxes[0] if line_boxes else None,
    })


class AdaptiveOcrOrderTests(SimpleTestCase):
    @override_settings(
        OCR_DPI_STEPS=[120, 170, 260],
        OCR_PSM_MODES=[6, 3],
        OCR_AUTO_APPROVAL_MIN_RUNS=2,
        OCR_MIN_WORD_CONFIDENCE=80,
        OCR_MIN_SUPPORT_CONFIDENCE=50,
        OCR_LABEL_FOCUS_ENABLED=False,
        OCR_MAX_PIXELS=9_000_000,
    )
    def test_primary_psm_checks_two_dpis_before_trying_alternate_psm(self):
        calls = []

        def fake_ocr(image, dpi, psm, profile="balanced"):
            calls.append((dpi, psm, profile))
            return OCRAttempt(
                dpi=dpi,
                psm=psm,
                text="Invoice No 12345",
                average_confidence=92.0,
                elapsed_ms=100,
                line_confidences=(92.0,),
                line_boxes=((10, 10, 100, 30),),
                profile=profile,
            )

        with (
            patch("engines.ocr.recognition.render_page_image", return_value=Image.new("RGB", (200, 100))) as render,
            patch("engines.ocr.recognition.recognize_image", side_effect=fake_ocr),
            patch("engines.ocr.recognition._append_candidates", side_effect=_fake_candidate),
            patch("engines.ocr.recognition.classify_document_type", return_value=SimpleNamespace(code="unknown", confidence=0.9)),
        ):
            bundle, _ = recognize_first_page(_FakePage())

        self.assertEqual(calls, [(120, 6, "balanced"), (170, 6, "balanced")])
        self.assertTrue(bundle.stopped_early)
        self.assertEqual(bundle.stop_reason, "strong_cross_dpi_consensus")
        self.assertEqual(len(bundle.attempts), 2)

    @override_settings(
        OCR_DPI_STEPS=[120, 170, 260],
        OCR_PSM_MODES=[6, 3],
        OCR_AUTO_APPROVAL_MIN_RUNS=2,
        OCR_MIN_WORD_CONFIDENCE=80,
        OCR_MIN_SUPPORT_CONFIDENCE=50,
        OCR_LABEL_FOCUS_ENABLED=False,
        OCR_MAX_PIXELS=9_000_000,
    )
    def test_medium_only_consensus_waits_for_three_full_page_runs(self):
        calls = []

        def fake_ocr(image, dpi, psm, profile="balanced"):
            calls.append((dpi, psm, profile))
            confidence = 65.0 if psm == 6 else 88.0
            return OCRAttempt(
                dpi=dpi,
                psm=psm,
                text="Invoice No 12345",
                average_confidence=confidence,
                elapsed_ms=100,
                line_confidences=(confidence,),
                line_boxes=((10, 10, 100, 30),),
                profile=profile,
            )

        with (
            patch("engines.ocr.recognition.render_page_image", return_value=Image.new("RGB", (200, 100))),
            patch("engines.ocr.recognition.recognize_image", side_effect=fake_ocr),
            patch("engines.ocr.recognition._append_candidates", side_effect=_fake_candidate),
            patch("engines.ocr.recognition.classify_document_type", return_value=SimpleNamespace(code="unknown", confidence=0.9)),
        ):
            bundle, _ = recognize_first_page(_FakePage())

        self.assertEqual(
            calls,
            [
                (120, 6, "balanced"),
                (170, 6, "balanced"),
                (260, 6, "balanced"),
            ],
        )
        self.assertTrue(bundle.stopped_early)
        self.assertEqual(bundle.stop_reason, "three_run_medium_consensus")
        self.assertEqual(len(bundle.attempts), 3)
        self.assertTrue(all(attempt.average_confidence == 65.0 for attempt in bundle.attempts))

    @override_settings(
        OCR_DPI_STEPS=[120, 170, 260],
        OCR_PSM_MODES=[6, 3],
        OCR_AUTO_APPROVAL_MIN_RUNS=2,
        OCR_MIN_WORD_CONFIDENCE=80,
        OCR_MIN_SUPPORT_CONFIDENCE=50,
        OCR_LABEL_FOCUS_ENABLED=True,
        OCR_MAX_PIXELS=9_000_000,
    )
    def test_strong_cross_dpi_agreement_skips_redundant_label_focus_pass(self):
        calls = []

        def fake_ocr(image, dpi, psm, profile="balanced"):
            calls.append((dpi, psm, profile))
            return OCRAttempt(
                dpi=dpi,
                psm=psm,
                text="Invoice No 12345",
                average_confidence=92.0,
                elapsed_ms=100,
                line_confidences=(92.0,),
                line_boxes=((10, 10, 100, 30),),
                profile=profile,
            )

        with (
            patch("engines.ocr.recognition.render_page_image", return_value=Image.new("RGB", (200, 100))),
            patch("engines.ocr.recognition.recognize_image", side_effect=fake_ocr),
            patch("engines.ocr.recognition._append_candidates", side_effect=_fake_candidate),
            patch("engines.ocr.recognition.classify_document_type", return_value=SimpleNamespace(code="unknown", confidence=0.9)),
        ):
            bundle, _ = recognize_first_page(_FakePage())

        self.assertEqual(calls, [(120, 6, "balanced"), (170, 6, "balanced")])
        self.assertTrue(bundle.stopped_early)
        self.assertEqual(bundle.stop_reason, "strong_cross_dpi_consensus")
        self.assertFalse(bundle.label_focus_attempted)
        self.assertEqual(len(bundle.attempts), 2)
