from __future__ import annotations

import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Count, F, Q, Sum
from django.http import FileResponse, Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.http import require_POST
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.documents.models import Document
from apps.quality.models import DocumentQualityReport
from apps.review.models import ReviewDecision
from .forms import UploadForm
from .constants import ANY_BARCODE_MODE, SINGLE_DOCUMENT_MODE, SPLIT_ONLY_MODE, UPLOAD_MODES
from .filename_checks import find_duplicate_upload_names, normalize_upload_filename, public_duplicate_report
from .naming_refresh import refresh_upload_naming_from_saved_ocr
from .models import ProcessingJob, Upload

logger = logging.getLogger(__name__)


def _enqueue_uploads(upload_ids: tuple[int, ...] | list[int]) -> None:
    """Queue each file using a persisted delivery identity."""
    from apps.processing.task_manager import dispatch_uploads
    dispatch_uploads(upload_ids)


@login_required
def dashboard(request):
    owner_uploads = Upload.objects.filter(owner=request.user, deleted_at__isnull=True)
    owner_documents = Document.objects.filter(upload__owner=request.user, upload__deleted_at__isnull=True, is_deleted=False)
    recent_uploads = owner_uploads.order_by("-created_at")[:10]
    recent_jobs = ProcessingJob.objects.filter(upload__owner=request.user, upload__deleted_at__isnull=True).select_related("upload").order_by("-updated_at")[:8]
    # One aggregate per table replaces several independent COUNT queries.
    upload_stats = owner_uploads.aggregate(
        total=Count("id"),
        total_storage_bytes=Sum("file_size_bytes"),
        completed=Count("id", filter=Q(status=Upload.Status.COMPLETED)),
        processing=Count("id", filter=Q(status=Upload.Status.PROCESSING)),
        queued=Count("id", filter=Q(status=Upload.Status.QUEUED)),
        failed=Count("id", filter=Q(status=Upload.Status.FAILED)),
    )
    document_stats = owner_documents.aggregate(
        total=Count("id"),
        pending_review=Count("id", filter=Q(review_required=True)),
        identified=Count("id", filter=Q(status__in=[Document.Status.IDENTIFIED, Document.Status.REVIEWED])),
    )
    recent_completed = ProcessingJob.objects.filter(
        upload__owner=request.user, upload__deleted_at__isnull=True, status=ProcessingJob.Status.COMPLETED
    ).select_related("upload").order_by("-finished_at").first()

    # 30-day automation ratio: automatically finalized vs. explicitly human-reviewed.
    # This is an operational metric, not an OCR accuracy score.
    naming_since = timezone.now() - timedelta(days=30)
    naming_window = owner_documents.filter(created_at__gte=naming_since)
    naming_stats = naming_window.exclude(status=Document.Status.PROCESSING).aggregate(
        automatic=Count("id", filter=Q(
            status=Document.Status.IDENTIFIED, review_required=False, document_number__gt="",
        )),
        human_reviewed=Count("id", filter=Q(
            status=Document.Status.REVIEWED, review_required=False, document_number__gt="",
        )),
        waiting=Count("id", filter=Q(review_required=True)),
    )
    automatic_names = naming_stats["automatic"] or 0
    human_names = naming_stats["human_reviewed"] or 0
    waiting_names = naming_stats["waiting"] or 0
    finalized_names = automatic_names + human_names
    naming_automation_rate = round(100 * automatic_names / finalized_names, 1) if finalized_names else 0.0
    naming_human_rate = round(100 * human_names / finalized_names, 1) if finalized_names else 0.0
    manual_edit_documents = ReviewDecision.objects.filter(
        document__upload__owner=request.user,
        document__upload__deleted_at__isnull=True,
        document__is_deleted=False,
        created_at__gte=naming_since,
        decision="manual_edit",
    ).exclude(previous_number=F("approved_number")).values("document_id").distinct().count()

    context = {
        "uploads": recent_uploads,
        "recent_jobs": recent_jobs,
        "total_uploads": upload_stats["total"],
        "total_documents": document_stats["total"],
        "pending_review": document_stats["pending_review"],
        "identified_documents": document_stats["identified"],
        "completed_uploads": upload_stats["completed"],
        "processing_uploads": upload_stats["processing"],
        "queued_uploads": upload_stats["queued"],
        "failed_uploads": upload_stats["failed"],
        "total_storage_bytes": upload_stats["total_storage_bytes"] or 0,
        "recent_completed_job": recent_completed,
        "naming_automation_rate": naming_automation_rate,
        "naming_human_rate": naming_human_rate,
        "naming_manual_edit_count": manual_edit_documents,
        "naming_automatic_count": automatic_names,
        "naming_human_count": human_names,
        "naming_waiting_count": waiting_names,
        "naming_finalized_count": finalized_names,
        "document_type_counts": list(
            owner_documents.values("document_type").annotate(total=Count("id")).order_by("-total")[:6]
        ),
    }
    return render(request, "ingestion/dashboard.html", context)


