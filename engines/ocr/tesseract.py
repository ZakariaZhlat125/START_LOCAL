from __future__ import annotations

import logging
import os
import time
from dataclasses import dataclass
from typing import Any

import pytesseract
from django.conf import settings
from PIL import Image, ImageOps, ImageFilter
from pytesseract import Output

from engines.ocr import native
from engines.pdf.renderer import render_page_image

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class OCRAttempt:
    dpi: int
    psm: int
    text: str
    average_confidence: float | None
    elapsed_ms: int
    error: str = ""
    line_confidences: tuple[float, ...] = ()
    line_boxes: tuple[tuple[int, int, int, int], ...] = ()
    profile: str = "balanced"
    # Per-line OCR token confidence; candidate identifiers use their own word score.
    line_word_confidences: tuple[tuple[tuple[str, float | None], ...], ...] = ()
    # Transient original-image word geometry; not required by older caches.
    word_boxes: tuple[tuple[str, float | None, tuple[int, int, int, int]], ...] = ()


def configure_tesseract() -> None:
    """Configure the executable once per worker process."""
    # Optional CPU-thread cap for each Tesseract subprocess. Leave unset to
    # preserve Tesseract's native behavior; benchmark 1 or 2 on this host.
    omp_limit = os.getenv("TESSERACT_OMP_THREAD_LIMIT", "").strip()
    if omp_limit.isdecimal() and 1 <= int(omp_limit) <= 16:
        os.environ["OMP_THREAD_LIMIT"] = str(int(omp_limit))
    command = settings.TESSERACT_CMD
    if command:
        pytesseract.pytesseract.tesseract_cmd = command


def _rebuild_lines(data: dict[str, Any]) -> tuple[
    str,
    float | None,
    tuple[float, ...],
    tuple[tuple[int, int, int, int], ...],
    tuple[tuple[tuple[str, float | None], ...], ...],
]:
    grouped: dict[tuple[int, int, int], list[str]] = {}
    line_scores: dict[tuple[int, int, int], list[float]] = {}
    line_bounds: dict[tuple[int, int, int], list[tuple[int, int, int, int]]] = {}
    line_word_scores: dict[tuple[int, int, int], list[tuple[str, float | None]]] = {}
    confidences: list[float] = []
    count = len(data.get("text", []))
    for index in range(count):
        token = str(data["text"][index]).strip()
        if not token:
            continue
        key = (
            int(data.get("block_num", [0] * count)[index]),
            int(data.get("par_num", [0] * count)[index]),
            int(data.get("line_num", [0] * count)[index]),
        )
        grouped.setdefault(key, []).append(token)
        token_confidence: float | None = None
        try:
            left = int(data.get("left", [0] * count)[index])
            top = int(data.get("top", [0] * count)[index])
            width = int(data.get("width", [0] * count)[index])
            height = int(data.get("height", [0] * count)[index])
            line_bounds.setdefault(key, []).append((left, top, left + width, top + height))
        except (TypeError, ValueError, IndexError):
            pass
        try:
            confidence = float(data.get("conf", ["-1"] * count)[index])
            if confidence >= 0:
                token_confidence = confidence
                confidences.append(confidence)
                line_scores.setdefault(key, []).append(confidence)
        except (TypeError, ValueError, IndexError):
            token_confidence = None
        line_word_scores.setdefault(key, []).append((token, token_confidence))
    ordered_keys = sorted(grouped.items())
    text = "\n".join(" ".join(words) for _, words in ordered_keys)
    line_confidences = tuple(
        sum(line_scores.get(key, [])) / len(line_scores[key]) if line_scores.get(key) else 0.0
        for key, _ in ordered_keys
    )
    line_boxes = tuple(
        (
            min(box[0] for box in line_bounds[key]),
            min(box[1] for box in line_bounds[key]),
            max(box[2] for box in line_bounds[key]),
            max(box[3] for box in line_bounds[key]),
        ) if line_bounds.get(key) else (0, 0, 0, 0)
        for key, _ in ordered_keys
    )
    line_word_confidences = tuple(
        tuple(line_word_scores.get(key, []))
        for key, _ in ordered_keys
    )
    average = sum(confidences) / len(confidences) if confidences else None
    return text, average, line_confidences, line_boxes, line_word_confidences


