"""Read an invoice serial from its own header cell instead of the whole page.

The printed table rules around the number are what defeats a normal pass, so
they are erased first. One pass then finds the "Invoice Serial" label and the
number beside it. A second pass reads that number alone at another resolution.
If only the label is found, check the adjacent cell for red Arabic-Indic digits.
The evidence uses the same decision rules as a full recognition.

A result from here is only a proposal. The pipeline uses it when the sequence of
the upload confirms it, and otherwise runs the full recognition.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import time

from django.conf import settings
import numpy as np
from PIL import Image
import pymupdf as fitz

from engines.naming.classification import classify_document_type
from engines.naming.extraction import looks_like_vat_registration
from engines.ocr.recognition import (
    RecognitionBundle, _confidence_token, _current_decision, _isolated_word, _label_word,
    _word_row_overlap,
)
from engines.ocr.arabic_serial import read_digits
from engines.ocr.tesseract import OCRAttempt, recognize_image
from engines.pdf.renderer import render_page_image

PROFILE = "fast_serial"
CELL_PROFILE = "fast_serial_cell"
_RENDER_DPI = 300
_HEADER_DPI = 200
_CELL_DPI = 260
# Left, top, right and bottom of the searched header area, as page fractions.
_HEADER = (.55, .05, 1.0, .26)


@dataclass(frozen=True)
class FastRead:
    """`labelled` tells an unread invoice apart from a page that is not one."""
    labelled: bool = False
    value: str = ""
    bundle: RecognitionBundle | None = None
    text: str = ""


def _straight_runs(dark: np.ndarray, length: int) -> np.ndarray:
    """Mark the pixels of every horizontal dark run of at least `length`."""
    height, width = dark.shape
    if width <= length:
        return np.zeros_like(dark)
    total = np.cumsum(np.pad(dark, ((0, 0), (1, 0))), axis=1, dtype=np.int32)
    starts = (total[:, length:] - total[:, :-length]) == length
    edges = np.zeros((height, width + 1), dtype=np.int32)
    edges[:, :starts.shape[1]] += starts
    edges[:, length:length + starts.shape[1]] -= starts
    return np.cumsum(edges, axis=1)[:, :-1] > 0


def _thicken(mask: np.ndarray) -> np.ndarray:
    """Cover the blurred rows on both sides of a rule."""
    grown = mask.copy()
    for step in (1, 2):
        grown[step:] |= mask[:-step]
        grown[:-step] |= mask[step:]
    return grown


def erase_rules(image: Image.Image) -> Image.Image:
    """Whiten table rules; strokes of printed text are far shorter."""
    pixels = np.array(image, dtype=np.uint8)
    dark = pixels < 170
    rules = _thicken(_straight_runs(dark, _RENDER_DPI // 5))
    rules |= _thicken(_straight_runs(dark.T, _RENDER_DPI * 4 // 25)).T
    pixels[rules] = 255
    return Image.fromarray(pixels)


def _resize(image: Image.Image, dpi: int) -> Image.Image:
    scale = dpi / _RENDER_DPI
    return image.resize((max(1, round(image.width * scale)), max(1, round(image.height * scale))),
                        Image.Resampling.BILINEAR, reducing_gap=2.0)


def _serial_label(attempt):
    """Return the box around the single printed "Invoice Serial" label."""
    words = [(_label_word(text), score, box) for text, score, box in attempt.word_boxes]
    found = []
    for first, first_score, a in words:
        for second, second_score, b in words:
            # A colon touching the word is often read as one extra letter.
            if not (re.fullmatch(r"[a-z]?invoice|imvoice|invoce", first) and second == "serial"):
                continue
            # Compare where the words start: on a bilingual line the box of the
            # first word can stretch over the whole line.
            height = a[3] - a[1]
            if (_word_row_overlap(a, b) and 2 * height <= b[0] - a[0] <= 7 * height
                    and max(first_score or 0, second_score or 0) >= 80):
                found.append((min(a[0], b[0]), min(a[1], b[1]), max(a[2], b[2]), max(a[3], b[3])))
    return found[0] if len(found) == 1 else None


def _number_beside(attempt, label):
    """Return the only long number on the label's row, directly to its left."""
    height = label[3] - label[1]
    row = [(text, score, box) for text, score, box in attempt.word_boxes
           if _word_row_overlap(label, box) and box[2] <= label[0] + .5 * height]
    numbers = [(_confidence_token(text), score, box) for text, score, box in row]
    numbers = [item for item in numbers if re.fullmatch(r"[0-9]{8,20}", item[0])]
    if len(numbers) != 1:
        return None
    value, score, box = numbers[0]
    if label[0] - box[2] > 8 * height or looks_like_vat_registration(value):
        return None
    between = [text for text, _, other in row
               if other[0] >= box[2] and re.search(r"[0-9]", _confidence_token(text))]
    return None if between else (value, score, box)


def _candidate(value, score, dpi, psm, profile, context):
    return {
        "source": "tesseract", "run_key": f"tesseract:{dpi}:{psm}:{profile}",
        "value": value, "display_value": value, "label": "Invoice Serial",
        "context": context, "confidence": score, "field_key": "invoice_serial",
        "priority": 114, "line_box": None,
    }


