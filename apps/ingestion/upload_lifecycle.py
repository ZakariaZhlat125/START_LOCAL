from __future__ import annotations

import hashlib
import json
import logging
from pathlib import Path
from typing import Iterable

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from .models import ProcessingJob, Upload

logger = logging.getLogger(__name__)


def upload_is_busy(upload: Upload) -> bool:
    """Refuse lifecycle changes while a queued/running worker may touch files."""
    if upload.status in {Upload.Status.QUEUED, Upload.Status.PROCESSING}:
        return True
    try:
        job = upload.processing_job
    except ProcessingJob.DoesNotExist:
        return False
    return job.status in {ProcessingJob.Status.QUEUED, ProcessingJob.Status.RUNNING}


def soft_delete_upload(upload: Upload, *, actor, ip_address: str = "") -> bool:
    """Move an upload and its complete document tree to the upload trash."""
    if upload.deleted_at is not None:
        return False
    if upload_is_busy(upload):
        raise ValueError("لا يمكن حذف عملية رفع ما زالت في قائمة الانتظار أو قيد المعالجة.")

    upload.deleted_at = timezone.now()
    upload.deleted_by = actor
    upload.save(update_fields=["deleted_at", "deleted_by"])
    AuditEvent.objects.create(
        actor=actor,
        action="upload.trashed",
        entity_type="Upload",
        entity_id=str(upload.pk),
        metadata={
            "filename": upload.original_filename,
            "document_count": upload.documents.count(),
            "file_size_bytes": upload.file_size_bytes,
        },
        ip_address=ip_address or None,
    )
    return True


def _collect_upload_storage_targets(upload: Upload) -> list[tuple[object, str]]:
    """Collect exact source/output file objects; never delete a whole directory."""
    expected_prefix = f"uploads/{upload.public_id}/"
    targets: list[tuple[object, str]] = []
    seen: set[tuple[int, str]] = set()

    fields = [upload.source_file]
    fields.extend(
        document.output_file
        for document in upload.documents.only("id", "output_file").iterator(chunk_size=250)
    )
    for field_file in fields:
        name = str(getattr(field_file, "name", "") or "")
        storage = getattr(field_file, "storage", None)
        if not name or storage is None:
            continue
        normalized = name.replace("\\", "/").lstrip("/")
        # Every current SmartArchive source/split PDF is isolated under its
        # upload public UUID. Ignore unexpected legacy paths rather than risk
        # deleting a file outside this upload's storage namespace.
        if not normalized.startswith(expected_prefix) or ".." in normalized.split("/"):
            logger.warning(
                "UPLOAD_PURGE_SKIPPED_UNEXPECTED_STORAGE_PATH upload=%s path=%s",
                upload.pk,
                name,
            )
            continue
        identity = (id(storage), normalized)
        if identity not in seen:
            seen.add(identity)
            targets.append((storage, normalized))
    return targets


def _collect_source_cache_targets(upload: Upload, *, has_other_hash_references: bool) -> list[object]:
    if has_other_hash_references or not upload.sha256 or not upload.total_pages:
        return []
    try:
        from engines.pdf.pipeline import _barcode_cache_identity, _ocr_cache_identity

        cache_root = Path(settings.PRIVATE_MEDIA_ROOT) / "cache"
        def cache_file(kind: str, identity: dict):
            key = hashlib.sha256(
                json.dumps(identity, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()
            return cache_root / kind / f"{key}.json"

        paths = []
        for page_index in range(int(upload.total_pages)):
            path = cache_file("ocr", _ocr_cache_identity(upload.sha256, page_index))
            if path.is_file():
                paths.append(path)
        barcode_path = cache_file(
            "barcode",
            _barcode_cache_identity(upload.sha256, int(upload.total_pages), upload.separator_barcode),
        )
        if barcode_path.is_file():
            paths.append(barcode_path)
        return paths
    except Exception:
        logger.exception("UPLOAD_CACHE_PURGE_PREFLIGHT_FAILED upload=%s", upload.pk)
        return []


def permanently_delete_upload(upload: Upload, *, actor, ip_address: str = "") -> dict:
    """Delete a trashed upload tree from DB, then remove its exact stored PDFs."""
    if upload.deleted_at is None:
        raise ValueError("انقل عملية الرفع إلى سلة المحذوفات قبل حذفها نهائيًا.")
    if upload_is_busy(upload):
        raise ValueError("لا يمكن حذف عملية رفع ما زالت قيد التشغيل.")

    document_count = upload.documents.count()
    filename = upload.original_filename
    upload_id = upload.pk
    targets = _collect_upload_storage_targets(upload)
    has_other_hash_references = bool(
        upload.sha256 and Upload.objects.filter(sha256=upload.sha256).exclude(pk=upload_id).exists()
    )
    cache_targets = _collect_source_cache_targets(
        upload, has_other_hash_references=has_other_hash_references
    )
    AuditEvent.objects.create(
        actor=actor,
        action="upload.permanently_deleted",
        entity_type="Upload",
        entity_id=str(upload_id),
        metadata={
            "filename": filename,
            "document_count": document_count,
            "storage_files_scheduled": len(targets),
            "cache_files_scheduled": len(cache_targets),
            "shared_source_cache_retained": has_other_hash_references,
        },
        ip_address=ip_address or None,
    )
    upload.delete()

    def cleanup_storage_files(
        items: Iterable[tuple[object, str]] = tuple(targets),
        cached_paths: tuple[object, ...] = tuple(cache_targets),
    ) -> None:
        for storage, name in items:
            try:
                storage.delete(name)
            except Exception:
                logger.exception(
                    "UPLOAD_STORAGE_PURGE_FAILED upload=%s path=%s",
                    upload_id,
                    name,
                )
        for path in cached_paths:
            try:
                path.unlink(missing_ok=True)
            except Exception:
                logger.exception("UPLOAD_CACHE_PURGE_FAILED upload=%s path=%s", upload_id, path)

    transaction.on_commit(cleanup_storage_files)
    return {
        "upload_id": upload_id,
        "filename": filename,
        "document_count": document_count,
        "storage_files_scheduled": len(targets),
        "cache_files_scheduled": len(cache_targets),
    }
