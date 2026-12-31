from __future__ import annotations

import atexit
import logging
import multiprocessing
import os
import unicodedata
from concurrent.futures import ProcessPoolExecutor
from contextlib import closing
from typing import Callable

import numpy as np
import pymupdf as fitz
import zxingcpp
from PIL import Image, ImageFilter

from apps.ingestion.constants import ANY_BARCODE_MODE
from engines.barcode.decoder import read_barcodes
from engines.barcode.invoices import locate_symbols
from engines.pdf.renderer import render_page_image
from engines.resource_policy import LIMITS

logger = logging.getLogger(__name__)

# These globals are initialized inside each spawned process. A worker opens
# its own PyMuPDF document; PyMuPDF Document/Page objects are never shared
# between threads or serialized between processes.
_WORKER_DOCUMENT: fitz.Document | None = None
_WORKER_DPI = 120
_WORKER_RETRY_DPI = 190
_WORKER_FINAL_DPI = 260
_WORKER_MAX_PIXELS = 9_000_000
_WORKER_TARGET = ""
_WORKER_DECODED_PAGES: frozenset[int] = frozenset()
_WORKER_CLEANUP_REGISTERED = False
_DOUBT_CHECK_DPI = 120


def normalize_barcode_value(value: str | None) -> str:
    """Normalize Unicode/Arabic/Persian digits without losing leading zeroes."""
    text = unicodedata.normalize("NFKC", value or "")
    output = []
    for char in text:
        if char.isspace() or char in "\u200b\u200c\u200d\ufeff":
            continue
        try:
            output.append(str(unicodedata.digit(char)))
        except (TypeError, ValueError):
            output.append(char)
    return "".join(output).strip()


def _edge_artifact_crop(binary: np.ndarray) -> tuple[np.ndarray, tuple[int, int, int, int]]:
    """Ignore only dense, continuous strips attached to the physical page edge.

    Never erase disconnected text or crop more than 7% per edge. The source
    and decoder image stay untouched; this is exclusively a verifier metric.
    """
    height, width = binary.shape
    def edge_run(values, limit):
        count = 0
        for value in values:
            if value < 0.80:
                break
            count += 1
        return count if 2 <= count <= limit else 0
    rows, cols = binary.mean(axis=1), binary.mean(axis=0)
    top = edge_run(rows, int(height * .07))
    bottom = edge_run(rows[::-1], int(height * .07))
    left = edge_run(cols, int(width * .07))
    right = edge_run(cols[::-1], int(width * .07))
    return binary[top:height-bottom, left:width-right], (top, bottom, left, right)


def _sparse_page_metrics(image: Image.Image) -> dict[str, float | int | bool]:
    """Measure the blank-page/compact-linear-barcode signature over the *whole* page.

    The previous implementation examined only the upper 60% of the page. That
    missed a divider when the barcode sat lower on the sheet. This metric is a
    verifier, not a decoder: it never accepts a barcode by visual shape alone.
    """
    gray = image.copy() if image.mode == "L" else image.convert("L")
    try:
        gray.thumbnail((420, 620), Image.Resampling.BILINEAR)
        array = np.asarray(gray, dtype=np.uint8)
        binary = array < 135
        raw_dark_ratio = float(binary.mean())
        raw_shape = binary.shape
        # Preserve legacy decisions on already sparse pages. Edge normalization
        # is only a rescue for an otherwise overly dark page.
        edges = (0, 0, 0, 0)
        if raw_dark_ratio > .055:
            binary, edges = _edge_artifact_crop(binary)
        dark_ratio = float(binary.mean())
        transitions = np.count_nonzero(binary[:, 1:] != binary[:, :-1], axis=1)
        dark_per_row = binary.sum(axis=1)
        width, height = binary.shape[1], binary.shape[0]
        rows = (
            (transitions >= max(18, int(width * 0.045)))
            & (dark_per_row >= width * 0.012)
            & (dark_per_row <= width * 0.60)
        )
        # Bars repeat the same columns on every row; text and table lines do not.
        above, below = binary[:-3], binary[3:]
        alike = (above & below).sum(axis=1) / np.maximum((above | below).sum(axis=1), 1)
        alike = np.where(rows[:-3] & rows[3:], alike, 0.0)
        continuity = float(np.convolve(alike, np.ones(12) / 12, "valid").max()) if len(alike) >= 12 else 0.0
        best_run = run = 0
        for present in rows:  # inspect every vertical band, including the bottom
            run = run + 1 if present else 0
            best_run = max(best_run, run)
        sparse = (
            0.0015 <= dark_ratio <= 0.055
            and best_run >= max(20, int(height * 0.035))
        )
        return {
            "dark_ratio": round(dark_ratio, 5),
            "raw_dark_ratio": round(raw_dark_ratio, 5),
            "edge_artifact_crop": list(edges),
            "raw_thumbnail_shape": list(raw_shape),
            "longest_linear_band_rows": int(best_run),
            "thumbnail_height": int(height),
            "bar_continuity": round(continuity, 3),
            "sparse_linear_signature": bool(sparse),
        }
    finally:
        gray.close()


