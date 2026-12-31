from __future__ import annotations

import sys
import types
import unittest
from unittest.mock import patch

try:
    import zxingcpp  # noqa: F401
except ImportError:  # Local unit-test environments may not ship the binary wheel.
    sys.modules["zxingcpp"] = types.SimpleNamespace(read_barcodes=lambda _image: [])

from PIL import Image, ImageDraw
from engines.barcode import reader


class FakePoint:
    def __init__(self, x, y):
        self.x, self.y = x, y


class FakePosition:
    top_left = FakePoint(100, 400)
    top_right = FakePoint(310, 400)
    bottom_left = FakePoint(100, 470)
    bottom_right = FakePoint(310, 470)


class FakeBarcode:
    def __init__(self, text, fmt):
        self.text = text
        self.format = fmt
        self.position = FakePosition()


def sparse_divider_image():
    image = Image.new("RGB", (420, 620), "white")
    draw = ImageDraw.Draw(image)
    # Simulated 1-D symbol intentionally near the bottom of the page.
    x = 100
    for width in [2, 1, 3, 1, 2, 1, 4, 1, 2, 1, 3, 2, 1, 4, 1, 2, 1, 3, 1, 2, 4, 1, 2, 1, 3, 1, 2, 4, 1, 2]:
        draw.rectangle((x, 400, x + width - 1, 470), fill="black")
        x += width + 2
    return image


def dense_invoice_image():
    image = Image.new("RGB", (420, 620), "white")
    draw = ImageDraw.Draw(image)
    for y in range(30, 580, 13):
        draw.rectangle((15, y, 405, y + 2), fill="black")
    draw.rectangle((15, 30, 405, 570), outline="black", width=3)
    return image


class BarcodeSeparatorVerificationTests(unittest.TestCase):
    def test_streaked_divider_retry_still_requires_the_exact_linear_symbol(self):
        from unittest.mock import Mock
        image = sparse_divider_image()
        for code, expected in ((FakeBarcode("123456", "Code128"), True),
                               (FakeBarcode("123456", "QRCode"), False),
                               (FakeBarcode("123457", "Code128"), False)):
            with patch.object(reader, "render_page_image", side_effect=lambda *a, **k: image.copy()), \
                    patch.object(reader, "read_barcodes", side_effect=[[], [], [code], []]):
                accepted, details = reader._verify_index(Mock(), 0, "123456", 190, 9000000)
                self.assertEqual(accepted, expected)
                if expected:
                    self.assertEqual(details["retry_dpi"], 110)

    def test_sparse_signature_detects_barcode_band_in_lower_page(self):
        image = sparse_divider_image()
        try:
            metrics = reader._sparse_page_metrics(image)
            self.assertTrue(metrics["sparse_linear_signature"])
            self.assertGreaterEqual(metrics["longest_linear_band_rows"], 20)
        finally:
            image.close()

    def test_exact_code128_on_sparse_page_is_separator(self):
        image = sparse_divider_image()
        with patch.object(reader, "render_page_image", return_value=image.copy()), patch.object(
            reader, "read_barcodes", return_value=[FakeBarcode("0000111222", "BarcodeFormat.Code128")]
        ):
            accepted, details = reader.inspect_separator_page(object(), "0000111222", 190, 9_000_000)
        image.close()
        self.assertTrue(accepted)
        self.assertEqual(details["reason"], "exact_one_dimensional_target_on_sparse_page")

    def test_qr_code_with_same_value_is_not_a_divider(self):
        image = sparse_divider_image()
        with patch.object(reader, "render_page_image", return_value=image.copy()), patch.object(
            reader, "read_barcodes", return_value=[FakeBarcode("0000111222", "BarcodeFormat.QRCode")]
        ):
            accepted, details = reader.inspect_separator_page(object(), "0000111222", 190, 9_000_000)
        image.close()
        self.assertFalse(accepted)
        self.assertEqual(details["reason"], "target_is_two_dimensional_symbol")

    def test_code128_on_dense_invoice_page_is_not_a_divider(self):
        image = dense_invoice_image()
        with patch.object(reader, "render_page_image", return_value=image.copy()), patch.object(
            reader, "read_barcodes", return_value=[FakeBarcode("0000111222", "BarcodeFormat.Code128")]
        ):
            accepted, details = reader.inspect_separator_page(object(), "0000111222", 190, 9_000_000)
        image.close()
        self.assertFalse(accepted)
        self.assertEqual(details["reason"], "target_on_non_sparse_content_page")

    def test_missing_exact_target_is_not_separator(self):
        image = sparse_divider_image()
        with patch.object(reader, "render_page_image", return_value=image.copy()), patch.object(
            reader, "read_barcodes", return_value=[FakeBarcode("123456", "BarcodeFormat.Code128")]
        ):
            accepted, details = reader.inspect_separator_page(object(), "0000111222", 190, 9_000_000)
        image.close()
        self.assertFalse(accepted)
        self.assertEqual(details["reason"], "target_not_decoded_on_verification_pass")


if __name__ == "__main__":
    unittest.main()
