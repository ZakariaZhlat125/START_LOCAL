import unittest
from unittest.mock import patch

from engines.barcode.reader import scan_pdf_barcode_pages


class FakeDocument:
    def __init__(self, page_count):
        self.page_count = page_count

    def load_page(self, page_index):
        return page_index


class BarcodeScanTests(unittest.TestCase):
    def test_sequential_scan_preserves_page_results_and_targeted_retry(self):
        document = FakeDocument(4)
        calls = []

        def fake_scan(page, dpi, max_pixels):
            calls.append((page, dpi, max_pixels))
            if page == 0:
                return ["invoice-qr"], False
            if page == 1 and dpi == 120:
                return [], True
            if page == 1 and dpi == 190:
                return ["0000111222"], False
            if page == 2:
                return ["0000111222", "extra-code"], False
            return [], False

        progress = []
        with patch("engines.barcode.reader.scan_page_barcodes", side_effect=fake_scan):
            found = scan_pdf_barcode_pages(
                "not-opened-in-serial-mode.pdf",
                4,
                "0000111222",
                120,
                190,
                9_000_000,
                workers=1,
                parallel_min_pages=1,
                progress=lambda done, total: progress.append((done, total)),
                source_document=document,
            )

        self.assertEqual(
            found,
            {
                0: ["invoice-qr"],
                1: ["0000111222"],
                2: ["0000111222", "extra-code"],
                3: [],
            },
        )
        self.assertIn((1, 190, 9_000_000), calls)
        self.assertNotIn((0, 190, 9_000_000), calls)
        self.assertEqual(progress[-1], (4, 4))

    def test_parallel_startup_failure_restarts_complete_scan_sequentially(self):
        document = FakeDocument(3)
        with patch(
            "engines.barcode.reader.ProcessPoolExecutor",
            side_effect=RuntimeError("process bootstrap unavailable"),
        ), patch(
            "engines.barcode.reader.scan_page_barcodes",
            return_value=(["0000111222"], False),
        ):
            found = scan_pdf_barcode_pages(
                "not-opened-in-serial-mode.pdf",
                3,
                "0000111222",
                120,
                190,
                9_000_000,
                workers=2,
                parallel_min_pages=1,
                source_document=document,
            )

        self.assertEqual(
            found,
            {
                0: ["0000111222"],
                1: ["0000111222"],
                2: ["0000111222"],
            },
        )

    def test_small_pdf_uses_sequential_path_even_when_multiple_workers_configured(self):
        document = FakeDocument(2)
        with patch("engines.barcode.reader.ProcessPoolExecutor") as pool, patch(
            "engines.barcode.reader.scan_page_barcodes",
            return_value=([], False),
        ):
            found = scan_pdf_barcode_pages(
                "not-opened-in-serial-mode.pdf",
                2,
                "0000111222",
                120,
                190,
                9_000_000,
                workers=2,
                parallel_min_pages=96,
                source_document=document,
            )

        pool.assert_not_called()
        self.assertEqual(found, {0: [], 1: []})


if __name__ == "__main__":
    unittest.main()