_MATRIX_TOKENS = ("QRCODE", "DATAMATRIX", "AZTEC", "PDF417", "MAXICODE")


def _without_matrix_symbols(gray: Image.Image, results) -> Image.Image:
    """Blank decoded QR-like symbols, whose modules resemble a linear barcode.

    A linear reading is never blanked, however wrong its value may be: it could
    be a damaged separator, which must keep its precise rescan.
    """
    boxes = [_barcode_position_summary(result) for result in results
             if any(token in _format_key(result) for token in _MATRIX_TOKENS)]
    boxes = [box for box in boxes if box]
    if not boxes:
        return gray
    cleaned = gray.copy()
    for box in boxes:
        margin = 0.06 * max(box["right"] - box["left"], box["bottom"] - box["top"])
        cleaned.paste(255, (max(0, int(box["left"] - margin)), max(0, int(box["top"] - margin)),
                            min(gray.width, int(box["right"] + margin) + 1),
                            min(gray.height, int(box["bottom"] + margin) + 1)))
    return cleaned


# Measured on real scans: clean separators 0.94+, badly faded ones 0.62, other
# pages at most 0.50. A page wrongly doubted only costs one more scan.
_MIN_BAR_CONTINUITY = 0.45


def _could_be_separator(page, dpi: int, max_pixels: int) -> bool:
    """Cheap test, with wide margins, for whether a page deserves a precise rescan.

    The verifier accepts only pages with the sparse signature. A page far outside
    it cannot become a separator however well its barcode is decoded.
    """
    image = render_page_image(page, dpi=dpi, max_pixels=max_pixels, gray=True)
    try:
        symbols = read_barcodes(np.asarray(image, dtype=np.uint8), **_QR_ONLY)
        metrics = _sparse_page_metrics(_without_matrix_symbols(image, symbols))
    finally:
        image.close()
    return (metrics["dark_ratio"] <= 0.055 * 2
            and metrics["bar_continuity"] >= _MIN_BAR_CONTINUITY
            and metrics["longest_linear_band_rows"] >= max(20, int(metrics["thumbnail_height"] * 0.035)) * 0.5)


def looks_like_sparse_linear_barcode(image: Image.Image) -> bool:
    """Cheap retry heuristic; the final separator decision uses decoded metadata too."""
    return bool(_sparse_page_metrics(image)["sparse_linear_signature"])


def _format_key(result) -> str:
    fmt = getattr(result, "format", None)
    name = getattr(fmt, "name", None)
    value = str(name or fmt or "").upper()
    return "".join(ch for ch in value if ch.isalnum())


def _barcode_position_summary(result) -> dict[str, float] | None:
    position = getattr(result, "position", None)
    if position is None:
        return None
    points = []
    for name in ("top_left", "top_right", "bottom_left", "bottom_right"):
        point = getattr(position, name, None)
        if point is not None:
            try:
                points.append((float(point.x), float(point.y)))
            except (AttributeError, TypeError, ValueError):
                continue
    if len(points) != 4:
        return None
    xs = [point[0] for point in points]
    ys = [point[1] for point in points]
    width = max(xs) - min(xs)
    height = max(ys) - min(ys)
    return {
        "left": round(min(xs), 1),
        "top": round(min(ys), 1),
        "right": round(max(xs), 1),
        "bottom": round(max(ys), 1),
        "aspect_ratio": round(width / height, 3) if height > 0 else 0.0,
    }


