from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import SimpleTestCase

from apps.ingestion.forms import UploadForm


class UploadModeBackwardCompatibilityTests(SimpleTestCase):
    def _form(self, separator_mode=None, include_mode=False):
        data = {"separator_barcode": "0000111222"}
        if include_mode:
            data["separator_mode"] = separator_mode
        files = {
            "source_files": [
                SimpleUploadedFile(
                    "sample.pdf",
                    b"%PDF-1.4\n%%EOF",
                    content_type="application/pdf",
                )
            ]
        }
        return UploadForm(data=data, files=files)

    def test_legacy_post_without_separator_mode_defaults_to_barcode(self):
        form = self._form()
        self.assertTrue(form.is_valid(), form.errors.as_json())
        self.assertEqual(form.cleaned_data["separator_mode"], "barcode")
        self.assertEqual(form["separator_mode"].value(), "barcode")

    def test_explicit_single_document_mode_is_preserved(self):
        form = self._form("single_document", include_mode=True)
        self.assertTrue(form.is_valid(), form.errors.as_json())
        self.assertEqual(form.cleaned_data["separator_mode"], "single_document")

    def test_invalid_explicit_separator_mode_is_rejected(self):
        form = self._form("unexpected", include_mode=True)
        self.assertFalse(form.is_valid())
        self.assertIn("separator_mode", form.errors)