def _red_serial(page, overview, label):
    """Map the confirmed label back to page points and read only its left-hand cell."""
    x = page.rect.width * _HEADER[0] + label[0] * 72 / _HEADER_DPI
    y = page.rect.height * _HEADER[1] + (label[1] + label[3]) * 36 / _HEADER_DPI
    clip = fitz.Rect(x - .15 * page.rect.width, y - 9, x, y + 9) & page.rect
    if clip.is_empty:
        return FastRead(labelled=True)
    attempts = [overview]
    candidates = []
    required = max(2, int(settings.OCR_AUTO_APPROVAL_MIN_RUNS))
    for dpi in (_RENDER_DPI, _CELL_DPI, 340, 320, 360, 280):
        if clip.get_area() * (dpi / 72) ** 2 > settings.OCR_MAX_PIXELS:
            continue
        start = time.perf_counter()
        pix = page.get_pixmap(dpi=dpi, clip=clip, colorspace=fitz.csRGB)
        result = read_digits(Image.frombytes("RGB", (pix.width, pix.height), pix.samples))
        if not result:
            continue
        value, score = result
        if looks_like_vat_registration(value) or (candidates and candidates[0]["value"] != value):
            return FastRead(labelled=True)
        elapsed = round((time.perf_counter() - start) * 1000)
        attempt = OCRAttempt(dpi, 7, value, score, elapsed, profile="arabic_serial_template")
        attempts.append(attempt)
        candidates.append(_candidate(value, score, dpi, 7, attempt.profile, f"Invoice Serial {value}"))
        if len(candidates) >= required:
            return _proposal(tuple(attempts), tuple(candidates), overview.text + "\nInvoice Serial " + value)
    return FastRead(labelled=True)


def read_invoice_serial(page) -> FastRead:
    """Propose the serial printed beside the label, or say what was missing."""
    if (page.get_text("text") or "").strip():
        return FastRead()  # Digital text is better evidence; the full path uses it.
    image = render_page_image(page, _RENDER_DPI, settings.OCR_MAX_PIXELS, gray=True)
    width, height = image.size
    # Low resolution scans are enlarged so that rule lengths and text match.
    scale = _RENDER_DPI / (width / max(page.rect.width / 72, .1))
    left, top, right, bottom = (round(f * n) for f, n in zip(_HEADER, (width, height, width, height)))
    header = image.crop((left, top, right, bottom))
    if abs(scale - 1) > .02:
        header = header.resize((round(header.width * scale), round(header.height * scale)),
                               Image.Resampling.BILINEAR)
    header = erase_rules(header)

    overview = recognize_image(_resize(header, _HEADER_DPI), dpi=_HEADER_DPI, psm=11, profile=PROFILE)
    label = _serial_label(overview)
    if label is None and any(_label_word(word) == "serial" for word, _, _ in overview.word_boxes):
        english = recognize_image(_resize(header, _HEADER_DPI), dpi=_HEADER_DPI, psm=11,
                                  profile="invoice_label_en")
        label = _serial_label(english)
        if label is not None:
            return _red_serial(page, english, label)
    if label is None:
        return FastRead()
    number = _number_beside(overview, label)
    if number is None:
        return _red_serial(page, overview, label)
    value, score, box = number

    ratio = _RENDER_DPI / _HEADER_DPI
    margin = .35 * (box[3] - box[1])
    cell = header.crop((max(0, round((box[0] - margin) * ratio)), max(0, round((box[1] - margin) * ratio)),
                        min(header.width, round((box[2] + margin) * ratio)),
                        min(header.height, round((box[3] + margin) * ratio))))
    padded = Image.new("L", (cell.width + 60, cell.height + 60), 255)
    padded.paste(cell, (30, 30))
    reading = recognize_image(_resize(padded, _CELL_DPI), dpi=_CELL_DPI, psm=7, profile=CELL_PROFILE)
    isolated = _isolated_word(reading)
    if isolated is None:
        return FastRead(labelled=True)

    candidates = (
        _candidate(value, score, _HEADER_DPI, 11, PROFILE, f"Invoice Serial {value}"),
        _candidate(isolated[0], isolated[1], _CELL_DPI, 7, CELL_PROFILE, f"Serial cell: {reading.text}"),
    )
    return _proposal((overview, reading), candidates, overview.text)


def _proposal(attempts, candidates, text):
    document_type = classify_document_type(text)
    decision = _current_decision(
        list(candidates), document_type.code, max(2, int(settings.OCR_AUTO_APPROVAL_MIN_RUNS)),
        float(settings.OCR_MIN_WORD_CONFIDENCE), float(getattr(settings, "OCR_MIN_SUPPORT_CONFIDENCE", 50)),
        min(2, max(1, len(settings.OCR_DPI_STEPS))),
    )
    if not decision.accepted:
        return FastRead(labelled=True)
    bundle = RecognitionBundle(
        "", attempts, candidates, document_type.code, document_type.confidence,
        stopped_early=True, stop_reason="fast_serial",
    )
    return FastRead(True, decision.value, bundle, text)