_QR_ONLY = {"formats": zxingcpp.BarcodeFormat.QRCode}


def _decode_worn_print(gray: Image.Image, **options) -> list:
    """Second reading for a separator whose worn ink left white specks in its bars.

    Only for pages that already look like a separator. Smoothing fills the
    specks; the value must still match exactly to be used as a separator.
    """
    smoothed = gray.filter(ImageFilter.GaussianBlur(1))
    try:
        return list(read_barcodes(np.asarray(smoothed, dtype=np.uint8), **options))
    finally:
        smoothed.close()


def _merge_symbol_fragments(hits: list[dict]) -> list[dict]:
    """Join readings of one worn linear symbol reported as stacked slices."""
    merged: list[dict] = []
    for hit in hits:
        box = hit["position"]
        for other in merged:
            seen = other["position"]
            if not box or not seen or hit["format"] != other["format"]:
                continue
            width = max(box["right"], seen["right"]) - min(box["left"], seen["left"])
            shared = min(box["right"], seen["right"]) - max(box["left"], seen["left"])
            gap = max(box["top"], seen["top"]) - min(box["bottom"], seen["bottom"])
            if width > 0 and shared >= width * 0.9 and gap <= width * 0.3:
                break
        else:
            merged.append(hit)
    return merged


def _target_hits(results, normalized_target: str) -> list[dict]:
    return [
        {"format": _format_key(result), "position": _barcode_position_summary(result)}
        for result in results
        if normalize_barcode_value(getattr(result, "text", "")) == normalized_target
    ]


def inspect_separator_page(
    page, target: str, dpi: int, max_pixels: int,
) -> tuple[bool, dict]:
    """Verify an exact barcode match is on a divider-like page, not an invoice QR.

    An exact value is necessary but no longer sufficient. We require a sparse
    page signature and reject 2-D symbologies (QR/DataMatrix/Aztec/PDF417) as
    divider markers. Known 1-D symbols such as Code128/Code39 are preferred.
    Unknown format metadata may pass only with the sparse signature and exactly
    one matching symbol. A false positive is kept as page content, not split.
    """
    normalized_target = normalize_barcode_value(target)
    image = render_page_image(page, dpi=dpi, max_pixels=max_pixels, gray=True)
    try:
        gray = image.convert("L")
        try:
            results = read_barcodes(np.asarray(gray, dtype=np.uint8))
            sparse = _sparse_page_metrics(gray)
            hits = _merge_symbol_fragments(_target_hits(results, normalized_target))
            if not hits and sparse["sparse_linear_signature"]:
                results = _decode_worn_print(gray)
                hits = _merge_symbol_fragments(_target_hits(results, normalized_target))
        finally:
            gray.close()
    finally:
        image.close()

    formats = [item["format"] for item in hits]
    linear_tokens = ("CODE128", "CODE39", "CODE93", "CODABAR", "EAN8", "EAN13", "ITF", "UPCA", "UPCE", "DATABAR", "MSI", "RSS14", "RSSEXPANDED")
    has_linear = any(any(token in fmt for token in linear_tokens) for fmt in formats)
    has_matrix = any(any(token in fmt for token in _MATRIX_TOKENS) for fmt in formats)
    unknown_format = any(not fmt or fmt == "UNKNOWN" for fmt in formats)

    if not hits:
        accepted, reason = False, "target_not_decoded_on_verification_pass"
    elif len(hits) != 1:
        accepted, reason = False, "multiple_target_symbols_on_page"
    elif not sparse["sparse_linear_signature"]:
        accepted, reason = False, "target_on_non_sparse_content_page"
    elif has_matrix and not has_linear:
        accepted, reason = False, "target_is_two_dimensional_symbol"
    elif any(sparse["edge_artifact_crop"]) and (not has_linear or has_matrix or len(results) != 1):
        accepted, reason = False, "edge_rescue_requires_single_known_linear_symbol"
    elif has_linear:
        accepted, reason = True, ("exact_linear_target_after_edge_artifact_removal"
                                  if any(sparse["edge_artifact_crop"])
                                  else "exact_one_dimensional_target_on_sparse_page")
    elif unknown_format:
        accepted, reason = True, "exact_target_sparse_page_unknown_symbology"
    else:
        accepted, reason = False, "unrecognized_target_symbology"

    return accepted, {
        "accepted_as_separator": accepted,
        "reason": reason,
        "target_match_count": len(hits),
        "target_formats": formats,
        "target_positions": [item["position"] for item in hits],
        **sparse,
    }