def prepare_ocr_image(image: Image.Image, profile: str = "balanced") -> Image.Image:
    """Low-cost image normalization tuned for scanned invoices and ledgers."""
    gray = ImageOps.grayscale(image)
    gray = ImageOps.autocontrast(gray, cutoff=1)
    if profile in {"sharp", "invoice_roi_header", "invoice_label_en"}:
        return gray.filter(ImageFilter.UnsharpMask(radius=1.1, percent=125, threshold=3))
    if profile == "clean":
        # A mild contrast stretch avoids destructive hard-binarization on faint
        # blue/gray scans, handwritten stamps and thin Arabic glyphs.
        return ImageOps.autocontrast(gray, cutoff=0.5)
    return gray


def _word_boxes(data):
    result = []
    for i, raw in enumerate(data.get("text", [])):
        token = str(raw).strip()
        if not token:
            continue
        try:
            x, y, w, h = (int(data[key][i]) for key in ("left", "top", "width", "height"))
            score = float(data["conf"][i])
            if min(x, y) >= 0 and min(w, h) > 0:
                result.append((token, score if 0 <= score <= 100 else None, (x, y, x+w, y+h)))
        except (ValueError, TypeError, IndexError, KeyError):
            continue
    return tuple(result)


def recognize_image(image: Image.Image, dpi: int, psm: int, profile: str = "balanced") -> OCRAttempt:
    """Run Tesseract; the image is reused across different segmentation modes."""
    configure_tesseract()
    started = time.perf_counter()
    try:
        prepared = prepare_ocr_image(image, profile=profile)
        languages=settings.OCR_LANGUAGES
        preferred={"invoice_label_en":"eng","invoice_label_ar":"ara","invoice_roi_focus":"eng","invoice_short_probe":"eng","invoice_cell":"eng","invoice_short_gray":"eng"}.get(profile)
        if preferred and preferred in languages.split("+"):
            languages=preferred
        config = f"--oem 1 --psm {psm} -c preserve_interword_spaces=1"
        if profile == "note_number":
            languages = "eng"
            config += " -c tessedit_char_whitelist=0123456789"
        data = None
        if native.is_enabled():
            try:
                data = native.image_to_data(
                    prepared, languages, psm, digits_only=profile == "note_number",
                    timeout=settings.OCR_TIMEOUT_SECONDS,
                )
            except native.NativeOCRError as exc:
                logger.warning("Tesseract library failed; using the executable: %s", exc)
        if data is None:
            data = pytesseract.image_to_data(
                prepared,
                lang=languages,
                config=config,
                output_type=Output.DICT,
                timeout=settings.OCR_TIMEOUT_SECONDS,
            )
        text, average, line_confidences, line_boxes, line_word_confidences = _rebuild_lines(data)
        return OCRAttempt(
            dpi=dpi,
            psm=psm,
            text=text,
            average_confidence=average,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            line_confidences=line_confidences,
            line_boxes=line_boxes,
            profile=profile,
            line_word_confidences=line_word_confidences,
            word_boxes=_word_boxes(data),
        )
    except Exception as exc:  # A recognition failure must not destroy a valid split.
        return OCRAttempt(
            dpi=dpi,
            psm=psm,
            text="",
            average_confidence=None,
            elapsed_ms=int((time.perf_counter() - started) * 1000),
            error=f"{type(exc).__name__}: {str(exc)[:450]}",
            profile=profile,
        )


def recognize_page(page, dpi: int, psm: int) -> OCRAttempt:
    """Compatibility helper for one-off OCR operations."""
    try:
        image = render_page_image(page, dpi=dpi, max_pixels=settings.OCR_MAX_PIXELS)
    except Exception as exc:
        return OCRAttempt(dpi, psm, "", None, 0, f"RenderError: {type(exc).__name__}: {str(exc)[:450]}")
    return recognize_image(image, dpi, psm)