@login_required
@transaction.atomic
def upload_pdf(request):
    duplicate_uploads: list[dict] = []
    if request.method == "POST":
        form = UploadForm(request.POST, request.FILES)
        if form.is_valid():
            files = form.cleaned_data["source_files"]
            duplicate_uploads = find_duplicate_upload_names(
                request.user, [uploaded_file.name for uploaded_file in files]
            )
            duplicate_names_confirmed = request.POST.get("confirm_duplicate_upload") == "1"
            if duplicate_uploads and not duplicate_names_confirmed:
                form.add_error(
                    None,
                    "تم اكتشاف أسماء سبق رفعها أو مكررة داخل الدفعة. راجع التنبيه وأعد تحديد الملفات ثم أكد المتابعة.",
                )
            else:
                batch_id = uuid.uuid4()
                separator_mode = form.cleaned_data["separator_mode"]
                if separator_mode in UPLOAD_MODES:
                    separator_barcode = UPLOAD_MODES[separator_mode]
                else:
                    separator_barcode = (form.cleaned_data.get("separator_barcode") or settings.SEPARATOR_BARCODE or "").strip()[:100]
                duplicate_keys = {item["_normalized_name"] for item in duplicate_uploads}
                created_uploads: list[Upload] = []
                for uploaded_file in files:
                    upload = Upload.objects.create(
                        owner=request.user,
                        batch_id=batch_id,
                        original_filename=uploaded_file.name[:255],
                        separator_barcode=separator_barcode,
                        source_file=uploaded_file,
                        file_size_bytes=int(uploaded_file.size or 0),
                        status=Upload.Status.QUEUED,
                    )
                    ProcessingJob.objects.create(upload=upload)
                    duplicate_confirmed_for_file = (
                        duplicate_names_confirmed
                        and normalize_upload_filename(upload.original_filename) in duplicate_keys
                    )
                    AuditEvent.objects.create(
                        actor=request.user,
                        action="upload.created",
                        entity_type="Upload",
                        entity_id=str(upload.pk),
                        metadata={
                            "filename": upload.original_filename,
                            "size": upload.file_size_bytes,
                            "batch_id": str(batch_id),
                            "duplicate_name_confirmed": duplicate_confirmed_for_file,
                            "separator_mode": separator_mode,
                        },
                        ip_address=request.META.get("REMOTE_ADDR"),
                    )
                    created_uploads.append(upload)

                ids = tuple(upload.pk for upload in created_uploads)
                transaction.on_commit(lambda upload_ids=ids: _enqueue_uploads(upload_ids))
                duplicate_count = len(duplicate_uploads)
                if duplicate_count:
                    messages.warning(
                        request,
                        f"تم استلام {len(created_uploads)} ملفًا. تم تأكيد رفع {duplicate_count} اسمًا مكررًا كنسخ منفصلة.",
                    )
                else:
                    messages.success(
                        request,
                        f"تم استلام {len(created_uploads)} ملفًا في دفعة واحدة وبدء تجهيزها للمعالجة.",
                    )
                return redirect("upload_detail", upload_id=created_uploads[0].pk)
    else:
        form = UploadForm(initial={"separator_barcode": settings.SEPARATOR_BARCODE})
    return render(request, "ingestion/upload.html", {
        "form": form,
        "duplicate_uploads": public_duplicate_report(duplicate_uploads),
        "max_upload_size_mb": settings.MAX_UPLOAD_SIZE_MB,
        "max_batch_files": getattr(settings, "MAX_BATCH_FILES", 25),
        "max_batch_size_mb": getattr(settings, "MAX_BATCH_SIZE_MB", 2048),
        "default_separator_barcode": settings.SEPARATOR_BARCODE,
    })


