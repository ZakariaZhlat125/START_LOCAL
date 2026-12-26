from __future__ import annotations

from django.conf import settings
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.audit.models import AuditEvent
from .models import Upload
from .upload_lifecycle import permanently_delete_upload, soft_delete_upload, upload_is_busy

DEFAULT_MAX_SELECTED_UPLOADS = 150
PAGE_SIZE = 50


def _parse_ids(values) -> list[int]:
    ids = []
    for value in values:
        text = str(value or "").strip()
        if text.isdecimal():
            ids.append(int(text))
    return list(dict.fromkeys(ids))


def _max_selected() -> int:
    try:
        value = int(getattr(settings, "SMARTARCHIVE_BULK_UPLOAD_MAX_UPLOADS", DEFAULT_MAX_SELECTED_UPLOADS))
    except (TypeError, ValueError):
        value = DEFAULT_MAX_SELECTED_UPLOADS
    return max(1, min(value, 1000))


def _owned_uploads_for_update(request, ids: list[int], *, trashed: bool):
    # processing_job is a nullable reverse OneToOne relation. PostgreSQL
    # cannot apply FOR UPDATE to the nullable side of its LEFT OUTER JOIN;
    # lock only Upload rows while still selecting the job for busy checks.
    queryset = Upload.objects.select_for_update(of=("self",)).filter(
        owner=request.user,
        pk__in=ids,
        deleted_at__isnull=not trashed,
    ).select_related("processing_job")
    uploads = list(queryset.order_by("pk"))
    if len(uploads) != len(ids):
        # Do not reveal whether an unavailable ID belongs to another account.
        raise Http404("One or more uploads are unavailable.")
    return uploads


def _check_bulk_ids(request, ids: list[int], *, empty_message: str) -> bool:
    if not ids:
        messages.warning(request, empty_message)
        return False
    if len(ids) > _max_selected():
        messages.error(request, f"الحد الأقصى في العملية الواحدة هو {_max_selected()} عملية رفع.")
        return False
    return True


@login_required
@require_POST
@transaction.atomic
def delete_upload(request, upload_id: int):
    upload = get_object_or_404(
        # Lock Upload only; processing_job may be absent (nullable reverse OneToOne).
        Upload.objects.select_for_update(of=("self",)).select_related("processing_job"),
        pk=upload_id,
        owner=request.user,
        deleted_at__isnull=True,
    )
    try:
        soft_delete_upload(upload, actor=request.user, ip_address=request.META.get("REMOTE_ADDR", ""))
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("upload_detail", upload_id=upload.pk)
    messages.success(request, "تم نقل عملية الرفع وجميع مستنداتها التابعة إلى سلة عمليات الرفع. يمكنك استعادتها لاحقًا.")
    return redirect("upload_list")


@login_required
@require_POST
@transaction.atomic
def delete_selected_uploads(request):
    ids = _parse_ids(request.POST.getlist("upload_ids"))
    if not _check_bulk_ids(request, ids, empty_message="حدد عملية رفع واحدة على الأقل للحذف."):
        return redirect("upload_list")

    uploads = _owned_uploads_for_update(request, ids, trashed=False)
    busy = [upload for upload in uploads if upload_is_busy(upload)]
    if busy:
        messages.error(
            request,
            "لم يتم حذف أي ملف. توجد عمليات محددة في قائمة الانتظار أو قيد المعالجة: "
            + "، ".join(str(upload.pk) for upload in busy[:10])
            + ". أعد المحاولة بعد انتهاء المعالجة.",
        )
        return redirect("upload_list")

    now = timezone.now()
    for upload in uploads:
        soft_delete_upload(upload, actor=request.user, ip_address=request.META.get("REMOTE_ADDR", ""))
    AuditEvent.objects.create(
        actor=request.user,
        action="uploads.bulk_trashed",
        entity_type="Upload",
        entity_id="bulk",
        metadata={"upload_ids": ids, "upload_count": len(ids), "deleted_at": now.isoformat()},
        ip_address=request.META.get("REMOTE_ADDR") or None,
    )
    messages.success(request, f"تم نقل {len(uploads)} عملية رفع وجميع مستنداتها إلى سلة عمليات الرفع.")
    return redirect("upload_list")


@login_required
def upload_trash(request):
    queryset = Upload.objects.filter(
        owner=request.user,
        deleted_at__isnull=False,
    ).select_related("deleted_by").order_by("-deleted_at", "-pk")
    query = request.GET.get("q", "").strip()[:180]
    if query:
        queryset = queryset.filter(original_filename__icontains=query)
    page_obj = Paginator(queryset, PAGE_SIZE).get_page(request.GET.get("page"))
    filter_query = request.GET.copy()
    filter_query.pop("page", None)
    return render(request, "ingestion/upload_trash.html", {
        "page_obj": page_obj,
        "query": query,
        "filter_query": filter_query.urlencode(),
        "max_selected_uploads": _max_selected(),
    })


