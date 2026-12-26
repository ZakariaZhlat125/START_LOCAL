import unittest
from unittest.mock import patch

import numpy as np
import zxingcpp

from engines.barcode import decoder
from engines.barcode.reader import _merge_symbol_fragments, inspect_separator_page, scan_page_barcodes
from PIL import Image

CRASH = RuntimeError("Caught an unknown exception!")


def code128_page():
    pixels = np.asarray(zxingcpp.write_barcode(zxingcpp.BarcodeFormat.Code128, "0000111222", 400, 100))
    page = np.full((600, 800), 255, dtype=np.uint8)
    page[200:200 + pixels.shape[0], 150:150 + pixels.shape[1]] = pixels
    return page


class DecoderCrashTests(unittest.TestCase):
    def crash_on_all_formats(self):
        decode = zxingcpp.read_barcodes

        def fake(image, **options):
            if "formats" not in options:
                raise CRASH
            return decode(image, **options)
        return patch.object(zxingcpp, "read_barcodes", side_effect=fake)

    def test_crash_is_retried_and_still_finds_the_separator(self):
        image = Image.fromarray(code128_page()).convert("RGB")
        with self.crash_on_all_formats(), patch("engines.barcode.reader.render_page_image", return_value=image):
            values, _ = scan_page_barcodes(object(), 190, 9_000_000)
        self.assertEqual(values, ["0000111222"])

    def test_retry_keeps_other_formats(self):
        formats = zxingcpp.BarcodeFormat
        for fmt in (formats.QRCode, formats.EAN13, formats.Code39, formats.DataMatrix):
            text = "4006381333931" if fmt == formats.EAN13 else "12345678"
            pixels = np.pad(np.asarray(zxingcpp.write_barcode(fmt, text, 300, 300)), 40, constant_values=255)
            with self.subTest(fmt=fmt), self.crash_on_all_formats():
                self.assertEqual([hit.text for hit in decoder.read_barcodes(pixels)], [text])

    def test_second_failure_is_not_hidden(self):
        with patch.object(zxingcpp, "read_barcodes", side_effect=CRASH) as decode:
            with self.assertRaises(RuntimeError):
                decoder.read_barcodes(code128_page())
        self.assertEqual(decode.call_count, 2)

    def test_normal_decode_runs_once_without_options(self):
        with patch.object(zxingcpp, "read_barcodes", return_value=[]) as decode:
            self.assertEqual(decoder.read_barcodes("image"), [])
        decode.assert_called_once_with("image")


class WornSeparatorTests(unittest.TestCase):
    """The library reads nothing until the page is smoothed, as on worn dividers."""

    def setUp(self):
        self.page = Image.new("L", (1240, 1754), 255)
        bars = Image.fromarray(np.asarray(
            zxingcpp.write_barcode(zxingcpp.BarcodeFormat.Code128, "0000111222", 440, 150)))
        self.page.paste(bars, (100, 200))
        decode, original = zxingcpp.read_barcodes, np.asarray(self.page)
        fake = patch.object(zxingcpp, "read_barcodes", side_effect=lambda image, **options: (
            [] if np.array_equal(image, original) else decode(image, **options)))
        self.decode = fake.start()
        self.addCleanup(fake.stop)

    def render(self, image):
        return patch("engines.barcode.reader.render_page_image", return_value=image.convert("RGB"))

    def test_worn_separator_is_found_and_verified(self):
        with self.render(self.page):
            self.assertEqual(scan_page_barcodes(object(), 120, 9_000_000)[0], ["0000111222"])
        with self.render(self.page):
            accepted, detail = inspect_separator_page(object(), "0000111222", 190, 9_000_000)
        self.assertTrue(accepted, detail)

    def test_worn_separator_with_another_value_is_rejected(self):
        with self.render(self.page):
            accepted, _ = inspect_separator_page(object(), "0000111223", 190, 9_000_000)
        self.assertFalse(accepted)

    def test_ordinary_page_is_not_read_twice(self):
        with self.render(Image.new("L", (1240, 1754), 255)):
            self.assertEqual(scan_page_barcodes(object(), 120, 9_000_000)[0], [])
        self.assertEqual(self.decode.call_count, 1)

    def test_only_slices_of_the_same_symbol_are_merged(self):
        def hit(left, top):
            return {"format": "CODE128", "position": {
                "left": left, "right": left + 500, "top": top, "bottom": top + 40}}
        self.assertEqual(len(_merge_symbol_fragments([hit(100, 200), hit(102, 300)])), 1)
        self.assertEqual(len(_merge_symbol_fragments([hit(100, 200), hit(100, 900)])), 2)
        self.assertEqual(len(_merge_symbol_fragments([hit(100, 200), hit(700, 200)])), 2)


if __name__ == "__main__":
    unittest.main()
