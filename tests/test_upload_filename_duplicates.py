from __future__ import annotations

import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.ingestion.filename_checks import normalize_upload_filename
from apps.ingestion.models import Upload


class UploadFilenameDuplicateTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.TemporaryDirectory(prefix="smartarchive_filename_duplicate_")
        self.addCleanup(self.media_dir.cleanup)
        media_root = Path(self.media_dir.name)
        self.settings_override = override_settings(PRIVATE_MEDIA_ROOT=media_root, MEDIA_ROOT=media_root)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        User = get_user_model()
        self.user = User.objects.create_user(username="duplicate-user", password="test-password")
        self.other = User.objects.create_user(username="duplicate-other", password="test-password")
        self.client.login(username="duplicate-user", password="test-password")

    def make_upload(self, owner=None, name="source.pdf"):
        return Upload.objects.create(
            owner=owner or self.user,
            original_filename=name,
            source_file=SimpleUploadedFile("source.pdf", b"%PDF-1.4 source"),
            file_size_bytes=15,
        )

    def test_filename_normalization_is_unicode_and_case_insensitive(self):
        self.assertEqual(
            normalize_upload_filename("  \u0645\u0634\u062a\u0631\u064a\u0627\u062a   A.PDF "),
            normalize_upload_filename("\u0645\u0634\u062a\u0631\u064a\u0627\u062a a.pdf"),
        )

    def test_duplicate_check_finds_prior_name_case_insensitively(self):
        self.make_upload(name="مشتريات 2026.PDF")
        response = self.client.post(
            reverse("check_duplicate_upload_names"),
            {"filenames": ["مشتريات 2026.pdf"]},
        )
        self.assertEqual(response.status_code, 200)
        duplicate = response.json()["duplicates"][0]
        self.assertTrue(duplicate["previously_uploaded"])
        self.assertEqual(duplicate["previous_upload_count"], 1)

    def test_duplicate_check_does_not_reveal_another_users_filenames(self):
        self.make_upload(owner=self.other, name="private-other-user.pdf")
        response = self.client.post(
            reverse("check_duplicate_upload_names"),
            {"filenames": ["private-other-user.pdf"]},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["duplicates"], [])

    def test_duplicate_check_detects_repeated_names_inside_selected_batch(self):
        response = self.client.post(
            reverse("check_duplicate_upload_names"),
            {"filenames": ["same.pdf", "SAME.PDF"]},
        )
        self.assertEqual(response.status_code, 200)
        duplicate = response.json()["duplicates"][0]
        self.assertFalse(duplicate["previously_uploaded"])
        self.assertEqual(duplicate["selected_count"], 2)

    def test_server_rejects_duplicate_name_without_explicit_confirmation(self):
        self.make_upload(name="already-there.pdf")
        response = self.client.post(
            reverse("upload_pdf"),
            {
                "separator_barcode": "0000111222",
                "source_files": SimpleUploadedFile("ALREADY-THERE.PDF", b"%PDF-1.4 new"),
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(Upload.objects.filter(owner=self.user).count(), 1)
        self.assertContains(response, "أسماء سبق رفعها")

    def test_duplicate_name_can_be_uploaded_after_explicit_confirmation(self):
        self.make_upload(name="already-there.pdf")
        response = self.client.post(
            reverse("upload_pdf"),
            {
                "separator_barcode": "0000111222",
                "confirm_duplicate_upload": "1",
                "source_files": SimpleUploadedFile("ALREADY-THERE.PDF", b"%PDF-1.4 new"),
            },
        )
        self.assertEqual(response.status_code, 302)
        uploads = Upload.objects.filter(owner=self.user).order_by("id")
        self.assertEqual(uploads.count(), 2)
        self.assertEqual(uploads.last().normalized_filename, "already-there.pdf")