def scan_page_barcodes(page, dpi: int, max_pixels: int) -> tuple[list[str], bool]:
    """Decode a page once and report whether it merits a targeted high-DPI retry."""
    image = render_page_image(page, dpi=dpi, max_pixels=max_pixels, gray=True)
    try:
        gray = image.convert("L")
        try:
            array = np.asarray(gray, dtype=np.uint8)
            results = read_barcodes(array)
            # Judge what the decoded QR codes do not explain: an invoice with a
            # QR code is not an unread separator and needs no precise rescan.
            metrics = _sparse_page_metrics(_without_matrix_symbols(gray, results))
            # A page that gave no code at all stays in doubt even without bars:
            # it may carry a faint QR code.
            sparse = bool(metrics["sparse_linear_signature"])
            has_bars = metrics["bar_continuity"] >= _MIN_BAR_CONTINUITY
            retry_candidate = sparse and (has_bars or not results)
            if not results and sparse:
                # Without bars only a QR code is left to find, which is far cheaper.
                results = _decode_worn_print(gray, **({} if has_bars else _QR_ONLY))
            values: list[str] = []
            for result in results:
                value = normalize_barcode_value(getattr(result, "text", ""))
                if value and value not in values:
                    values.append(value)
        finally:
            gray.close()
        return values, retry_candidate
    finally:
        image.close()


def read_page_barcodes(page, dpi: int, max_pixels: int) -> list[str]:
    values, _ = scan_page_barcodes(page, dpi=dpi, max_pixels=max_pixels)
    return values


def _decode_checked(page, dpi, max_pixels):
    try:
        return scan_page_barcodes(page, dpi=dpi, max_pixels=max_pixels)
    except Exception as exc:
        # Never convert an unreadable page into an empty barcode result.
        page_no = getattr(page, "number", None)
        raise RuntimeError(
            f"BARCODE_DECODE_FAILED page={page_no + 1 if isinstance(page_no, int) else 'unknown'} dpi={dpi}: {exc}"
        ) from exc


def _scan_index(document, page_index, target, dpi, retry_dpi, final_dpi, max_pixels, decoded_pages=frozenset()):
    try:
        page = document.load_page(page_index)
        if target == ANY_BARCODE_MODE:
            return locate_symbols(page, max_pixels)
        if page_index in decoded_pages and not _could_be_separator(page, _DOUBT_CHECK_DPI, max_pixels):
            return []
        return _scan_page_with_retry(page, target, dpi, retry_dpi, final_dpi, max_pixels)
    except Exception as exc:
        raise RuntimeError(f"BARCODE_PAGE_FAILED page={page_index + 1}: {exc}") from exc


def _verify_index(document, page_index, target, dpi, max_pixels):
    try:
        page = document.load_page(page_index)
        accepted, detail = inspect_separator_page(page, target, dpi, max_pixels)
        # Thin scanner streaks can interrupt the bars at high resolution.
        # Recheck the whole sparse sheet, still requiring an exact linear code.
        if (not accepted and dpi > 120 and detail["reason"] == "target_not_decoded_on_verification_pass"
                and detail["sparse_linear_signature"] and detail["bar_continuity"] >= .9):
            recovered, retry = inspect_separator_page(page, target, 110, max_pixels)
            if recovered and retry["reason"] == "exact_one_dimensional_target_on_sparse_page":
                return True, {**retry, "retry_dpi": 110}
        return accepted, detail
    except Exception as exc:
        raise RuntimeError(f"BARCODE_VERIFY_FAILED page={page_index + 1} dpi={dpi}: {exc}") from exc