@login_required
@require_POST
def check_duplicate_upload_names(request):
    """Preflight filename check; it does not upload or persist file contents."""
    filenames = request.POST.getlist("filenames")
    max_files = int(getattr(settings, "MAX_BATCH_FILES", 25))
    if len(filenames) > max_files:
        return JsonResponse({"error": f"يمكن فحص حتى {max_files} ملفًا في المرة الواحدة."}, status=400)
    safe_names = [str(name).replace("\\", "/").rsplit("/", 1)[-1][:255] for name in filenames if str(name).strip()]
    duplicates = find_duplicate_upload_names(request.user, safe_names)
    response = JsonResponse({"duplicates": public_duplicate_report(duplicates)})
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
def upload_detail(request, upload_id: int):
    upload = get_object_or_404(Upload, pk=upload_id, owner=request.user, deleted_at__isnull=True)
    job = ProcessingJob.objects.filter(upload=upload).first()
    documents = upload.documents.filter(is_deleted=False).order_by("ordinal")
    batch_uploads = list(Upload.objects.filter(owner=request.user, batch_id=upload.batch_id, deleted_at__isnull=True).order_by("created_at"))
    quality_counts = {
        item["overall_status"]: item["total"]
        for item in DocumentQualityReport.objects.filter(
            document__upload=upload, document__is_deleted=False
        ).values("overall_status").annotate(total=Count("id"))
    }
    quality_summary = {
        "total": sum(quality_counts.values()),
        "verified": quality_counts.get(DocumentQualityReport.OverallStatus.VERIFIED, 0),
        "warning": quality_counts.get(DocumentQualityReport.OverallStatus.WARNING, 0),
        "review": quality_counts.get(DocumentQualityReport.OverallStatus.REVIEW, 0),
        "failed": quality_counts.get(DocumentQualityReport.OverallStatus.FAILED, 0),
    }
    return render(request, "ingestion/upload_detail.html", {
        "upload": upload,
        "job": job,
        "documents": documents,
        "batch_uploads": batch_uploads,
        "is_batch": len(batch_uploads) > 1,
        "quality_summary": quality_summary,
        "default_separator_barcode": settings.SEPARATOR_BARCODE,
        "is_any_barcode_mode": upload.separator_barcode == ANY_BARCODE_MODE,
        "is_split_only_mode": upload.separator_barcode == SPLIT_ONLY_MODE,
        "is_single_document_mode": upload.separator_barcode == SINGLE_DOCUMENT_MODE,
        "display_separator_barcode": "" if upload.separator_barcode in UPLOAD_MODES.values() else (upload.separator_barcode or settings.SEPARATOR_BARCODE),
    })


@login_required
def download_source(request, upload_id: int):
    upload = get_object_or_404(Upload, pk=upload_id, owner=request.user, deleted_at__isnull=True)
    if not upload.source_file:
        raise Http404("Source PDF is unavailable")
    try:
        stream = upload.source_file.open("rb")
    except (FileNotFoundError, OSError):
        raise Http404("Source PDF is missing")
    response = FileResponse(
        stream,
        as_attachment=True,
        filename=upload.original_filename,
        content_type="application/pdf",
    )
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response


