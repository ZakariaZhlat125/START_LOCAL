from __future__ import annotations

import logging
import shutil
import tempfile
import unicodedata
import uuid
import zipfile
from datetime import datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Iterable

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.utils.dateparse import parse_date, parse_time
from django.db.models import Count, Q
from django.http import Http404, StreamingHttpResponse
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.audit.models import AuditEvent
from apps.documents.models import Document
from .models import Upload

logger = logging.getLogger(__name__)

DEFAULT_MAX_SELECTED_UPLOADS = 150
DEFAULT_MAX_DOCUMENTS = 6000
DEFAULT_MAX_EXPORT_BYTES = 15 * 1024**3
DEFAULT_DISK_RESERVE_BYTES = 512 * 1024**2
PAGE_SIZE = 100


def _safe_archive_stem(value: str, *, max_length: int = 80) -> str:
    """Return a portable, traversal-safe filename stem while retaining Arabic."""
    value = unicodedata.normalize("NFKC", str(value or ""))
    value = value.replace("\\", "/").split("/")[-1]
    value = Path(value).stem
    chars = []
    for char in value:
        category = unicodedata.category(char)
        if char.isalnum() or char in "-_ ":
            chars.append(char)
        elif category.startswith("M"):
            chars.append(char)
        else:
            chars.append("_")
    result = "".join(chars).strip(" ._-_")
    while "__" in result:
        result = result.replace("__", "_")
    return (result or "upload")[:max_length]


def _safe_pdf_name(document: Document) -> str:
    raw = getattr(document, "display_name", "") or ""
    if not raw and document.output_file:
        raw = Path(str(document.output_file.name).replace("\\", "/")).name
    raw = Path(str(raw).replace("\\", "/")).name
    raw = unicodedata.normalize("NFKC", raw).strip(" .")
    if not raw:
        raw = f"REVIEW_{document.ordinal:04d}.pdf"
    if not raw.casefold().endswith(".pdf"):
        raw += ".pdf"
    # Replace characters forbidden by Windows and remove control characters.
    safe_chars = []
    for char in raw:
        if char in '<>:\"/\\|?*' or unicodedata.category(char).startswith("C"):
            safe_chars.append("_")
        else:
            safe_chars.append(char)
    raw = "".join(safe_chars).strip(" .") or f"REVIEW_{document.ordinal:04d}.pdf"
    stem = Path(raw).stem.upper()
    if stem in {"CON", "PRN", "AUX", "NUL"} or stem in {f"COM{i}" for i in range(1, 10)} or stem in {f"LPT{i}" for i in range(1, 10)}:
        raw = f"_{raw}"
    # ZIP member names must not contain a path, even for unusual display names.
    return raw[:180]


def _unique_name(name: str, used: set[str]) -> str:
    candidate = name
    counter = 2
    while candidate.casefold() in used:
        stem = Path(name).stem
        candidate = f"{stem}_{counter}.pdf"
        counter += 1
    used.add(candidate.casefold())
    return candidate


