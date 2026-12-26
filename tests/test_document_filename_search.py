from __future__ import annotations

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.urls import reverse

from apps.documents.models import Document
from apps.ingestion.models import Upload


class DocumentFilenameSearchTests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.user = user_model.objects.create_user(username="search-user", password="test-password")
        self.client.login(username="search-user", password="test-password")
        self.upload = Upload.objects.create(
            owner=self.user,
            original_filename="مشتريات الشركة - ١٢٣.pdf",
            source_file=SimpleUploadedFile("source.pdf", b"%PDF-1.4 source"),
            file_size_bytes=15,
        )
        self.document = Document.objects.create(
            upload=self.upload,
            ordinal=1,
            start_page=1,
            end_page=2,
            document_number="",
            normalized_text="",
        )

    def test_filename_search_uses_arabic_and_digit_normalization(self):
        response = self.client.get(
            reverse("document_list"),
            {"q": "مشتريات الشركه 123"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.document, list(response.context["page_obj"].object_list))

    def test_exact_upload_filter_shows_documents_from_that_upload(self):
        response = self.client.get(
            reverse("document_list"),
            {"upload": str(self.upload.pk)},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn(self.document, list(response.context["page_obj"].object_list))
        self.assertEqual(response.context["source_upload_name"], self.upload.original_filename)
