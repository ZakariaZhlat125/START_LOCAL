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

from apps.audit.models import AuditEvent
from apps.documents.models import Document
from apps.ingestion.models import Upload


class BulkUploadArchivesTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.TemporaryDirectory(prefix="smartarchive_multi_upload_test_")
        self.addCleanup(self.media_dir.cleanup)
        media_root = Path(self.media_dir.name)
        self.settings_override = override_settings(PRIVATE_MEDIA_ROOT=media_root, MEDIA_ROOT=media_root)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        User = get_user_model()
        self.user = User.objects.create_user(username="bulk-user", password="test-password")
        self.other = User.objects.create_user(username="other-bulk-user", password="test-password")
        self.client.login(username="bulk-user", password="test-password")

    def make_upload(self, owner=None, name="source.pdf", status=Upload.Status.COMPLETED):
        owner = owner or self.user
        return Upload.objects.create(
            owner=owner,
            original_filename=name,
            source_file=SimpleUploadedFile("source.pdf", b"%PDF-1.4 source"),
            file_size_bytes=15,
            status=status,
        )

    def make_document(self, upload, ordinal, number, content=None):
        doc = Document.objects.create(
            upload=upload,
            ordinal=ordinal,
            start_page=ordinal,
            end_page=ordinal,
            document_number=number,
            is_deleted=False,
        )
        doc.output_file.save(
            f"{number}.pdf",
            ContentFile(content or (f"%PDF-1.4 {upload.pk}-{number}".encode("ascii"))),
            save=True,
        )
        return doc

    def _post_export(self, ids):
        return self.client.post(reverse("download_selected_uploads_zip"), {"upload_ids": [str(x) for x in ids]})

    def test_each_selected_upload_gets_its_own_nested_zip(self):
        first = self.make_upload(name="مشتريات.pdf")
        second = self.make_upload(name="مردودات.pdf", status=Upload.Status.PARTIAL)
        first_doc = self.make_document(first, 1, "1001")
        self.make_document(first, 2, "1002")
        second_doc = self.make_document(second, 1, "2001")

        response = self._post_export([first.pk, second.pk])
        self.assertEqual(response.status_code, 200)
        payload = b"".join(response.streaming_content)

        with zipfile.ZipFile(io.BytesIO(payload)) as outer:
            names = outer.namelist()
            self.assertIn("EXPORT_README.txt", names)
            child_names = [name for name in names if name.endswith(".zip")]
            self.assertEqual(len(child_names), 2)
            self.assertTrue(any(name.startswith(f"Upload_{first.pk}_") for name in child_names))
            self.assertTrue(any(name.startswith(f"Upload_{second.pk}_") for name in child_names))

            first_child_name = next(name for name in child_names if name.startswith(f"Upload_{first.pk}_"))
            second_child_name = next(name for name in child_names if name.startswith(f"Upload_{second.pk}_"))
            with zipfile.ZipFile(io.BytesIO(outer.read(first_child_name))) as child:
                self.assertEqual(set(child.namelist()), {"1001.pdf", "1002.pdf", "EXPORT_README.txt"})
                with first_doc.output_file.open("rb") as original:
                    self.assertEqual(child.read("1001.pdf"), original.read())
            with zipfile.ZipFile(io.BytesIO(outer.read(second_child_name))) as child:
                self.assertEqual(set(child.namelist()), {"2001.pdf", "EXPORT_README.txt"})
                self.assertIn("Upload ID: %s" % second.pk, child.read("EXPORT_README.txt").decode("utf-8-sig"))

        event = AuditEvent.objects.get(action="uploads.bulk_documents_downloaded")
        self.assertEqual(event.actor, self.user)
        self.assertCountEqual(event.metadata["upload_ids"], [first.pk, second.pk])
        self.assertEqual(event.metadata["document_count"], 3)

    def test_other_users_upload_is_not_exported_or_disclosed(self):
        own = self.make_upload(name="mine.pdf")
        foreign = self.make_upload(owner=self.other, name="private.pdf")
        self.make_document(own, 1, "1")
        self.make_document(foreign, 1, "2")
        response = self._post_export([own.pk, foreign.pk])
        self.assertEqual(response.status_code, 404)
        self.assertFalse(AuditEvent.objects.filter(action="uploads.bulk_documents_downloaded").exists())

    def test_processing_uploads_are_rejected_as_a_group(self):
        finished = self.make_upload(name="finished.pdf")
        processing = self.make_upload(name="working.pdf", status=Upload.Status.PROCESSING)
        self.make_document(finished, 1, "1")
        response = self._post_export([finished.pk, processing.pk])
        self.assertEqual(response.status_code, 302)
        self.assertRedirects(response, reverse("upload_list"))
        self.assertFalse(AuditEvent.objects.filter(action="uploads.bulk_documents_downloaded").exists())

    def test_missing_pdf_is_reported_in_its_own_upload_manifest(self):
        upload = self.make_upload(name="missing.pdf")
        self.make_document(upload, 1, "available")
        Document.objects.create(
            upload=upload,
            ordinal=2,
            start_page=2,
            end_page=2,
            document_number="missing",
        )
        response = self._post_export([upload.pk])
        self.assertEqual(response.status_code, 200)
        payload = b"".join(response.streaming_content)
        with zipfile.ZipFile(io.BytesIO(payload)) as outer:
            child_name = next(name for name in outer.namelist() if name.endswith(".zip"))
            with zipfile.ZipFile(io.BytesIO(outer.read(child_name))) as child:
                manifest = child.read("EXPORT_README.txt").decode("utf-8-sig")
                self.assertIn("PDF files unavailable: 1", manifest)
                self.assertIn("missing.pdf", manifest)
                self.assertIn("available.pdf", child.namelist())

    def test_deleted_documents_are_excluded(self):
        upload = self.make_upload()
        active = self.make_document(upload, 1, "active")
        deleted = self.make_document(upload, 2, "deleted")
        deleted.is_deleted = True
        deleted.save(update_fields=["is_deleted"])
        response = self._post_export([upload.pk])
        self.assertEqual(response.status_code, 200)
        payload = b"".join(response.streaming_content)
        with zipfile.ZipFile(io.BytesIO(payload)) as outer:
            child_name = next(name for name in outer.namelist() if name.endswith(".zip"))
            with zipfile.ZipFile(io.BytesIO(outer.read(child_name))) as child:
                self.assertIn("active.pdf", child.namelist())
                self.assertNotIn("deleted.pdf", child.namelist())

    def test_upload_list_requires_login(self):
        self.client.logout()
        response = self.client.get(reverse("upload_list"))
        self.assertEqual(response.status_code, 302)

    def test_upload_list_is_owner_scoped_and_numbered(self):
        self.make_upload(name="my-one.pdf")
        self.make_upload(owner=self.other, name="other-private.pdf")
        response = self.client.get(reverse("upload_list"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "my-one.pdf")
        self.assertNotContains(response, "other-private.pdf")
        self.assertContains(response, "#")

    def test_empty_selection_redirects_without_creating_archive(self):
        response = self._post_export([])
        self.assertRedirects(response, reverse("upload_list"))
        self.assertFalse(AuditEvent.objects.filter(action="uploads.bulk_documents_downloaded").exists())