@login_required
def upload_list(request):
    """Owner-scoped upload archive with date/time, size, status and ordering filters."""
    queryset = Upload.objects.filter(
        owner=request.user,
        deleted_at__isnull=True,
    ).annotate(
        active_document_count=Count(
            "documents",
            filter=Q(documents__is_deleted=False),
            distinct=True,
        )
    )

    query = request.GET.get("q", "").strip()[:180]
    if query:
        from .filename_checks import normalize_search_upload_filename
        normalized_query = normalize_search_upload_filename(query)
        search_filter = Q(original_filename__icontains=query)
        if normalized_query:
            search_filter |= Q(search_normalized_filename__icontains=normalized_query)
        queryset = queryset.filter(search_filter)

    status_filter = request.GET.get("status", "").strip()
    valid_statuses = {value for value, _label in Upload.Status.choices}
    if status_filter in valid_statuses:
        queryset = queryset.filter(status=status_filter)
    else:
        status_filter = ""

    date_from_raw = request.GET.get("date_from", "").strip()[:10]
    date_to_raw = request.GET.get("date_to", "").strip()[:10]
    date_from = parse_date(date_from_raw) if date_from_raw else None
    date_to = parse_date(date_to_raw) if date_to_raw else None
    if date_from:
        local_start = timezone.make_aware(datetime.combine(date_from, time.min))
        queryset = queryset.filter(created_at__gte=local_start)
    else:
        date_from_raw = ""
    if date_to:
        local_end_exclusive = timezone.make_aware(datetime.combine(date_to + timedelta(days=1), time.min))
        queryset = queryset.filter(created_at__lt=local_end_exclusive)
    else:
        date_to_raw = ""

    time_from_raw = request.GET.get("time_from", "").strip()[:5]
    time_to_raw = request.GET.get("time_to", "").strip()[:5]
    time_from = parse_time(time_from_raw) if time_from_raw else None
    time_to = parse_time(time_to_raw) if time_to_raw else None
    if not time_from:
        time_from_raw = ""
    if not time_to:
        time_to_raw = ""
    if time_from and time_to:
        if time_from <= time_to:
            queryset = queryset.filter(created_at__time__gte=time_from, created_at__time__lte=time_to)
        else:
            # A clock-time interval may cross midnight (for example 22:00–02:00).
            queryset = queryset.filter(Q(created_at__time__gte=time_from) | Q(created_at__time__lte=time_to))
    elif time_from:
        queryset = queryset.filter(created_at__time__gte=time_from)
    elif time_to:
        queryset = queryset.filter(created_at__time__lte=time_to)
    else:
        time_from_raw = time_to_raw = ""

    def parse_size(raw: str):
        try:
            value = Decimal(raw.strip())
            if not value.is_finite() or value < 0 or value > Decimal("1048576"):
                return None
            return int(value * Decimal(1024 * 1024))
        except (InvalidOperation, AttributeError, ValueError):
            return None

    min_size_raw = request.GET.get("min_mb", "").strip()[:16]
    max_size_raw = request.GET.get("max_mb", "").strip()[:16]
    min_size = parse_size(min_size_raw) if min_size_raw else None
    max_size = parse_size(max_size_raw) if max_size_raw else None
    if min_size is not None:
        queryset = queryset.filter(file_size_bytes__gte=min_size)
    else:
        min_size_raw = ""
    if max_size is not None:
        queryset = queryset.filter(file_size_bytes__lte=max_size)
    else:
        max_size_raw = ""

    has_documents = request.GET.get("has_documents", "").strip()
    if has_documents == "yes":
        queryset = queryset.filter(active_document_count__gt=0)
    elif has_documents == "no":
        queryset = queryset.filter(active_document_count=0)
    else:
        has_documents = ""

    order = request.GET.get("order", "newest").strip()
    orderings = {
        "newest": ("-created_at", "-pk"),
        "oldest": ("created_at", "pk"),
        "name_asc": ("original_filename", "-created_at", "-pk"),
        "name_desc": ("-original_filename", "-created_at", "-pk"),
        "largest": ("-file_size_bytes", "-created_at", "-pk"),
        "smallest": ("file_size_bytes", "-created_at", "-pk"),
        "most_documents": ("-active_document_count", "-created_at", "-pk"),
    }
    if order not in orderings:
        order = "newest"

    total_uploads = queryset.count()
    page_obj = Paginator(
        queryset.order_by(*orderings[order]), PAGE_SIZE
    ).get_page(request.GET.get("page"))
    filter_query = request.GET.copy()
    filter_query.pop("page", None)

    return render(request, "ingestion/upload_list.html", {
        "page_obj": page_obj,
        "query": query,
        "status_filter": status_filter,
        "status_options": Upload.Status.choices,
        "date_from": date_from_raw,
        "date_to": date_to_raw,
        "time_from": time_from_raw,
        "time_to": time_to_raw,
        "min_mb": min_size_raw,
        "max_mb": max_size_raw,
        "has_documents": has_documents,
        "order_filter": order,
        "total_uploads": total_uploads,
        "filter_query": filter_query.urlencode(),
        "max_selected_uploads": getattr(
            settings, "SMARTARCHIVE_BULK_UPLOAD_MAX_UPLOADS", DEFAULT_MAX_SELECTED_UPLOADS
        ),
    })


def _parse_upload_ids(raw_values: Iterable[str]) -> list[int]:
    parsed: list[int] = []
    for raw in raw_values:
        raw = str(raw).strip()
        if not raw or not raw.isdecimal():
            continue
        parsed.append(int(raw))
    return list(dict.fromkeys(parsed))


def _storage_size(document: Document) -> int | None:
    if not document.output_file or not document.output_file.name:
        return None
    try:
        if not document.output_file.storage.exists(document.output_file.name):
            return None
        return int(document.output_file.size)
    except (OSError, ValueError, TypeError):
        return None


def _document_queryset(upload: Upload):
    return upload.documents.filter(is_deleted=False).order_by("ordinal", "pk")


