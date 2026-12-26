from __future__ import annotations

from django.test import SimpleTestCase

from engines.ocr.recognition import _append_candidates
from engines.ocr.tesseract import _rebuild_lines


class TokenConfidenceTests(SimpleTestCase):
    @staticmethod
    def _tesseract_data(words, confidences, line_numbers=None):
        count = len(words)
        return {
            "text": list(words),
            "conf": [str(value) for value in confidences],
            "block_num": [1] * count,
            "par_num": [1] * count,
            "line_num": list(line_numbers or [1] * count),
            "left": [index * 30 for index in range(count)],
            "top": [10 + (10 * (line_numbers[index] - 1)) if line_numbers else 10 for index in range(count)],
            "width": [20] * count,
            "height": [12] * count,
        }

    def test_candidate_uses_number_word_confidence_not_line_average(self):
        text, average, line_conf, boxes, line_words = _rebuild_lines(
            self._tesseract_data(["Invoice", "No", "17"], [99, 98, 28])
        )
        self.assertGreater(line_conf[0], 70)
        rows = []
        _append_candidates(
            rows, text, "tesseract", "tesseract:170:6:balanced", average,
            line_conf, boxes, line_words,
        )
        candidate = next(row for row in rows if row["field_key"] == "invoice_number")
        self.assertEqual(candidate["value"], "17")
        self.assertEqual(candidate["confidence"], 28.0)

    def test_arabic_digits_match_their_original_ocr_word(self):
        text, average, line_conf, boxes, line_words = _rebuild_lines(
            self._tesseract_data(["رقم", "الفاتوره", "١٧"], [95, 98, 41])
        )
        rows = []
        _append_candidates(
            rows, text, "tesseract", "tesseract:120:6:balanced", average,
            line_conf, boxes, line_words,
        )
        candidate = next(row for row in rows if row["field_key"] == "invoice_number")
        self.assertEqual(candidate["value"], "17")
        self.assertEqual(candidate["confidence"], 41.0)

    def test_unmatched_token_does_not_fall_back_to_high_line_confidence(self):
        rows = []
        _append_candidates(
            rows, "Invoice No 17", "tesseract", "tesseract:260:6:balanced", 96.0,
            (96.0,), ((0, 0, 200, 30),),
            ((('Invoice', 99.0), ('No', 98.0), ('47', 91.0)),),
        )
        candidate = next(row for row in rows if row["field_key"] == "invoice_number")
        self.assertIsNone(candidate["confidence"])

    def test_split_line_number_uses_its_own_word_confidence_and_box(self):
        text, average, line_conf, boxes, line_words = _rebuild_lines(
            self._tesseract_data(["Journal", "Number", "512"], [98, 97, 36], [1, 1, 2])
        )
        rows = []
        _append_candidates(
            rows, text, "tesseract", "tesseract:260:6:balanced", average,
            line_conf, boxes, line_words,
        )
        candidate = next(row for row in rows if row["field_key"] == "journal_number")
        self.assertEqual(candidate["confidence"], 36.0)
        self.assertEqual(candidate["line_box"], boxes[1])

    def test_legacy_call_without_word_map_keeps_backward_compatibility(self):
        rows = []
        _append_candidates(
            rows, "Journal Number: 512", "tesseract", "tesseract:120:6:balanced",
            70.0, (96.0,), ((1, 1, 10, 10),),
        )
        candidate = next(row for row in rows if row["field_key"] == "journal_number")
        self.assertEqual(candidate["confidence"], 96.0)