def _scan_page_with_retry(
    page, target: str, dpi: int, retry_dpi: int, final_dpi: int, max_pixels: int,
) -> list[str]:
    values, retry_candidate = _decode_checked(page, dpi, max_pixels)
    # Try progressively higher resolutions only on sparse barcode-like pages.
    # A wrong decoded value is not accepted as confirmation of the separator.
    if target not in values and retry_candidate and retry_dpi > dpi:
        retry_values, retry_candidate_2 = _decode_checked(page, retry_dpi, max_pixels)
        values = list(dict.fromkeys([*values, *retry_values]))
        # Avoid rendering every barcode-bearing content page at 260 DPI.
        # Escalate to the final pass only if the medium-resolution image still
        # has the sparse separator-like signature, or the first pass suggested
        # one but the medium pass failed to decode anything.
        needs_final_pass = retry_candidate_2 or (retry_candidate and not retry_values)
        if target not in values and needs_final_pass and final_dpi > retry_dpi:
            final_values, _ = _decode_checked(page, final_dpi, max_pixels)
            values = list(dict.fromkeys([*values, *final_values]))
    return values


def _scan_sequential(
    source_document,
    total_pages: int,
    target: str,
    dpi: int,
    retry_dpi: int,
    final_dpi: int,
    max_pixels: int,
    progress: Callable[[int, int], None] | None,
    page_indexes=None,
    page_result=None,
    decoded_pages=frozenset(),
) -> dict[int, list[str] | list[dict]]:
    if source_document.page_count != total_pages:
        raise ValueError(
            f"PDF page count changed during scan: expected {total_pages}, "
            f"found {source_document.page_count}."
        )

    detected: dict[int, list[str] | list[dict]] = {}
    indexes = range(total_pages) if page_indexes is None else page_indexes
    for done, page_index in enumerate(indexes, 1):
        detected[page_index] = _scan_index(
            source_document, page_index, target, dpi, retry_dpi, final_dpi, max_pixels, decoded_pages
        )
        if page_result is not None:
            page_result(page_index, detected[page_index])
        if progress is not None:
            progress(done, len(indexes))
    return detected


def _init_barcode_scan_worker(
    pdf_path: str,
    dpi: int,
    retry_dpi: int,
    final_dpi: int,
    max_pixels: int,
    target: str,
    expected_pages: int,
    decoded_pages: frozenset[int] = frozenset(),
) -> None:
    """Open one independent read-only PDF handle per spawned worker."""
    global _WORKER_DOCUMENT, _WORKER_DPI, _WORKER_RETRY_DPI, _WORKER_FINAL_DPI
    global _WORKER_MAX_PIXELS, _WORKER_TARGET, _WORKER_DECODED_PAGES

    if _WORKER_DOCUMENT is not None:
        _WORKER_DOCUMENT.close()
    _WORKER_DOCUMENT = fitz.open(pdf_path)
    if _WORKER_DOCUMENT.needs_pass:
        _WORKER_DOCUMENT.close()
        _WORKER_DOCUMENT = None
        raise ValueError("Password-protected PDFs cannot be barcode-scanned.")
    actual_pages = _WORKER_DOCUMENT.page_count
    if actual_pages != expected_pages:
        _WORKER_DOCUMENT.close()
        _WORKER_DOCUMENT = None
        raise ValueError(
            f"PDF page count changed in barcode worker: expected {expected_pages}, "
            f"found {actual_pages}."
        )

    global _WORKER_CLEANUP_REGISTERED
    if not _WORKER_CLEANUP_REGISTERED:
        atexit.register(_close_barcode_scan_worker)
        _WORKER_CLEANUP_REGISTERED = True

    _WORKER_DPI = dpi
    _WORKER_RETRY_DPI = retry_dpi
    _WORKER_FINAL_DPI = final_dpi
    _WORKER_MAX_PIXELS = max_pixels
    _WORKER_TARGET = target
    _WORKER_DECODED_PAGES = decoded_pages


