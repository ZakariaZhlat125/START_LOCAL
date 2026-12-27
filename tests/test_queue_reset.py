from __future__ import annotations

import tempfile
from contextlib import contextmanager
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pymupdf as fitz
from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, transaction
from django.test import TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from apps.ingestion.models import ProcessingJob, Upload
from apps.processing import queue_manager
from apps.processing.cancellation import MARKER, finish_abandoned
from engines.pdf import pipeline


@contextmanager
def plain_lock():
    with transaction.atomic():
        yield


@override_settings(OCR_EXECUTION_MODE="sequential", SEPARATOR_BARCODE="0000111222",
                   SECURE_SSL_REDIRECT=False)
class QueueResetTests(TransactionTestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.enterContext(self.settings(MEDIA_ROOT=temp.name, PRIVATE_MEDIA_ROOT=Path(temp.name)))
        if connection.vendor != "postgresql":
            self.enterContext(patch.object(queue_manager, "queue_lock", plain_lock))
        users = get_user_model().objects
        self.staff = users.create_user("staff", password="x", is_staff=True)
        self.user = users.create_user("user", password="x")

    def job(self, status="queued", *, owner=None, token="", heartbeat=None, deleted=False):
        with fitz.open() as pdf:
            pdf.new_page()
            data = pdf.tobytes()
        now = timezone.now()
        upload = Upload.objects.create(
            owner=owner or self.staff, original_filename="x.pdf",
            source_file=SimpleUploadedFile("x.pdf", data, content_type="application/pdf"),
            status="processing" if status == "running" else status, deleted_at=now if deleted else None)
        job, _ = ProcessingJob.objects.update_or_create(upload=upload, defaults={
            "status": status, "task_id": token, "attempt_count": int(status == "running"),
            "heartbeat_at": None if heartbeat is None else now - timedelta(seconds=heartbeat)})
        return job

    def state(self, job):
        job.refresh_from_db()
        job.upload.refresh_from_db()
        return job.status, job.stage, job.upload.status

    def test_job_of_a_dead_worker_no_longer_blocks_the_queue(self):
        stuck = self.job("running", token="old", heartbeat=36000)
        waiting = self.job()
        self.assertIsNone(queue_manager.reserve_next())
        self.assertEqual(queue_manager.reset_all(self.staff), {"cancelled": 2, "stopping": 0})
        self.assertEqual(self.state(stuck), ("failed", "cancelled_running", "failed"))
        self.assertEqual(self.state(waiting), ("failed", "cancelled_pending", "failed"))
        self.assertTrue(stuck.upload.source_file.storage.exists(stuck.upload.source_file.name))
        new = self.job()
        self.assertEqual(queue_manager.reserve_next()[0], new.upload_id)

    def test_every_owner_reserved_and_trashed_jobs_are_included(self):
        jobs = [self.job(owner=self.user), self.job(token="reserved"),
                self.job("running", token="t", heartbeat=600, deleted=True)]
        done = self.job("completed")
        self.assertEqual(queue_manager.reset_all(self.staff)["cancelled"], 3)
        self.assertEqual([self.state(job)[0] for job in jobs], ["failed"] * 3)
        self.assertEqual(self.state(done)[0], "completed")
        self.assertFalse(queue_manager.occupied_jobs().exists())
        # The message published for the reserved job is ignored when it arrives.
        result = pipeline.process_upload(jobs[1].upload_id, "reserved")
        self.assertEqual(result["status"], "delivery_ignored")

    def test_live_worker_is_asked_to_stop_and_released_if_it_dies(self):
        job = self.job("running", token="t", heartbeat=5)
        self.assertEqual(queue_manager.reset_all(self.staff), {"cancelled": 0, "stopping": 1})
        self.assertEqual((self.state(job)[0], job.last_error), ("running", MARKER))
        self.assertEqual(finish_abandoned(), 0)
        self.assertEqual(finish_abandoned(timezone.now() + timedelta(minutes=2)), 1)
        self.assertEqual(self.state(job)[1], "cancelled_running")

    def run_and_interrupt(self, interrupt):
        job = self.job(token="t")

        def scan(*args, **kwargs):
            interrupt(job)
            return {0: []}

        with patch.object(pipeline, "scan_pdf_barcode_pages", side_effect=scan):
            return job, pipeline.process_upload(job.upload_id, "t")

    def test_reset_stops_a_file_that_is_being_processed(self):
        job, result = self.run_and_interrupt(lambda job: queue_manager.reset_all(self.staff))
        self.assertEqual(result["status"], "cancelled")
        self.assertEqual(self.state(job), ("failed", "cancelled_running", "failed"))
        self.assertEqual(job.upload.documents.count(), 0)

    def test_worker_that_was_silent_too_long_does_not_touch_a_released_job(self):
        def release(job):
            ProcessingJob.objects.filter(pk=job.pk).update(heartbeat_at=timezone.now() - timedelta(hours=1))
            queue_manager.reset_all(self.staff)
            ProcessingJob.objects.filter(pk=job.pk).update(status="queued", stage="queued")

        job, result = self.run_and_interrupt(release)
        self.assertEqual(result["status"], "superseded")
        self.assertEqual(self.state(job)[:2], ("queued", "queued"))

    def test_button_needs_staff_and_confirmation(self):
        job = self.job(owner=self.user)
        url = reverse("task_center")
        self.client.force_login(self.user)
        self.assertNotContains(self.client.get(url), "reset_all")
        self.client.post(url, {"action": "reset_all", "confirm_reset_all": "YES"})
        self.assertEqual(self.state(job)[0], "queued")
        self.client.force_login(self.staff)
        self.assertContains(self.client.get(url), 'value="reset_all"')
        self.client.post(url, {"action": "reset_all"})
        self.assertEqual(self.state(job)[0], "queued")
        response = self.client.post(url, {"action": "reset_all", "confirm_reset_all": "YES"}, follow=True)
        self.assertContains(response, "تم إيقاف 1 ملف")
        self.assertEqual(self.state(job)[0], "failed")
