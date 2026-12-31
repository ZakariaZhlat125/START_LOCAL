"""Locate paired label/value crops on two scanned A4 invoice layouts."""
import numpy as np
import pymupdf as fitz
from PIL import Image, ImageFilter, ImageOps


def _render(page, dpi, rect, max_pixels, color=False):
    clip = fitz.Rect(rect) & page.rect
    if clip.is_empty or clip.get_area() * (dpi / 72) ** 2 > max_pixels:
        return None
    pix = page.get_pixmap(dpi=dpi, clip=clip, colorspace=fitz.csRGB if color else fitz.csGRAY)
    return Image.frombytes("RGB" if color else "L", (pix.width, pix.height), pix.samples)


def boxed_number(page, dpi, max_pixels):
    """Find the first boxed row from its blank left section and right-hand rule."""
    header = _render(page, dpi, (310, 115, 575, 205), max_pixels)
    if header is None:
        return None
    dark = np.asarray(header) < 150
    width = header.width
    rows = np.flatnonzero(dark[:, :width // 5].mean(axis=1) > .55)
    if not len(rows):
        return None
    bands = np.split(rows, np.flatnonzero(np.diff(rows) > 2) + 1)
    for upper, lower in zip(bands, bands[1:]):
        if .13 * dpi < lower[0] - upper[-1] < .23 * dpi:
            top, bottom = int(upper[-1]) + 2, int(lower[0]) - 1
            break
    else:
        return None
    rules = np.flatnonzero(dark[top:bottom].mean(axis=0) > .90)
    rules = rules[(rules > .40 * width) & (rules < .61 * width)]
    if not len(rules) or rules[-1] - rules[0] > .025 * dpi:
        return None
    right = int(rules[-1])
    cell = header.crop((0, top + 3, right - 1, bottom - 3))
    if (np.asarray(cell)[:, :5] < 150).mean() > .1:
        return None  # The left edge could cut through a digit.
    # Close small scanning gaps, then thin the bold strokes and residual rule.
    cell = ImageOps.expand(cell, 20, 255).filter(ImageFilter.MinFilter(3))
    cell = cell.filter(ImageFilter.MaxFilter(3)).filter(ImageFilter.MaxFilter(3))
    label = header.crop((right + 4, top - 4, right + int(1.23 * dpi), bottom + 4))
    pixels = np.array(label)
    pixels[:, (pixels < 170).mean(axis=0) > .9] = 255
    return ImageOps.expand(Image.fromarray(pixels), 12, 255), cell


def faint_serial(page, dpi, max_pixels):
    """Use the red channel to recover faint blue ink beside Invoice Serial."""
    cell = _render(page, dpi, (414, 94, 479, 106), max_pixels, color=True)
    if cell is None:
        return None
    red, _, blue = np.asarray(cell, dtype=np.int16).transpose(2, 0, 1)
    ink = blue - red > 12
    if not .025 < ink.mean() < .35 or np.percentile(red, 1) < 110:
        return None
    if ink[:, [0, -1]].any() or ink[[0, -1], :].any():
        return None
    label = _render(page, dpi, (488, 92, 558, 108), max_pixels)
    if label is None:
        return None
    gray = ImageOps.autocontrast(cell.getchannel("R"), cutoff=2)
    return label, ImageOps.expand(gray.filter(ImageFilter.GaussianBlur(1)), 20, 255)
