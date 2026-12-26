"""Locate physical symbols, keeping page coordinates for PDF redaction."""
import math

import numpy as np
import pymupdf as fitz
import zxingcpp
from PIL import Image, ImageOps


def _linear_regions(image):
    # Repeated horizontal transitions at the same x on separated rows
    # distinguish thin vertical bars from ordinary printed text.
    width, height = image.size
    if width <= 160 or height < 25:
        return
    reduced = image.convert("L").resize((width, height // 5), Image.Resampling.BOX)
    edges = np.diff(np.asarray(reduced, dtype=np.int16), axis=1)
    repeated = ((edges[:-3] > 15) & (edges[3:] > 15)) | (
        (edges[:-3] < -15) & (edges[3:] < -15)
    )
    counts = np.cumsum(repeated, axis=1, dtype=np.int32)
    scores = counts[:, 160:] - counts[:, :-160]
    for _ in range(6):
        row, x = np.unravel_index(scores.argmax(), scores.shape)
        if scores[row, x] < 60:
            break
        y = int(row) * 5
        x = int(x)
        yield max(0, x - 55), max(0, y - 20), min(width, x + 215), min(height, y + 45)
        scores[max(0, row - 10):row + 11, max(0, x - 180):x + 181] = 0


def _decode_crop(crop):
    for channel in crop.split():
        enlarged = ImageOps.autocontrast(channel).resize(
            (crop.width * 4, crop.height * 4), Image.Resampling.BICUBIC
        )
        for variant in (enlarged, enlarged.point(lambda v: 255 if v > 140 else 0)):
            hits = zxingcpp.read_barcodes(variant)
            # A single physical symbol can yield contradictory one-row reads.
            reliable = [hit for hit in hits if _bounds(hit).height >= 3]
            if reliable:
                return reliable
    return []


def _bounds(hit, left=0, top=0, scale=1):
    pos = hit.position
    points = [pos.top_left, pos.top_right, pos.bottom_left, pos.bottom_right]
    xs = [left + p.x / scale for p in points]
    ys = [top + p.y / scale for p in points]
    return fitz.Rect(min(xs), min(ys), max(xs) + 1, max(ys) + 1)


def _extend_bars(gray, rect):
    # A decoder often reports only the middle rows of a faded linear code.
    x0, y0, x1, y1 = rect.irect
    if x1 - x0 < 24 or x1 - x0 < 2 * (y1 - y0):
        return rect
    start = max(0, y0 - 90)
    rows = gray[start:y1 + 90, x0:x1].astype(np.int16)
    transitions = (np.abs(np.diff(rows, axis=1)) > 12).sum(axis=1)
    if not transitions.size:
        return rect
    threshold = max(12, transitions.max() * 0.45)
    while y0 > start and transitions[y0 - start - 1] >= threshold:
        y0 -= 1
    while y1 - start < len(transitions) and transitions[y1 - start] >= threshold:
        y1 += 1
    return fitz.Rect(x0, y0, x1, y1)


def _divider(page, gray, rect, value):
    text = page.get_text().strip()
    if text and text != value.strip():
        return False
    # Allow a human-readable caption immediately below a standalone symbol.
    outside = gray < 215
    x0, y0, x1, y1 = rect.irect
    outside[max(0, y0 - 5):y1 + 30, max(0, x0 - 10):x1 + 10] = False
    return not np.count_nonzero(outside)


def _scanner_sheet(gray, rect):
    # Ignore border shadows and marginal punch holes only for repeated dividers.
    height, width = gray.shape
    outside = gray < 125
    x0, y0, x1, y1 = rect.irect
    # Scanners sometimes leave a thin white streak through the bars.
    # Include aligned bars above that gap for sheet classification only.
    if rect.width > 2 * rect.height:
        start = max(0, y0 - 90)
        strip = outside[start:y0, x0:x1]
        transitions = np.count_nonzero(strip[:, 1:] != strip[:, :-1], axis=1)
        while y0 > start and transitions[max(0, y0 - start - 6):y0 - start].max() >= 30:
            y0 -= 1
    outside[max(0, y0 - 6):y1 + 40, max(0, x0 - 8):x1 + 8] = False
    interior = outside[height // 25:-height // 25, width // 10:-width // 10]
    return bool(interior.size and interior.mean() < 0.0007 and interior.sum(axis=1).max() < width * .04)


def _confirmed_databar(image, hit, area):
    # Table rulings can produce spurious DataBar results in a single pass.
    if hit.format != zxingcpp.BarcodeFormat.DataBar:
        return True
    box = (area + (-12, -12, 12, 12)) & fitz.Rect(0, 0, *image.size)
    crop = image.crop(tuple(box.irect))
    resized = crop.resize((round(crop.width * 1.3), round(crop.height * 1.3)))
    return any(other.bytes == hit.bytes for other in zxingcpp.read_barcodes(resized, formats=hit.format))


def _retry_qr(image, hit, area):
    box = (area + (-18, -18, 18, 18)) & fitz.Rect(0, 0, *image.size)
    crop = image.crop(tuple(box.irect)).convert("L")
    for threshold in (140, 110, 170):
        binary = crop.point(lambda v: 255 if v > threshold else 0)
        for result in zxingcpp.read_barcodes(binary, formats=hit.format):
            return result
    return None


def _looks_like_qr(image, area):
    # A grid of table cells can fool the decoder's finder-pattern search.
    if not 0.80 * area.height <= area.width <= 1.25 * area.height or area.is_empty:
        return False
    gray = np.asarray(image.crop(tuple(area.irect)).convert("L"))
    dark = gray < 150
    return bool(.23 < dark.mean() < .77 and
                (dark[:, 1:] != dark[:, :-1]).mean() > .045 and
                (dark[1:] != dark[:-1]).mean() > .045)


def _separate_receipts(symbols, gray, scale, page_rect):
    """Split only where a blank band separates adjacent receipt bodies."""
    cuts = [page_rect.y0]
    for previous, following in zip(symbols, symbols[1:]):
        start = math.ceil(previous["rect"][3] * scale)
        stop = math.floor(following["rect"][1] * scale)
        if stop - start < 20:
            return
        blank = (gray[start:stop] >= 225).all(axis=1)
        transitions = np.diff(np.pad(blank.astype(np.int8), 1))
        gaps = [(end - begin, begin + end) for begin, end in zip(
            np.flatnonzero(transitions == 1), np.flatnonzero(transitions == -1)
        ) if end - begin >= 10 and not blank[end:].all()]
        if not gaps:
            return
        _, midpoint = max(gaps)
        cuts.append(float((start + midpoint / 2) / scale))
    cuts.append(page_rect.y1)
    for symbol, top, bottom in zip(symbols, cuts, cuts[1:]):
        symbol["receipt"] = [page_rect.x0, top, page_rect.x1, bottom]


def locate_symbols(page, max_pixels):
    scale = min(2.0, math.sqrt(max_pixels / max(1, page.rect.get_area())))
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), colorspace=fitz.csRGB, alpha=False)
    image = Image.frombytes("RGB", (pix.width, pix.height), pix.samples)
    hits = []
    for hit in zxingcpp.read_barcodes(image, return_errors=True):
        area = _bounds(hit)
        if not hit.valid:
            if hit.format != zxingcpp.BarcodeFormat.QRCode or "Checksum" not in str(hit.error):
                continue
            if not _looks_like_qr(image, area):
                continue
            recovered = _retry_qr(image, hit, area)
            if recovered:
                hit = recovered
            else:
                # Require the same QR location at an independent render scale.
                clip = (area + (-15, -15, 15, 15)) * fitz.Matrix(1 / scale, 1 / scale)
                detail = page.get_pixmap(matrix=fitz.Matrix(scale * 1.5, scale * 1.5),
                                         clip=clip, colorspace=fitz.csGRAY)
                variants = zxingcpp.read_barcodes(
                    Image.frombytes("L", (detail.width, detail.height), detail.samples),
                    formats=hit.format, return_errors=True,
                )
                if not any(v.valid or "Checksum" in str(v.error) for v in variants):
                    continue
                hit = next((v for v in variants if v.valid), hit)
        if _confirmed_databar(image, hit, area) and not any(area.intersects(other) for _, other in hits):
            hits.append((hit, area))
    for region in _linear_regions(image):
        if any(rect.intersects(fitz.Rect(region)) for _, rect in hits):
            continue
        recovered = _decode_crop(image.crop(region))
        factor = 4
        if not recovered:
            # Re-render the source region to recover narrow bars lost at 144 DPI.
            clip = fitz.Rect(region) * fitz.Matrix(1 / scale, 1 / scale)
            detail = page.get_pixmap(matrix=fitz.Matrix(scale * 2, scale * 2), clip=clip,
                                     colorspace=fitz.csGRAY, alpha=False)
            recovered = zxingcpp.read_barcodes(Image.frombytes("L", (detail.width, detail.height), detail.samples))
            factor = 2
        for hit in recovered:
            rect = _bounds(hit, region[0], region[1], factor)
            if _confirmed_databar(image, hit, rect) and not any(rect.intersects(other) for _, other in hits):
                hits.append((hit, rect))
    if not hits:
        return []
    gray = np.asarray(image.convert("L"))
    symbols = []
    for hit, rect in hits:
        rect = _extend_bars(gray, rect)
        value = hit.text if hit.valid else ""
        divider = hit.valid and len(hits) == 1 and _divider(page, gray, rect, value)
        area = (rect + (-2, -2, 2, 2)) * fitz.Matrix(1 / scale, 1 / scale)
        symbols.append({
            "value": value, "format": str(hit.format), "divider": divider,
            "unreadable": not hit.valid,
            "header_qr": hit.format == zxingcpp.BarcodeFormat.QRCode and area.y1 < page.rect.height * .45,
            "sheet_candidate": bool(value and len(hits) == 1 and not page.get_text().strip()
                                    and _scanner_sheet(gray, rect)),
            "rect": list(area & page.rect),
        })
    symbols.sort(key=lambda symbol: (symbol["rect"][1], symbol["rect"][0]))
    if len(symbols) > 1:
        _separate_receipts(symbols, gray, scale, page.rect)
    return symbols


def redact_symbols(page, symbols, position=0):
    if not symbols:
        return
    if any(page.annots(types=[fitz.PDF_ANNOT_REDACT])):
        raise ValueError("Source page contains pending redactions")
    areas = [fitz.Rect(symbol["rect"]) for symbol in symbols]
    receipt = symbols[position].get("receipt")
    if receipt:
        bounds = page.rect
        areas.extend([
            fitz.Rect(bounds.x0, bounds.y0, bounds.x1, receipt[1]),
            fitz.Rect(bounds.x0, receipt[3], bounds.x1, bounds.y1),
        ])
    for area in areas:
        if not area.is_empty:
            page.add_redact_annot(area * page.derotation_matrix, fill=(1, 1, 1))
    page.apply_redactions(images=fitz.PDF_REDACT_IMAGE_PIXELS, graphics=fitz.PDF_REDACT_LINE_ART_REMOVE_IF_COVERED)