def _close_barcode_scan_worker() -> None:
    global _WORKER_DOCUMENT
    if _WORKER_DOCUMENT is not None:
        try:
            _WORKER_DOCUMENT.close()
        finally:
            _WORKER_DOCUMENT = None


def _scan_worker_page(page_index: int) -> tuple[int, list[str] | list[dict]]:
    if _WORKER_DOCUMENT is None:
        raise RuntimeError("Barcode worker PDF was not initialized.")
    values = _scan_index(
        _WORKER_DOCUMENT, page_index,
        _WORKER_TARGET,
        _WORKER_DPI,
        _WORKER_RETRY_DPI,
        _WORKER_FINAL_DPI,
        _WORKER_MAX_PIXELS,
        _WORKER_DECODED_PAGES,
    )
    return page_index, values


def scan_pdf_barcode_pages(
    pdf_path: str | os.PathLike[str],
    total_pages: int,
    target: str,
    dpi: int,
    retry_dpi: int,
    max_pixels: int,
    *,
    final_dpi: int = 260,
    workers: int = 1,
    parallel_min_pages: int = 96,
    progress: Callable[[int, int], None] | None = None,
    source_document=None,
    page_indexes=None,
    page_result=None,
    decoded_pages=(),
) -> dict[int, list[str] | list[dict]]:
    """Scan every source page, using bounded spawned processes for large PDFs.

    Each process owns its PyMuPDF handle. Results are returned in source-page
    order. On a worker failure keep validated completed results and retry only
    the unreturned subset serially. Callback failures/cancellation propagate.
    A partial scan is never returned as a complete separator map.

    `decoded_pages` were already read by an earlier scan. Of those, only pages
    that could be a separator are read again; the others report no new values.
    """
    if total_pages < 1:
        return {}
    if not target:
        raise ValueError("A non-empty separator barcode is required.")

    indexes = list(range(total_pages)) if page_indexes is None else sorted(set(page_indexes))
    if any(not isinstance(i, int) or not 0 <= i < total_pages for i in indexes):
        raise ValueError("Invalid barcode scan subset")
    if not indexes:
        return {}
    decoded_pages = frozenset(decoded_pages)
    requested_workers = max(1, int(workers))
    cpu_limit = max(1, os.cpu_count() or 1)
    worker_count = min(requested_workers, cpu_limit, LIMITS["barcode"], len(indexes))
    minimum_pages = max(1, int(parallel_min_pages))

    # Small files avoid Windows process-spawn overhead. The current open
    # document is reused for the serial path so no second PDF handle is needed.
    if worker_count <= 1 or len(indexes) < minimum_pages:
        if source_document is not None:
            return _scan_sequential(
                source_document, total_pages, target, dpi, retry_dpi,
                final_dpi, max_pixels, progress, indexes, page_result, decoded_pages,
            )
        with fitz.open(str(pdf_path)) as document:
            return _scan_sequential(
                document, total_pages, target, dpi, retry_dpi,
                final_dpi, max_pixels, progress, indexes, page_result, decoded_pages,
            )

    detected: dict[int, list[str] | list[dict]] = {}
    # Only pool failures are handled inside this generator; callbacks run in
    # the caller, so a cancellation or checkpoint failure cannot trigger a retry.
    with closing(_parallel_results(
        pdf_path, total_pages, target, dpi, retry_dpi, final_dpi, max_pixels,
        indexes, worker_count, _scan_worker_page, "scan", decoded_pages,
    )) as results:
        for page_index, values in results:
            detected[page_index] = values
            if page_result is not None:
                page_result(page_index, values)
            if progress is not None:
                progress(len(detected), len(indexes))
    missing = [i for i in indexes if i not in detected]
    if missing:
        completed = len(detected)
        logger.warning("BARCODE_SCAN_FALLBACK completed=%s remaining=%s total=%s",
                       completed, len(missing), len(indexes))
        def serial_progress(done, total):
            if progress is not None:
                progress(completed + done, len(indexes))
        def serial(doc):
            return _scan_sequential(
                doc, total_pages, target, dpi, retry_dpi, final_dpi, max_pixels,
                serial_progress, missing, page_result, decoded_pages,
            )
        if source_document is not None:
            detected.update(serial(source_document))
        else:
            with fitz.open(str(pdf_path)) as document:
                detected.update(serial(document))
    if set(detected) != set(indexes):
        raise RuntimeError("Incomplete barcode scan map")
    return {i: detected[i] for i in indexes}