@login_required
@require_POST
@transaction.atomic
def retry_upload(request, upload_id: int):
    upload = get_object_or_404(
        Upload.objects.select_for_update(),
        pk=upload_id,
        owner=request.user,
        deleted_at__isnull=True,
    )
    job = get_object_or_404(ProcessingJob.objects.select_for_update(), upload=upload)
    if job.status != ProcessingJob.Status.FAILED:
        messages.warning(request, "يمكن إعادة تشغيل الملفات التي فشلت معالجتها فقط.")
        return redirect("upload_detail", upload_id=upload.pk)

    separator_mode = request.POST.get("separator_mode")
    if separator_mode in UPLOAD_MODES:
        upload.separator_barcode = UPLOAD_MODES[separator_mode]
        upload.save(update_fields=["separator_barcode"])
    elif separator_mode == "barcode":
        posted_barcode = request.POST.get("separator_barcode", "").strip()[:100]
        upload.separator_barcode = posted_barcode or settings.SEPARATOR_BARCODE or ""
        upload.save(update_fields=["separator_barcode"])
    elif request.POST.get("separator_barcode") is not None:
        # Preserve the older retry form contract for already-open browser tabs.
        upload.separator_barcode = request.POST.get("separator_barcode", "").strip()[:100]
        upload.save(update_fields=["separator_barcode"])
    job.status = ProcessingJob.Status.QUEUED
    job.stage = "queued"
    job.progress = 0
    job.last_error = ""
    job.task_id = ""
    job.finished_at = None
    job.heartbeat_at = None
    job.save(update_fields=[
        "status", "stage", "progress", "last_error", "task_id",
        "finished_at", "heartbeat_at", "updated_at",
    ])
    upload.status = Upload.Status.QUEUED
    upload.error_message = ""
    upload.finished_at = None
    upload.save(update_fields=["status", "error_message", "finished_at"])
    AuditEvent.objects.create(
        actor=request.user,
        action="upload.retry_requested",
        entity_type="Upload",
        entity_id=str(upload.pk),
        ip_address=request.META.get("REMOTE_ADDR"),
    )
    transaction.on_commit(lambda upload_id=upload.pk: _enqueue_uploads((upload_id,)))
    messages.success(request, "تمت إعادة إضافة الملف إلى قائمة المعالجة.")
    return redirect("upload_detail", upload_id=upload.pk)

@login_required
@require_POST
def refresh_saved_naming(request, upload_id: int):
    """Refresh naming from stored OCR text only; never reprocess PDF pages."""
    upload = get_object_or_404(Upload, pk=upload_id, owner=request.user, deleted_at__isnull=True)
    try:
        result = refresh_upload_naming_from_saved_ocr(
            upload.pk,
            actor=request.user,
            ip_address=request.META.get("REMOTE_ADDR", ""),
        )
    except ValueError as exc:
        messages.warning(request, str(exc))
        return redirect("upload_detail", upload_id=upload.pk)
    except Exception:
        logger.exception("Saved OCR naming refresh failed for upload=%s", upload.pk)
        messages.error(request, "تعذر تحديث التسمية. لم تتم إعادة OCR أو تعديل ملفات PDF.")
        return redirect("upload_detail", upload_id=upload.pk)

    messages.success(
        request,
        "تم تحديث التسمية من نتائج OCR المحفوظة دون إعادة قراءة الصفحات أو تغيير ملفات PDF. "
        f"اعتماد آلي: {result.get('auto_approved', 0)} · "
        f"متبقي للمراجعة: {result.get('remaining_review', 0)}.",
    )
    return redirect("upload_detail", upload_id=upload.pk)
