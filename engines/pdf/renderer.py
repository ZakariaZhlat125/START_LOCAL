from __future__ import annotations

import io
import math

import pymupdf as fitz
from PIL import Image, ImageOps


def _embedded_full_page_image(page: fitz.Page) -> Image.Image | None:
    """Return the original scan when it is a single, axis-aligned full-page image.

    Many archive PDFs are raster scans wrapped in a PDF page. Extracting that
    image avoids an unnecessary PDF rasterization pass and preserves the scan's
    native detail. Complex/vector/multi-image pages safely fall back to render.
    """
    try:
        images = page.get_images(full=True)
        if len(images) != 1:
            return None
        xref = int(images[0][0])
        rects = page.get_image_rects(xref, transform=True)
        if len(rects) != 1:
            return None
        rect, transform = rects[0]
        page_rect = page.rect
        if page_rect.is_empty or rect.is_empty:
            return None
        coverage = rect.intersect(page_rect).get_area() / max(page_rect.get_area(), 1.0)
        if coverage < 0.985:
            return None
        if abs(transform.b) > 0.01 or abs(transform.c) > 0.01:
            return None
        if transform.a <= 0 or transform.d <= 0:
            return None
        extracted = page.parent.extract_image(xref)
        if not extracted or not extracted.get("image"):
            return None
        image = Image.open(io.BytesIO(extracted["image"]))
        image = ImageOps.exif_transpose(image)
        image.load()
        expected_ratio = page_rect.width / max(page_rect.height, 1.0)
        actual_ratio = image.width / max(image.height, 1)
        if abs(expected_ratio - actual_ratio) > max(0.025, expected_ratio * 0.025):
            return None
        return image.convert("RGB")
    except Exception:
        # PDF image dictionaries and transform details vary across producers.
        # A render fallback is preferable to failing a document job.
        return None


def _fit_image_to_dpi(image: Image.Image, page: fitz.Page, dpi: int, max_pixels: int) -> Image.Image:
    scale = max(0.25, dpi / 72.0)
    target_width = max(1, int(page.rect.width * scale))
    target_height = max(1, int(page.rect.height * scale))
    target_pixels = min(max(1, max_pixels), target_width * target_height)
    resize_scale = min(1.0, target_width / image.width, target_height / image.height)
    if image.width * image.height * resize_scale * resize_scale > target_pixels:
        resize_scale = min(resize_scale, math.sqrt(target_pixels / (image.width * image.height)))
    if resize_scale < 0.999:
        size = (max(1, int(image.width * resize_scale)), max(1, int(image.height * resize_scale)))
        image = image.resize(size, Image.Resampling.LANCZOS)
    return image


def render_page_image(page: fitz.Page, dpi: int, max_pixels: int, *, prefer_embedded: bool = True) -> Image.Image:
    """Return a bounded-size page image, using the scan image when safely possible."""
    if prefer_embedded:
        embedded = _embedded_full_page_image(page)
        if embedded is not None:
            return _fit_image_to_dpi(embedded, page, dpi, max_pixels)

    rect = page.rect
    requested_scale = dpi / 72.0
    requested_pixels = max(1.0, rect.width * requested_scale) * max(1.0, rect.height * requested_scale)
    scale = requested_scale
    if requested_pixels > max_pixels:
        scale *= math.sqrt(max_pixels / requested_pixels)
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False, colorspace=fitz.csRGB)
    mode = "RGB" if pix.n >= 3 else "L"
    return Image.frombytes(mode, (pix.width, pix.height), pix.samples)