def _parallel_results(pdf_path, total_pages, target, dpi, retry_dpi, final_dpi,
                      max_pixels, indexes, workers, fn, operation, decoded_pages=frozenset()):
    done = 0
    try:
        with ProcessPoolExecutor(
            max_workers=workers, mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_barcode_scan_worker,
            initargs=(str(pdf_path), dpi, retry_dpi, final_dpi, max_pixels, target, total_pages, decoded_pages),
        ) as pool:
            with closing(_bounded_ordered_map(pool, fn, indexes, workers * (4 if operation == "scan" else 2))) as results:
                for row in results:
                    if done >= len(indexes) or row[0] != indexes[done]:
                        raise RuntimeError("Out-of-order or unexpected barcode page")
                    done += 1
                    yield row
    except Exception:
        next_page = indexes[done] + 1 if done < len(indexes) else None
        logger.exception("BARCODE_POOL_FAILED operation=%s completed=%s remaining=%s next_page=%s dpi=%s",
                         operation, done, len(indexes) - done, next_page, dpi)


def _bounded_ordered_map(pool, fn, indexes, window):
    from collections import deque
    iterator = iter(indexes)
    pending = deque()
    try:
        for _ in range(window):
            i = next(iterator, None)
            if i is None: break
            pending.append(pool.submit(fn, i))
        while pending:
            yield pending.popleft().result()
            i = next(iterator, None)
            if i is not None: pending.append(pool.submit(fn, i))
    finally:
        for future in pending: future.cancel()


def _verify_worker_page(page_index: int) -> tuple[int, bool, dict]:
    if _WORKER_DOCUMENT is None:
        raise RuntimeError("Barcode verification worker not initialized")
    accepted, detail = _verify_index(
        _WORKER_DOCUMENT, page_index, _WORKER_TARGET, _WORKER_DPI, _WORKER_MAX_PIXELS
    )
    return page_index, accepted, detail


def verify_pdf_separator_pages(pdf_path, total_pages, target, dpi, max_pixels, *,
                               page_indexes, workers=1, source_document=None, progress=None):
    """Same verifier and complete subset; resume only unreturned pages on pool failure."""
    indexes = sorted(set(page_indexes))
    if any(not isinstance(i, int) or not 0 <= i < total_pages for i in indexes):
        raise ValueError("Invalid verification subset")
    if not indexes:
        return {}, "none"
    count = min(max(1, int(workers)), os.cpu_count() or 1, LIMITS["barcode"], len(indexes))
    output = {}
    if count > 1 and len(indexes) >= 8:
        with closing(_parallel_results(
            pdf_path, total_pages, target, dpi, dpi, dpi, max_pixels,
            indexes, count, _verify_worker_page, "verify",
        )) as results:
            for i, accepted, detail in results:
                output[i] = (accepted, detail)
                if progress is not None:
                    progress(len(output), len(indexes))
    missing = [i for i in indexes if i not in output]
    completed = len(output)
    if missing:
        if completed:
            logger.warning("BARCODE_VERIFY_FALLBACK completed=%s remaining=%s total=%s",
                           completed, len(missing), len(indexes))
        def serial(doc):
            if doc.page_count != total_pages:
                raise ValueError("PDF page count changed")
            for i in missing:
                output[i] = _verify_index(doc, i, target, dpi, max_pixels)
                if progress is not None:
                    progress(len(output), len(indexes))
        if source_document is not None:
            serial(source_document)
        else:
            with fitz.open(str(pdf_path)) as doc:
                serial(doc)
    if set(output) != set(indexes):
        raise RuntimeError("Incomplete verification map")
    backend = "mixed" if completed and missing else ("process" if completed else "sequential")
    return {i: output[i] for i in indexes}, backend
