import unittest

from engines.storage.paths import safe_storage_filename


class StoragePathTests(unittest.TestCase):
    def test_strips_windows_path_and_unsafe_characters(self):
        self.assertEqual(safe_storage_filename(r"C:\\temp\\فاتورة ١٢٩.pdf"), "upload.pdf")

    def test_preserves_safe_ascii_name(self):
        self.assertEqual(safe_storage_filename("batch_2026-12.pdf"), "batch_2026-12.pdf")


if __name__ == "__main__":
    unittest.main()