@login_required
@require_POST
@transaction.atomic
def restore_upload(request, upload_id: int):
    upload = get_object_or_404(
        Upload.objects.select_for_update(),
        pk=upload_id,
        owner=request.user,
        deleted_at__isnull=False,
    )
    if upload_is_busy(upload):
        messages.error(request, "لا يمكن استعادة عملية رفع مرتبطة بمهمة ما زالت قيد التشغيل.")
        return redirect("upload_trash")
    upload.deleted_at = None
    upload.deleted_by = None
    upload.save(update_fields=["deleted_at", "deleted_by"])
    AuditEvent.objects.create(
        actor=request.user,
        action="upload.restored",
        entity_type="Upload",
        entity_id=str(upload.pk),
        metadata={"filename": upload.original_filename},
        ip_address=request.META.get("REMOTE_ADDR") or None,
    )
    messages.success(request, f"تمت استعادة الملف «{upload.original_filename}» وجميع مستنداته إلى الأرشيف.")
    return redirect("upload_trash")


@login_required
@require_POST
@transaction.atomic
def restore_selected_uploads(request):
    ids = _parse_ids(request.POST.getlist("upload_ids"))
    if not _check_bulk_ids(request, ids, empty_message="حدد عملية رفع واحدة على الأقل للاستعادة."):
        return redirect("upload_trash")
    uploads = _owned_uploads_for_update(request, ids, trashed=True)
    busy = [upload for upload in uploads if upload_is_busy(upload)]
    if busy:
        messages.error(request, "لم تتم استعادة أي عملية؛ توجد مهمة مرتبطة بملف محدد ما زالت قيد التشغيل.")
        return redirect("upload_trash")
    for upload in uploads:
        upload.deleted_at = None
        upload.deleted_by = None
        upload.save(update_fields=["deleted_at", "deleted_by"])
        AuditEvent.objects.create(
            actor=request.user,
            action="upload.restored",
            entity_type="Upload",
            entity_id=str(upload.pk),
            metadata={"filename": upload.original_filename, "bulk": True},
            ip_address=request.META.get("REMOTE_ADDR") or None,
        )
    AuditEvent.objects.create(
        actor=request.user,
        action="uploads.bulk_restored",
        entity_type="Upload",
        entity_id="bulk",
        metadata={"upload_ids": ids, "upload_count": len(ids)},
        ip_address=request.META.get("REMOTE_ADDR") or None,
    )
    messages.success(request, f"تمت استعادة {len(uploads)} عملية رفع إلى الأرشيف.")
    return redirect("upload_trash")


@login_required
@require_POST
@transaction.atomic
def permanently_delete_upload_view(request, upload_id: int):
    if request.POST.get("confirm_permanent") != "1":
        messages.error(request, "يجب تأكيد الحذف النهائي صراحةً.")
        return redirect("upload_trash")
    upload = get_object_or_404(
        # Lock Upload only; processing_job may be absent (nullable reverse OneToOne).
        Upload.objects.select_for_update(of=("self",)).select_related("processing_job"),
        pk=upload_id,
        owner=request.user,
        deleted_at__isnull=False,
    )
    try:
        result = permanently_delete_upload(
            upload,
            actor=request.user,
            ip_address=request.META.get("REMOTE_ADDR", ""),
        )
    except ValueError as exc:
        messages.error(request, str(exc))
        return redirect("upload_trash")
    messages.success(
        request,
        f"تم حذف «{result['filename']}» نهائيًا مع {result['document_count']} مستندًا تابعًا. "
        "بدأ تنظيف ملفات PDF المرتبطة بعد تأكيد قاعدة البيانات.",
    )
    return redirect("upload_trash")


@login_required
@require_POST
@transaction.atomic
def permanently_delete_selected_uploads(request):
    if request.POST.get("confirm_permanent") != "1":
        messages.error(request, "يجب تأكيد الحذف النهائي صراحةً.")
        return redirect("upload_trash")
    ids = _parse_ids(request.POST.getlist("upload_ids"))
    if not _check_bulk_ids(request, ids, empty_message="حدد عملية رفع واحدة على الأقل للحذف النهائي."):
        return redirect("upload_trash")
    uploads = _owned_uploads_for_update(request, ids, trashed=True)
    busy = [upload for upload in uploads if upload_is_busy(upload)]
    if busy:
        messages.error(request, "لم يتم حذف أي ملف نهائيًا؛ توجد مهمة مرتبطة بملف محدد ما زالت قيد التشغيل.")
        return redirect("upload_trash")

    results = []
    for upload in uploads:
        results.append(permanently_delete_upload(
            upload,
            actor=request.user,
            ip_address=request.META.get("REMOTE_ADDR", ""),
        ))
    AuditEvent.objects.create(
        actor=request.user,
        action="uploads.bulk_permanently_deleted",
        entity_type="Upload",
        entity_id="bulk",
        metadata={
            "upload_ids": ids,
            "upload_count": len(results),
            "document_count": sum(item["document_count"] for item in results),
        },
        ip_address=request.META.get("REMOTE_ADDR") or None,
    )
    deleted_documents = sum(item["document_count"] for item in results)
    messages.success(
        request,
        f"تم حذف {len(results)} عملية رفع نهائيًا مع {deleted_documents} مستندًا. "
        "سيتم حذف ملفات PDF المرتبطة بعد اعتماد المعاملة.",
    )
    return redirect("upload_trash")
