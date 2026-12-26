from __future__ import annotations

import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse

from apps.documents.models import Document
from apps.ingestion.models import Upload


class DashboardAggregateTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.TemporaryDirectory(prefix="smartarchive_dashboard_test_")
        self.addCleanup(self.media_dir.cleanup)
        media_root = Path(self.media_dir.name)
        self.settings_override = override_settings(PRIVATE_MEDIA_ROOT=media_root, MEDIA_ROOT=media_root)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        User = get_user_model()
        self.user = User.objects.create_user(username="dashboard-user", password="test-password")
        self.client.login(username="dashboard-user", password="test-password")

    def make_upload(self, name, status):
        return Upload.objects.create(
            owner=self.user,
            original_filename=name,
            source_file=SimpleUploadedFile("source.pdf", b"%PDF-1.4 source"),
            file_size_bytes=1024,
            status=status,
        )

    def test_dashboard_aggregates_owner_scoped_counts(self):
        completed = self.make_upload("completed.pdf", Upload.Status.COMPLETED)
        self.make_upload("queued.pdf", Upload.Status.QUEUED)
        Document.objects.create(
            upload=completed,
            ordinal=1,
            start_page=1,
            end_page=1,
            document_number="1001",
            status=Document.Status.IDENTIFIED,
            review_required=False,
        )
        Document.objects.create(
            upload=completed,
            ordinal=2,
            start_page=2,
            end_page=2,
            document_number="",
            status=Document.Status.NEEDS_REVIEW,
            review_required=True,
        )

        response = self.client.get(reverse("dashboard"))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.context["total_uploads"], 2)
        self.assertEqual(response.context["total_documents"], 2)
        self.assertEqual(response.context["pending_review"], 1)
        self.assertEqual(response.context["identified_documents"], 1)
        self.assertEqual(response.context["completed_uploads"], 1)
        self.assertEqual(response.context["queued_uploads"], 1)
        self.assertEqual(response.context["total_storage_bytes"], 2048)
