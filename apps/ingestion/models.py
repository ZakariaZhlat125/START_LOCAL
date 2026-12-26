from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models

from engines.storage.paths import safe_storage_filename
from .filename_checks import normalize_search_upload_filename, normalize_upload_filename


def source_upload_path(instance: "Upload", filename: str) -> str:
    safe_name = safe_storage_filename(filename)
    return f"uploads/{instance.public_id}/source/{safe_name}"


class Upload(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "في قائمة الانتظار"
        PROCESSING = "processing", "قيد المعالجة"
        COMPLETED = "completed", "مكتمل"
        PARTIAL = "partial", "مكتمل مع ملاحظات"
        FAILED = "failed", "فشل"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    batch_id = models.UUIDField(default=uuid.uuid4, db_index=True, editable=False)
    owner = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="archive_uploads")
    original_filename = models.CharField(max_length=255)
    normalized_filename = models.CharField(max_length=255, blank=True, default="")
    search_normalized_filename = models.CharField(max_length=512, blank=True, default="")
    separator_barcode = models.CharField(max_length=100, blank=True, default="")
    source_file = models.FileField(upload_to=source_upload_path)
    sha256 = models.CharField(max_length=64, blank=True, db_index=True)
    file_size_bytes = models.PositiveBigIntegerField(default=0)
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED, db_index=True)
    total_pages = models.PositiveIntegerField(default=0)
    separator_pages = models.PositiveIntegerField(default=0)
    document_count = models.PositiveIntegerField(default=0)
    error_message = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    deleted_at = models.DateTimeField(null=True, blank=True, db_index=True)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="deleted_smartarchive_uploads",
    )

    class Meta:
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["owner", "status", "-created_at"], name="upload_owner_status_idx"),
            models.Index(fields=["owner", "batch_id"], name="upload_owner_batch_idx"),
            models.Index(fields=["owner", "normalized_filename"], name="upload_owner_name_idx"),
            models.Index(fields=["owner", "deleted_at", "-created_at"], name="upload_owner_trash_idx"),
            models.Index(fields=["owner", "-created_at"], name="upload_owner_created_idx"),
        ]

    def save(self, *args, **kwargs):
        update_fields = kwargs.get("update_fields")
        should_refresh_name = (
            update_fields is None
            or "original_filename" in update_fields
            or "normalized_filename" in update_fields
        )
        if should_refresh_name:
            self.normalized_filename = normalize_upload_filename(self.original_filename)
            self.search_normalized_filename = normalize_search_upload_filename(self.original_filename)
            if update_fields is not None:
                kwargs["update_fields"] = set(update_fields) | {"normalized_filename", "search_normalized_filename"}
        return super().save(*args, **kwargs)

    def __str__(self) -> str:
        return f"{self.original_filename} ({self.public_id})"


class ProcessingJob(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "في الانتظار"
        RUNNING = "running", "قيد التشغيل"
        COMPLETED = "completed", "مكتملة"
        FAILED = "failed", "فاشلة"

    upload = models.OneToOneField(Upload, on_delete=models.CASCADE, related_name="processing_job")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.QUEUED, db_index=True)
    stage = models.CharField(max_length=40, default="queued")
    progress = models.PositiveSmallIntegerField(default=0)
    attempt_count = models.PositiveSmallIntegerField(default=0)
    task_id = models.CharField(max_length=80, blank=True)
    last_error = models.TextField(blank=True)
    phase_metrics = models.JSONField(default=dict, blank=True)
    elapsed_ms = models.PositiveBigIntegerField(default=0)
    pages_per_second = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    documents_per_minute = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True)
    started_at = models.DateTimeField(null=True, blank=True)
    heartbeat_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def stage_label(self) -> str:
        return {
            "queued": "في قائمة الانتظار",
            "validating": "فحص الملف والتحقق منه",
            "barcode_scan": "اكتشاف صفحات الفصل",
            "splitting_and_ocr": "تقسيم المستندات والتعرف الضوئي",
            "completed": "اكتملت المعالجة",
            "failed": "تعذرت المعالجة",
            "enqueue_failed": "تعذر إرسال المهمة إلى قائمة التشغيل",
        }.get(self.stage, self.stage or "—")

    class Meta:
        indexes = [models.Index(fields=["status", "updated_at"], name="job_status_updated_idx")]

    def __str__(self) -> str:
        return f"Job for upload {self.upload_id}: {self.status}"
