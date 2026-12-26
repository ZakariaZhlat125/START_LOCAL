from __future__ import annotations

import io
import tempfile
import zipfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.documents.models import Document
from apps.ingestion.models import Upload


class UploadBulkDownloadTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.TemporaryDirectory(prefix="smartarchive_upload_zip_test_")
        self.addCleanup(self.media_dir.cleanup)
        media_root = Path(self.media_dir.name)
        self.settings_override = override_settings(
            PRIVATE_MEDIA_ROOT=media_root,
            MEDIA_ROOT=media_root,
        )
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)

        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="zip-user", password="test-password")
        self.client.login(username="zip-user", password="test-password")
        self.upload = Upload.objects.create(
            owner=self.user,
            original_filename="sample source.pdf",
            source_file=SimpleUploadedFile("sample-source.pdf", b"%PDF-1.4 source"),
            file_size_bytes=15,
        )

    def _make_document(self, ordinal: int, number: str, content: bytes = b"%PDF-1.4 test") -> Document:
        document = Document.objects.create(
            upload=self.upload,
            ordinal=ordinal,
            start_page=ordinal,
            end_page=ordinal,
            document_number=number,
        )
        document.output_file.save(f"{number}.pdf", ContentFile(content), save=True)
        return document

    def test_downloads_all_active_documents_and_disambiguates_duplicate_names(self):
        first = self._make_document(1, "125")
        second = self._make_document(2, "125", b"%PDF-1.4 second")
        deleted = self._make_document(3, "126")
        deleted.is_deleted = True
        deleted.save(update_fields=["is_deleted"])

        response = self.client.get(reverse("download_upload_documents_zip", args=[self.upload.pk]))
        self.assertEqual(response.status_code, 200)
        payload = b"".join(response.streaming_content)

        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            names = set(archive.namelist())
            self.assertIn("125.pdf", names)
            self.assertIn("125_2.pdf", names)
            self.assertNotIn("126.pdf", names)
            self.assertIn("EXPORT_README.txt", names)
            with first.output_file.open("rb") as stream:
                self.assertEqual(archive.read("125.pdf"), stream.read())
            with second.output_file.open("rb") as stream:
                self.assertEqual(archive.read("125_2.pdf"), stream.read())

    def test_upload_zip_is_scoped_to_the_authenticated_owner(self):
        self._make_document(1, "125")
        other = get_user_model().objects.create_user(username="other-user", password="test-password")
        self.client.logout()
        self.client.login(username="other-user", password="test-password")

        response = self.client.get(reverse("download_upload_documents_zip", args=[self.upload.pk]))
        self.assertEqual(response.status_code, 404)

    def test_manifest_reports_documents_without_available_pdf_files(self):
        self._make_document(1, "125")
        Document.objects.create(
            upload=self.upload,
            ordinal=2,
            start_page=2,
            end_page=2,
            document_number="126",
        )

        response = self.client.get(reverse("download_upload_documents_zip", args=[self.upload.pk]))
        self.assertEqual(response.status_code, 200)
        payload = b"".join(response.streaming_content)
        with zipfile.ZipFile(io.BytesIO(payload)) as archive:
            manifest = archive.read("EXPORT_README.txt").decode("utf-8-sig")
            self.assertIn("PDF files unavailable: 1", manifest)
            self.assertIn("126.pdf", manifest)
