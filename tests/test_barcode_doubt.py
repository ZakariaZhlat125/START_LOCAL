from __future__ import annotations

import io
from unittest.mock import patch

import numpy as np
import pymupdf as fitz
import zxingcpp
from django.test import SimpleTestCase
from PIL import Image, ImageDraw, ImageFilter, ImageFont

from engines.barcode import reader

TARGET = "0000111222"
PIXELS = 9_000_000


def symbol(fmt, text, width, height):
    return Image.fromarray(np.asarray(zxingcpp.write_barcode(fmt, text, width, height))).convert("L").resize(
        (width, height), Image.Resampling.LANCZOS)


def page_with(*items, change=lambda image: image):
    """One scanned page (A4 at 150 DPI) carrying the given images."""
    sheet = Image.new("L", (1240, 1754), 255)
    for image, position in items:
        sheet.paste(image, position)
    buffer = io.BytesIO()
    change(sheet).save(buffer, "PNG")
    document = fitz.open()
    page = document.new_page(width=595, height=842)
    page.insert_image(page.rect, stream=buffer.getvalue())
    return document


def separator(**options):
    return page_with((symbol(zxingcpp.BarcodeFormat.Code128, TARGET, 640, 120), (300, 700)), **options)


def text_image():
    image = Image.new("L", (1100, 420), 255)
    font = ImageFont.load_default(26)
    for row in range(10):
        ImageDraw.Draw(image).text((0, row * 40), f"Item {row} description quantity 12 price 340.00 total 4080.00",
                                   fill=0, font=font)
    return image


class BarcodeDoubtTests(SimpleTestCase):
    def scan(self, document, **options):
        with patch.object(reader, "scan_page_barcodes", wraps=reader.scan_page_barcodes) as scans:
            values = reader._scan_index(document, 0, TARGET, 120, 190, 260, PIXELS, **options)
        return values, scans.call_count

    def test_decoded_separator_needs_one_pass(self):
        self.assertEqual(self.scan(separator()), ([TARGET], 1))

    def test_page_with_a_read_qr_code_is_not_rescanned(self):
        qr = symbol(zxingcpp.BarcodeFormat.QRCode, "https://example.com/invoice/1", 260, 260)
        values, passes = self.scan(page_with((qr, (500, 200)), (text_image(), (70, 900))))
        self.assertEqual((values, passes), (["https://example.com/invoice/1"], 1))

    def test_wrong_linear_value_is_rescanned_precisely(self):
        other = symbol(zxingcpp.BarcodeFormat.Code128, "0000111229", 640, 120)
        values, passes = self.scan(page_with((other, (300, 700))))
        self.assertNotIn(TARGET, values)
        self.assertEqual(passes, 3)

    def test_unread_barcode_like_page_is_rescanned(self):
        with patch.object(reader, "read_barcodes", return_value=[]):
            self.assertEqual(self.scan(separator()), ([], 3))

    def test_damaged_separators_stay_in_doubt(self):
        for name, change in {
            "faded": lambda image: image.point(lambda value: int(255 - (255 - value) * .6)),
            "skewed": lambda image: image.rotate(5, fillcolor=255),
            "blurred": lambda image: image.filter(ImageFilter.GaussianBlur(2)),
        }.items():
            with self.subTest(name):
                document = separator(change=change)
                self.assertTrue(reader._could_be_separator(document[0], 120, PIXELS))

    def test_rescue_skips_decoded_pages_unless_they_resemble_a_separator(self):
        text = page_with((text_image(), (70, 200)))
        self.assertEqual(self.scan(text, decoded_pages={0}), ([], 0))
        self.assertGreaterEqual(self.scan(text)[1], 1)  # never decoded: always scanned
        self.assertEqual(self.scan(separator(), decoded_pages={0}), ([TARGET], 1))

    def test_text_does_not_look_like_bars(self):
        gray = reader.render_page_image(page_with((text_image(), (70, 200)))[0], 120, PIXELS, gray=True)
        bars = reader.render_page_image(separator()[0], 120, PIXELS, gray=True)
        self.assertLess(reader._sparse_page_metrics(gray)["bar_continuity"], reader._MIN_BAR_CONTINUITY)
        self.assertGreater(reader._sparse_page_metrics(bars)["bar_continuity"], .9)