@login_required
@require_POST
def download_selected_uploads_zip(request):
    """Download multiple uploads as one ZIP containing one child ZIP per upload."""
    raw_ids = request.POST.getlist("upload_ids")
    upload_ids = _parse_upload_ids(raw_ids)
    if not upload_ids:
        messages.warning(request, "حدد عملية رفع واحدة على الأقل للتنزيل.")
        return redirect("upload_list")

    max_uploads = int(getattr(
        settings, "SMARTARCHIVE_BULK_UPLOAD_MAX_UPLOADS", DEFAULT_MAX_SELECTED_UPLOADS
    ))
    max_documents = int(getattr(
        settings, "SMARTARCHIVE_BULK_UPLOAD_MAX_DOCUMENTS", DEFAULT_MAX_DOCUMENTS
    ))
    max_export_bytes = int(getattr(
        settings, "SMARTARCHIVE_BULK_UPLOAD_MAX_BYTES", DEFAULT_MAX_EXPORT_BYTES
    ))
    if len(upload_ids) > max_uploads:
        messages.error(request, f"الحد الأقصى في عملية التنزيل الواحدة هو {max_uploads} عملية رفع.")
        return redirect("upload_list")

    uploads = list(
        Upload.objects.filter(owner=request.user, deleted_at__isnull=True, pk__in=upload_ids)
        .order_by("created_at", "pk")
    )
    # Do not silently omit IDs outside the current user's ownership scope.
    if len(uploads) != len(upload_ids):
        raise Http404("One or more selected uploads are unavailable.")

    finished_states = {Upload.Status.COMPLETED, Upload.Status.PARTIAL}
    unfinished = [upload for upload in uploads if upload.status not in finished_states]
    if unfinished:
        messages.error(
            request,
            "لا يمكن تنزيل المجموعة قبل اكتمال معالجة جميع الملفات المحددة. "
            "أزل الملفات قيد المعالجة أو الفاشلة ثم أعد المحاولة.",
        )
        return redirect("upload_list")

    total_documents = sum(_document_queryset(upload).count() for upload in uploads)
    if total_documents > max_documents:
        messages.error(
            request,
            f"تحتوي الملفات المحددة على {total_documents} مستندًا؛ "
            f"الحد الأقصى للمجموعة الواحدة هو {max_documents}. قسّم الاختيار إلى مجموعات أصغر.",
        )
        return redirect("upload_list")

    temp_root = Path(settings.PRIVATE_MEDIA_ROOT) / "tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    disk_free = shutil.disk_usage(temp_root).free
    estimated_bytes = 0
    missing_preflight = 0
    preflight_unavailable_ids: set[int] = set()
    for upload in uploads:
        for document in _document_queryset(upload).iterator(chunk_size=200):
            size = _storage_size(document)
            if size is None:
                missing_preflight += 1
                preflight_unavailable_ids.add(document.pk)
            else:
                estimated_bytes += size

    if estimated_bytes > max_export_bytes:
        messages.error(
            request,
            f"الحجم التقديري للتنزيل {estimated_bytes / 1024**3:.2f} GB "
            f"ويتجاوز الحد المسموح {max_export_bytes / 1024**3:.2f} GB. "
            "قسّم الملفات المحددة إلى مجموعات أصغر.",
        )
        return redirect("upload_list")

    reserve_bytes = int(getattr(
        settings, "SMARTARCHIVE_BULK_UPLOAD_DISK_RESERVE_BYTES", DEFAULT_DISK_RESERVE_BYTES
    ))
    if estimated_bytes + reserve_bytes > disk_free:
        messages.error(
            request,
            "المساحة الحرة في مجلد التخزين المؤقت لا تكفي لإنشاء الأرشيف بأمان. "
            "حرّر مساحة أو قلّل عدد الملفات المحددة.",
        )
        return redirect("upload_list")

    with tempfile.NamedTemporaryFile(
        prefix="smartarchive_upload_group_", suffix=".zip", dir=temp_root, delete=False
    ) as outer_temp:
        outer_path = Path(outer_temp.name)

    batch_id = uuid.uuid4().hex
    summaries: list[str] = []
    all_included = 0
    all_unavailable = 0
    child_paths: list[Path] = []

    try:
        with zipfile.ZipFile(
            outer_path, mode="w", compression=zipfile.ZIP_STORED, allowZip64=True
        ) as outer:
            for upload in uploads:
                inner_temp = tempfile.NamedTemporaryFile(
                    prefix=f"smartarchive_upload_{upload.pk}_", suffix=".zip",
                    dir=temp_root, delete=False,
                )
                inner_path = Path(inner_temp.name)
                inner_temp.close()
                child_paths.append(inner_path)

                included_names: set[str] = set()
                included_count = 0
                unavailable: list[str] = []
                active_count = _document_queryset(upload).count()

                with zipfile.ZipFile(
                    inner_path, mode="w", compression=zipfile.ZIP_STORED, allowZip64=True
                ) as inner:
                    for document in _document_queryset(upload).iterator(chunk_size=100):
                        if not document.output_file or not document.output_file.name:
                            unavailable.append(f"{document.display_name}: لا يوجد ملف PDF مرتبط بالسجل")
                            continue
                        if document.pk in preflight_unavailable_ids:
                            unavailable.append(f"{document.display_name}: تعذر التحقق من وجود الملف وحجمه قبل التصدير")
                            continue

                        try:
                            if not document.output_file.storage.exists(document.output_file.name):
                                unavailable.append(f"{document.display_name}: ملف PDF غير موجود في التخزين")
                                continue
                            source = document.output_file.open("rb")
                        except (FileNotFoundError, OSError):
                            unavailable.append(f"{document.display_name}: تعذر فتح ملف PDF")
                            continue

                        member_name = _unique_name(_safe_pdf_name(document), included_names)
                        created_at = timezone.localtime(document.created_at)
                        zip_info = zipfile.ZipInfo(member_name)
                        zip_info.date_time = (
                            max(1980, created_at.year), created_at.month, created_at.day,
                            created_at.hour, created_at.minute, created_at.second,
                        )
                        zip_info.compress_type = zipfile.ZIP_STORED
                        with source:
                            with inner.open(zip_info, "w") as target:
                                shutil.copyfileobj(source, target, length=1024 * 1024)
                        included_count += 1

                    manifest_lines = [
                        "SmartArchive - تقرير تصدير عملية رفع",
                        f"Upload ID: {upload.pk}",
                        f"Source filename: {upload.original_filename}",
                        f"Processing status: {upload.get_status_display()}",
                        f"Active document records: {active_count}",
                        f"PDF files included: {included_count}",
                        f"PDF files unavailable: {len(unavailable)}",
                        "",
                        "Unavailable files:",
                        *(unavailable or ["None"]),
                        "",
                        "Only active documents are included. Deleted documents are excluded.",
                    ]
                    inner.writestr(
                        "EXPORT_README.txt",
                        "\n".join(manifest_lines).encode("utf-8-sig"),
                    )

                child_name = f"Upload_{upload.pk}_{_safe_archive_stem(upload.original_filename)}.zip"
                outer.write(inner_path, arcname=child_name)
                all_included += included_count
                all_unavailable += len(unavailable)
                summaries.append(
                    f"{child_name} | Upload ID: {upload.pk} | "
                    f"PDF included: {included_count} | unavailable: {len(unavailable)}"
                )
                inner_path.unlink(missing_ok=True)
                child_paths.remove(inner_path)

            outer_manifest = [
                "SmartArchive - Multi-upload export",
                f"Export batch: {batch_id}",
                f"Selected uploads: {len(uploads)}",
                f"Inner ZIP archives created: {len(uploads)}",
                f"PDF files included: {all_included}",
                f"PDF files unavailable: {all_unavailable}",
                f"Preflight files unavailable: {missing_preflight}",
                "",
                "One ZIP archive is provided for each selected upload:",
                *summaries,
                "",
                "Each inner ZIP contains only the active documents belonging to its upload, plus its own EXPORT_README.txt.",
                "Deleted documents are excluded. Missing files are reported, not silently represented as included.",
            ]
            outer.writestr(
                "EXPORT_README.txt",
                "\n".join(outer_manifest).encode("utf-8-sig"),
            )

        archive_size = outer_path.stat().st_size
        AuditEvent.objects.create(
            actor=request.user,
            action="uploads.bulk_documents_downloaded",
            entity_type="Upload",
            entity_id=f"bulk:{batch_id}",
            metadata={
                "upload_ids": [upload.pk for upload in uploads],
                "upload_count": len(uploads),
                "document_count": all_included,
                "unavailable_count": all_unavailable,
                "format": "nested_zip",
            },
            ip_address=request.META.get("REMOTE_ADDR"),
        )

        def stream_and_cleanup():
            try:
                with outer_path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        yield chunk
            finally:
                outer_path.unlink(missing_ok=True)

        filename = f"SmartArchive_Uploads_{timezone.localtime():%Y%m%d_%H%M%S}.zip"
        response = StreamingHttpResponse(stream_and_cleanup(), content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Content-Length"] = str(archive_size)
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        response["X-Export-Upload-Count"] = str(len(uploads))
        response["X-Export-Document-Count"] = str(all_included)
        response["X-Export-Unavailable-Count"] = str(all_unavailable)
        return response
    except Exception:
        outer_path.unlink(missing_ok=True)
        for child_path in child_paths:
            child_path.unlink(missing_ok=True)
        logger.exception("Multi-upload ZIP export failed for user %s", request.user.pk)
        messages.error(
            request,
            "تعذر إنشاء أرشيف التنزيل. لم يتم إرسال ملف ناقص؛ راجع سجل التطبيق أو جرّب مجموعة أصغر.",
        )
        return redirect("upload_list")
