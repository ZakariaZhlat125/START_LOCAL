from __future__ import annotations

import shutil
import tempfile
import uuid
import zipfile
from pathlib import Path

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.http import FileResponse, Http404, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect
from django.utils import timezone
from django.views.decorators.http import require_GET, require_POST

from apps.audit.models import AuditEvent
from apps.ingestion.models import Upload
from .models import Document


@login_required
def download_document(request, document_id: int):
    document = get_object_or_404(Document, pk=document_id, upload__owner=request.user, upload__deleted_at__isnull=True, is_deleted=False)
    if not document.output_file:
        raise Http404("PDF output is not available")
    try:
        stream = document.output_file.open("rb")
    except (FileNotFoundError, OSError):
        raise Http404("PDF output is missing")
    response = FileResponse(stream, as_attachment=True, filename=document.display_name, content_type="application/pdf")
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
@require_GET
def download_upload_documents_zip(request, upload_id: int):
    """Download every active generated PDF belonging to one owned upload."""
    upload = get_object_or_404(Upload, pk=upload_id, owner=request.user, deleted_at__isnull=True)
    active_documents = upload.documents.filter(is_deleted=False).order_by("ordinal")
    requested_count = active_documents.count()
    documents = active_documents.exclude(output_file="")

    if requested_count == 0 or not documents.exists():
        messages.error(request, "لا توجد مستندات PDF متاحة للتنزيل لهذا الملف حتى الآن.")
        return redirect("upload_detail", upload_id=upload.pk)

    temp_root = Path(settings.PRIVATE_MEDIA_ROOT) / "tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=f"smartarchive_upload_{upload.pk}_",
        suffix=".zip",
        dir=temp_root,
        delete=False,
    ) as temp:
        zip_path = Path(temp.name)

    used_names: set[str] = set()
    included_ids: list[int] = []
    missing_names: list[str] = [
        document.display_name
        for document in active_documents.filter(output_file="").only("document_number", "start_page", "end_page")
    ]
    try:
        with zipfile.ZipFile(
            zip_path,
            mode="w",
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=1,
            allowZip64=True,
        ) as archive:
            for document in documents.iterator(chunk_size=100):
                raw_name = str(document.display_name or f"document_{document.ordinal:04d}.pdf")
                # ZIP members must never contain paths supplied by a filename.
                raw_name = raw_name.replace("\\", "/").split("/")[-1]
                safe_name = "".join(
                    "_" if (ord(char) < 32 or char in '<>:"/\\|?*') else char
                    for char in raw_name
                ).strip(" .")
                if not safe_name:
                    safe_name = f"document_{document.ordinal:04d}.pdf"
                if not safe_name.lower().endswith(".pdf"):
                    safe_name += ".pdf"

                candidate_name = safe_name
                stem = Path(safe_name).stem
                suffix = Path(safe_name).suffix
                duplicate_index = 2
                while candidate_name.casefold() in used_names:
                    candidate_name = f"{stem}_{duplicate_index}{suffix}"
                    duplicate_index += 1
                used_names.add(candidate_name.casefold())

                info = zipfile.ZipInfo(candidate_name)
                info.compress_type = zipfile.ZIP_DEFLATED
                created_at = document.created_at or timezone.now()
                info.date_time = timezone.localtime(created_at).timetuple()[:6]
                try:
                    source = document.output_file.open("rb")
                except (FileNotFoundError, OSError, ValueError):
                    missing_names.append(str(document.display_name))
                    used_names.discard(candidate_name.casefold())
                    continue
                # An I/O failure after ZIP writing starts aborts the whole
                # archive; it must never produce a silently truncated PDF.
                with source:
                    with archive.open(info, mode="w") as target:
                        shutil.copyfileobj(source, target, length=1024 * 1024)
                included_ids.append(document.pk)

            # A small UTF-8 manifest makes partial storage problems visible to
            # the person downloading the archive instead of silently omitting PDFs.
            manifest_lines = [
                "SmartArchive - Upload documents export",
                f"Source file: {upload.original_filename}",
                f"Upload ID: {upload.pk}",
                f"Active documents: {requested_count}",
                f"PDF files included: {len(included_ids)}",
                f"PDF files unavailable: {requested_count - len(included_ids)}",
            ]
            if missing_names:
                manifest_lines.extend(["", "Unavailable files:", *missing_names])
            archive.writestr(
                "EXPORT_README.txt",
                "\ufeff" + "\n".join(manifest_lines) + "\n",
            )

        if not included_ids:
            zip_path.unlink(missing_ok=True)
            messages.error(request, "تعذر العثور على ملفات PDF فعلية لهذا الرفع؛ لم يتم إنشاء ملف ZIP فارغ.")
            return redirect("upload_detail", upload_id=upload.pk)

        archive_size = zip_path.stat().st_size
        AuditEvent.objects.create(
            actor=request.user,
            action="documents.upload_zip_downloaded",
            entity_type="Upload",
            entity_id=str(upload.pk),
            metadata={
                "upload_id": upload.pk,
                "source_filename": upload.original_filename,
                "requested_documents": requested_count,
                "included_documents": len(included_ids),
                "unavailable_documents": requested_count - len(included_ids),
                "format": "zip",
            },
            ip_address=request.META.get("REMOTE_ADDR"),
        )

        def stream_and_cleanup():
            try:
                with zip_path.open("rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        yield chunk
            finally:
                zip_path.unlink(missing_ok=True)

        timestamp = timezone.localtime().strftime("%Y%m%d_%H%M%S")
        filename = f"SmartArchive_Upload_{upload.pk}_{timestamp}.zip"
        response = StreamingHttpResponse(stream_and_cleanup(), content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Content-Length"] = str(archive_size)
        response["X-Content-Type-Options"] = "nosniff"
        response["Cache-Control"] = "private, no-store"
        return response
    except Exception:
        zip_path.unlink(missing_ok=True)
        raise

@login_required
@require_POST
def download_selected(request):
    raw_ids = request.POST.getlist("document_ids")
    ids: list[int] = []
    for value in raw_ids:
        try:
            ids.append(int(value))
        except (TypeError, ValueError):
            continue
    ids = list(dict.fromkeys(ids))
    if not ids:
        messages.warning(request, "حدد مستندًا واحدًا على الأقل للتنزيل.")
        return redirect("document_list")
    if len(ids) > 500:
        messages.error(request, "الحد الأقصى للتنزيل في ملف ZIP واحد هو 500 مستند.")
        return redirect("document_list")

    documents = list(
        Document.objects.filter(pk__in=ids, upload__owner=request.user, upload__deleted_at__isnull=True, is_deleted=False)
        .exclude(output_file="")
        .select_related("upload")
        .order_by("upload_id", "ordinal")
    )
    if not documents:
        messages.error(request, "لم يتم العثور على مستندات متاحة للتنزيل.")
        return redirect("document_list")

    temp_root = settings.PRIVATE_MEDIA_ROOT / "tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(prefix="smartarchive_", suffix=".zip", dir=temp_root, delete=False) as temp:
        zip_path = Path(temp.name)

    used_names: set[str] = set()
    try:
        with zipfile.ZipFile(zip_path, mode="w", compression=zipfile.ZIP_STORED, allowZip64=True) as archive:
            for document in documents:
                base = Path(document.display_name).name
                name = base
                suffix = 2
                while name.casefold() in used_names:
                    stem = Path(base).stem
                    name = f"{stem}_{suffix}.pdf"
                    suffix += 1
                used_names.add(name.casefold())
                info = zipfile.ZipInfo(name)
                info.compress_type = zipfile.ZIP_STORED
                info.date_time = timezone.localtime(document.created_at).timetuple()[:6]
                with document.output_file.open("rb") as source, archive.open(info, "w") as target:
                    shutil.copyfileobj(source, target, length=1024 * 1024)

        archive_size = zip_path.stat().st_size
        AuditEvent.objects.create(
            actor=request.user,
            action="documents.bulk_downloaded",
            entity_type="Document",
            # entity_id is varchar(80); the selected PK list belongs in JSONB.
            entity_id=f"bulk:{uuid.uuid4().hex}",
            metadata={
                "count": len(documents),
                "format": "zip",
                "document_ids": [document.pk for document in documents],
            },
            ip_address=request.META.get("REMOTE_ADDR"),
        )

        def stream_and_cleanup():
            try:
                with open(zip_path, "rb") as stream:
                    while chunk := stream.read(1024 * 1024):
                        yield chunk
            finally:
                zip_path.unlink(missing_ok=True)

        filename = f"SmartArchive_Selected_{timezone.localtime():%Y%m%d_%H%M%S}.zip"
        response = StreamingHttpResponse(stream_and_cleanup(), content_type="application/zip")
        response["Content-Disposition"] = f'attachment; filename="{filename}"'
        response["Content-Length"] = str(archive_size)
        response["X-Content-Type-Options"] = "nosniff"
        return response
    except Exception:
        zip_path.unlink(missing_ok=True)
        raise
