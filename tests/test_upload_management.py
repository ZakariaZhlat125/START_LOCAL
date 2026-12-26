from __future__ import annotations

import tempfile
from datetime import datetime
from pathlib import Path

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.documents.models import Document
from apps.documents.views import filtered_documents_for_user
from apps.ingestion.models import ProcessingJob, Upload


class UploadManagementTests(TestCase):
    def setUp(self):
        self.media_dir = tempfile.TemporaryDirectory(prefix="smartarchive_upload_management_")
        self.addCleanup(self.media_dir.cleanup)
        media_root = Path(self.media_dir.name)
        self.settings_override = override_settings(PRIVATE_MEDIA_ROOT=media_root, MEDIA_ROOT=media_root)
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        User = get_user_model()
        self.user = User.objects.create_user(username="upload-manager", password="test-password")
        self.other = User.objects.create_user(username="other-upload-manager", password="test-password")
        self.client.login(username="upload-manager", password="test-password")

    def make_upload(
        self,
        *,
        owner=None,
        name="source.pdf",
        status=Upload.Status.COMPLETED,
        size=1024 * 1024,
        created_at=None,
        with_job=False,
    ):
        upload = Upload.objects.create(
            owner=owner or self.user,
            original_filename=name,
            source_file=SimpleUploadedFile("source.pdf", b"%PDF-1.4 source bytes"),
            file_size_bytes=size,
            status=status,
        )
        if created_at is not None:
            Upload.objects.filter(pk=upload.pk).update(created_at=created_at)
            upload.refresh_from_db()
        if with_job:
            ProcessingJob.objects.create(
                upload=upload,
                status=(ProcessingJob.Status.RUNNING if status == Upload.Status.PROCESSING else ProcessingJob.Status.COMPLETED),
            )
        return upload

    def make_document(self, upload, number="1001"):
        document = Document.objects.create(
            upload=upload,
            ordinal=1,
            start_page=1,
            end_page=2,
            document_number=number,
        )
        document.output_file.save("part.pdf", ContentFile(b"%PDF-1.4 generated document"), save=True)
        return document

    def test_upload_list_filters_by_name_date_time_status_and_size(self):
        matching_time = timezone.make_aware(datetime(2026, 12, 1, 9, 30, 0))
        wrong_time = timezone.make_aware(datetime(2026, 12, 1, 22, 15, 0))
        match = self.make_upload(
            name="فاتورة مشتريات ديسمبر.pdf",
            status=Upload.Status.COMPLETED,
            size=5 * 1024 * 1024,
            created_at=matching_time,
        )
        self.make_upload(
            name="فاتورة مشتريات ليلية.pdf",
            status=Upload.Status.FAILED,
            size=50 * 1024 * 1024,
            created_at=wrong_time,
        )
        self.make_upload(owner=self.other, name="فاتورة مشتريات خاصة.pdf", created_at=matching_time)

        response = self.client.get(reverse("upload_list"), {
            "q": "فاتورة مشتريات",
            "status": Upload.Status.COMPLETED,
            "date_from": "2026-12-01",
            "date_to": "2026-12-01",
            "time_from": "08:00",
            "time_to": "12:00",
            "min_mb": "2",
            "max_mb": "10",
            "order": "largest",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["page_obj"].object_list), [match])
        self.assertContains(response, "فاتورة مشتريات ديسمبر.pdf")
        self.assertNotContains(response, "فاتورة مشتريات ليلية.pdf")
        self.assertNotContains(response, "فاتورة مشتريات خاصة.pdf")


    def test_document_library_filters_by_source_upload_date_and_time(self):
        matching_upload = self.make_upload(
            name="warehouse_december.pdf",
            created_at=timezone.make_aware(datetime(2026, 12, 4, 9, 30, 0)),
        )
        late_upload = self.make_upload(
            name="warehouse_late.pdf",
            created_at=timezone.make_aware(datetime(2026, 12, 4, 22, 30, 0)),
        )
        other_day_upload = self.make_upload(
            name="warehouse_other_day.pdf",
            created_at=timezone.make_aware(datetime(2026, 12, 5, 9, 30, 0)),
        )
        matching_doc = self.make_document(matching_upload, number="5101")
        late_doc = self.make_document(late_upload, number="5102")
        other_day_doc = self.make_document(other_day_upload, number="5103")

        response = self.client.get(reverse("document_list"), {
            "upload_date_from": "2026-12-04",
            "upload_date_to": "2026-12-04",
            "upload_time_from": "08:00",
            "upload_time_to": "12:00",
            "order": "newest",
        })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["page_obj"].object_list), [matching_doc])
        self.assertNotContains(response, "5102")
        self.assertNotContains(response, "5103")
        self.assertContains(response, 'name="upload_date_from"')
        self.assertContains(response, 'name="upload_time_from"')

    def test_document_library_upload_time_filter_supports_cross_midnight(self):
        late_upload = self.make_upload(
            name="cross_midnight_late.pdf",
            created_at=timezone.make_aware(datetime(2026, 12, 4, 23, 30, 0)),
        )
        early_upload = self.make_upload(
            name="cross_midnight_early.pdf",
            created_at=timezone.make_aware(datetime(2026, 12, 5, 1, 30, 0)),
        )
        midday_upload = self.make_upload(
            name="cross_midnight_midday.pdf",
            created_at=timezone.make_aware(datetime(2026, 12, 5, 13, 30, 0)),
        )
        late_doc = self.make_document(late_upload, number="6101")
        early_doc = self.make_document(early_upload, number="6102")
        self.make_document(midday_upload, number="6103")

        response = self.client.get(reverse("document_list"), {
            "upload_time_from": "22:00",
            "upload_time_to": "03:00",
        })
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(response.context["page_obj"].object_list, [late_doc, early_doc])

    def test_upload_list_supports_cross_midnight_time_filter(self):
        late = self.make_upload(
            name="late.pdf",
            created_at=timezone.make_aware(datetime(2026, 12, 1, 23, 0, 0)),
        )
        early = self.make_upload(
            name="early.pdf",
            created_at=timezone.make_aware(datetime(2026, 12, 2, 1, 0, 0)),
        )
        self.make_upload(
            name="afternoon.pdf",
            created_at=timezone.make_aware(datetime(2026, 12, 2, 13, 0, 0)),
        )
        response = self.client.get(reverse("upload_list"), {"time_from": "22:00", "time_to": "03:00"})
        self.assertEqual(response.status_code, 200)
        self.assertCountEqual(response.context["page_obj"].object_list, [late, early])

    def test_single_delete_moves_entire_upload_to_trash_without_purging_files(self):
        upload = self.make_upload(name="complete-upload.pdf")
        document = self.make_document(upload)
        source_name = upload.source_file.name
        output_name = document.output_file.name
        response = self.client.post(reverse("delete_upload", args=[upload.pk]))
        self.assertRedirects(response, reverse("upload_list"))
        upload.refresh_from_db()
        self.assertIsNotNone(upload.deleted_at)
        self.assertEqual(upload.deleted_by, self.user)
        self.assertTrue(upload.source_file.storage.exists(source_name))
        self.assertTrue(document.output_file.storage.exists(output_name))
        self.assertTrue(Document.objects.filter(pk=document.pk).exists())
        self.assertTrue(AuditEvent.objects.filter(action="upload.trashed", entity_id=str(upload.pk)).exists())

    def test_bulk_delete_moves_all_selected_uploads_to_trash(self):
        first = self.make_upload(name="first.pdf")
        second = self.make_upload(name="second.pdf")
        response = self.client.post(reverse("delete_selected_uploads"), {"upload_ids": [first.pk, second.pk]})
        self.assertRedirects(response, reverse("upload_list"))
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNotNone(first.deleted_at)
        self.assertIsNotNone(second.deleted_at)
        event = AuditEvent.objects.get(action="uploads.bulk_trashed")
        self.assertCountEqual(event.metadata["upload_ids"], [first.pk, second.pk])

    def test_bulk_delete_is_all_or_nothing_when_any_upload_is_processing(self):
        first = self.make_upload(name="finished.pdf")
        processing = self.make_upload(name="processing.pdf", status=Upload.Status.PROCESSING, with_job=True)
        response = self.client.post(reverse("delete_selected_uploads"), {"upload_ids": [first.pk, processing.pk]})
        self.assertRedirects(response, reverse("upload_list"))
        first.refresh_from_db()
        processing.refresh_from_db()
        self.assertIsNone(first.deleted_at)
        self.assertIsNone(processing.deleted_at)
        self.assertFalse(AuditEvent.objects.filter(action="uploads.bulk_trashed").exists())

    def test_foreign_upload_cannot_be_deleted_in_bulk(self):
        own = self.make_upload(name="own.pdf")
        foreign = self.make_upload(owner=self.other, name="foreign.pdf")
        response = self.client.post(reverse("delete_selected_uploads"), {"upload_ids": [own.pk, foreign.pk]})
        self.assertEqual(response.status_code, 404)
        own.refresh_from_db()
        self.assertIsNone(own.deleted_at)
        self.assertFalse(AuditEvent.objects.filter(action="uploads.bulk_trashed").exists())

    def test_upload_trash_page_displays_trashed_uploads(self):
        upload = self.make_upload(name="visible-in-trash.pdf")
        self.client.post(reverse("delete_upload", args=[upload.pk]))
        response = self.client.get(reverse("upload_trash"))
        self.assertEqual(response.status_code, 200)
        self.assertContains(response, "visible-in-trash.pdf")

    def test_documents_from_trashed_upload_are_excluded_from_library_queryset(self):
        upload = self.make_upload(name="hidden-documents.pdf")
        document = self.make_document(upload)
        self.client.post(reverse("delete_upload", args=[upload.pk]))
        request = RequestFactory().get(reverse("document_list"))
        request.user = self.user
        queryset, _filters = filtered_documents_for_user(request)
        self.assertFalse(queryset.filter(pk=document.pk).exists())

    def test_restore_upload_returns_it_to_archive_and_duplicate_checks(self):
        upload = self.make_upload(name="restorable.pdf")
        self.client.post(reverse("delete_upload", args=[upload.pk]))
        response = self.client.post(reverse("restore_upload", args=[upload.pk]))
        self.assertRedirects(response, reverse("upload_trash"))
        upload.refresh_from_db()
        self.assertIsNone(upload.deleted_at)
        check = self.client.post(reverse("check_duplicate_upload_names"), {"filenames": ["restorable.pdf"]})
        self.assertEqual(check.json()["duplicates"][0]["previous_upload_count"], 1)

    def test_trashed_upload_is_ignored_by_duplicate_name_preflight(self):
        upload = self.make_upload(name="reusable-name.pdf")
        self.client.post(reverse("delete_upload", args=[upload.pk]))
        response = self.client.post(reverse("check_duplicate_upload_names"), {"filenames": ["reusable-name.pdf"]})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["duplicates"], [])

    def test_permanent_delete_removes_source_generated_pdf_and_cascaded_rows(self):
        upload = self.make_upload(name="purge-me.pdf")
        document = self.make_document(upload)
        source_storage = upload.source_file.storage
        output_storage = document.output_file.storage
        source_name = upload.source_file.name
        output_name = document.output_file.name
        self.client.post(reverse("delete_upload", args=[upload.pk]))

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(reverse("permanently_delete_upload", args=[upload.pk]), {"confirm_permanent": "1"})
        self.assertRedirects(response, reverse("upload_trash"))
        self.assertFalse(Upload.objects.filter(pk=upload.pk).exists())
        self.assertFalse(Document.objects.filter(pk=document.pk).exists())
        self.assertFalse(source_storage.exists(source_name))
        self.assertFalse(output_storage.exists(output_name))
        self.assertTrue(AuditEvent.objects.filter(action="upload.permanently_deleted", entity_id=str(upload.pk)).exists())

    def test_permanent_delete_requires_item_to_be_in_trash(self):
        upload = self.make_upload(name="not-trashed.pdf")
        response = self.client.post(reverse("permanently_delete_upload", args=[upload.pk]), {"confirm_permanent": "1"})
        self.assertEqual(response.status_code, 404)
        self.assertTrue(Upload.objects.filter(pk=upload.pk).exists())

    def test_permanent_delete_requires_explicit_confirmation_token(self):
        upload = self.make_upload(name="confirm-purge.pdf")
        self.client.post(reverse("delete_upload", args=[upload.pk]))
        response = self.client.post(reverse("permanently_delete_upload", args=[upload.pk]))
        self.assertRedirects(response, reverse("upload_trash"))
        self.assertTrue(Upload.objects.filter(pk=upload.pk).exists())

    def test_bulk_restore_and_bulk_permanent_delete(self):
        first = self.make_upload(name="restore-one.pdf")
        second = self.make_upload(name="purge-two.pdf")
        self.client.post(reverse("delete_selected_uploads"), {"upload_ids": [first.pk, second.pk]})
        response = self.client.post(reverse("restore_selected_uploads"), {"upload_ids": [first.pk]})
        self.assertRedirects(response, reverse("upload_trash"))
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertIsNone(first.deleted_at)
        self.assertIsNotNone(second.deleted_at)
        response = self.client.post(reverse("permanently_delete_selected_uploads"), {"upload_ids": [second.pk], "confirm_permanent": "1"})
        self.assertRedirects(response, reverse("upload_trash"))
        self.assertFalse(Upload.objects.filter(pk=second.pk).exists())
        self.assertTrue(Upload.objects.filter(pk=first.pk).exists())

    def test_processing_upload_cannot_be_deleted_singly(self):
        upload = self.make_upload(name="busy.pdf", status=Upload.Status.PROCESSING, with_job=True)
        response = self.client.post(reverse("delete_upload", args=[upload.pk]))
        self.assertRedirects(response, reverse("upload_detail", args=[upload.pk]))
        upload.refresh_from_db()
        self.assertIsNone(upload.deleted_at)
