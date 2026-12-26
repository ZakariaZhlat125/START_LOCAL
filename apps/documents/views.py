from __future__ import annotations

import csv
import logging
from pathlib import Path
from datetime import datetime, time, timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.db.models import Q
from django.http import FileResponse, Http404, StreamingHttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from django.utils.dateparse import parse_date, parse_time
from django.views.decorators.http import require_POST
from django.core.paginator import Paginator

from apps.audit.models import AuditEvent
from apps.ingestion.models import ProcessingJob, Upload
from apps.quality.models import DocumentQualityReport
from apps.review.models import ReviewDecision
from engines.naming.normalization import normalize_arabic_text, normalize_number, safe_document_number
from .models import Document, DocumentIdentifier
from .identifier_service import set_primary_identifier
from .primary_policy import PRIMARY_FIELD_BY_TYPE

logger = logging.getLogger(__name__)

DOCUMENT_TYPE_LABELS = {
    "purchase_return": "مردود مشتريات",
    "journal_entry": "قيد يومية",
    "tax_invoice": "فاتورة ضريبية",
    "purchase_invoice": "فاتورة مشتريات",
    "sales_invoice": "فاتورة مبيعات",
    "unknown": "غير مصنف",
}
IDENTIFIER_LABELS = {
    "invoice_number": "رقم الفاتورة",
    "invoice_serial": "الرقم التسلسلي للفاتورة",
    "sales_invoice_number": "رقم فاتورة المبيعات",
    "purchase_invoice_number": "رقم فاتورة المشتريات",
    "journal_number": "رقم القيد اليومي",
    "return_number": "رقم مردود المشتريات",
    "purchase_order_number": "رقم أمر الشراء",
    "voucher_number": "رقم السند",
    "account_number": "رقم الحساب",
    "customer_account_number": "رقم حساب العميل",
    "supplier_account_number": "رقم حساب المورد",
    "tax_registration_number": "الرقم الضريبي / رقم التسجيل الضريبي",
    "credit_note_number": "رقم الإشعار الدائن",
    "debit_note_number": "رقم الإشعار المدين",
    "delivery_note_number": "رقم إذن التسليم",
    "payment_reference": "مرجع الدفع",
    "document_number": "رقم المستند",
    "receipt_number": "رقم الإيصال",
    "supplier_invoice_reference": "مرجع فاتورة المورد",
    "barcode_value": "باركود داخل المستند",
    "other_reference": "مرجع آخر",
}

def _normalized_filename_terms(value: str) -> list[str]:
    """Split a filename/query into Arabic-normalized searchable terms."""
    normalized = normalize_arabic_text(value).casefold()
    for separator in ("_", "-", ".", "/", "\\"):
        normalized = normalized.replace(separator, " ")
    return [part for part in normalized.split() if part]


def filtered_documents_for_user(request):
    query = request.GET.get("q", "").strip()
    normalized_query = normalize_arabic_text(query)
    queryset = Document.objects.filter(
        upload__owner=request.user,
        upload__deleted_at__isnull=True,
        is_deleted=False,
    ).select_related("upload").distinct()

    if query:
        search_filter = (
            Q(document_number__icontains=normalized_query)
            | Q(suggested_name__icontains=normalized_query)
            | Q(normalized_text__icontains=normalized_query)
            | Q(supplier_name__icontains=normalized_query)
            | Q(supplier_invoice_reference__icontains=normalized_query)
            | Q(upload__original_filename__icontains=query)
            | Q(identifiers__value__icontains=query)
            | Q(identifiers__normalized_value__icontains=normalize_number(query))
        )
        matching_documents = queryset.filter(search_filter)

        # The ordinary indexed substring search remains the fast path. When
        # it finds nothing, query a persisted Arabic/digit-normalized filename
        # column (GIN trigram index on PostgreSQL) instead of loading every
        # upload filename into Python for each search request.
        if not matching_documents.exists():
            filename_terms = _normalized_filename_terms(query)
            if filename_terms:
                normalized_filename_filter = Q()
                for term in filename_terms:
                    normalized_filename_filter &= Q(upload__search_normalized_filename__contains=term)
                matching_documents = queryset.filter(normalized_filename_filter)
        queryset = matching_documents

    source_upload_id = request.GET.get("upload", "").strip()
    source_upload_name = ""
    if source_upload_id.isdecimal():
        source_upload = Upload.objects.filter(
            pk=int(source_upload_id), owner=request.user, deleted_at__isnull=True
        ).only("pk", "original_filename").first()
        if source_upload is not None:
            queryset = queryset.filter(upload_id=source_upload.pk)
            source_upload_id = str(source_upload.pk)
            source_upload_name = source_upload.original_filename
        else:
            source_upload_id = ""

    status = request.GET.get("status", "").strip()
    if status in {choice[0] for choice in Document.Status.choices}:
        queryset = queryset.filter(status=status)
    document_type = request.GET.get("type", "").strip()
    if document_type in DOCUMENT_TYPE_LABELS:
        queryset = queryset.filter(document_type=document_type)
    date_text = request.GET.get("date", "").strip()[:24]
    if date_text:
        queryset = queryset.filter(document_date_text__icontains=date_text)
    supplier = request.GET.get("supplier", "").strip()[:180]
    if supplier:
        queryset = queryset.filter(supplier_name__icontains=supplier)

    # Upload timestamp filters are separate from the document's own printed date.
    upload_date_from_raw = request.GET.get("upload_date_from", "").strip()[:10]
    upload_date_to_raw = request.GET.get("upload_date_to", "").strip()[:10]
    upload_date_from = parse_date(upload_date_from_raw) if upload_date_from_raw else None
    upload_date_to = parse_date(upload_date_to_raw) if upload_date_to_raw else None
    if upload_date_from:
        upload_start = timezone.make_aware(datetime.combine(upload_date_from, time.min))
        queryset = queryset.filter(upload__created_at__gte=upload_start)
    else:
        upload_date_from_raw = ""
    if upload_date_to:
        upload_end = timezone.make_aware(datetime.combine(upload_date_to + timedelta(days=1), time.min))
        queryset = queryset.filter(upload__created_at__lt=upload_end)
    else:
        upload_date_to_raw = ""

    upload_time_from_raw = request.GET.get("upload_time_from", "").strip()[:5]
    upload_time_to_raw = request.GET.get("upload_time_to", "").strip()[:5]
    upload_time_from = parse_time(upload_time_from_raw) if upload_time_from_raw else None
    upload_time_to = parse_time(upload_time_to_raw) if upload_time_to_raw else None
    if not upload_time_from:
        upload_time_from_raw = ""
    if not upload_time_to:
        upload_time_to_raw = ""
    if upload_time_from and upload_time_to:
        if upload_time_from <= upload_time_to:
            queryset = queryset.filter(
                upload__created_at__time__gte=upload_time_from,
                upload__created_at__time__lte=upload_time_to,
            )
        else:
            queryset = queryset.filter(
                Q(upload__created_at__time__gte=upload_time_from)
                | Q(upload__created_at__time__lte=upload_time_to)
            )
    elif upload_time_from:
        queryset = queryset.filter(upload__created_at__time__gte=upload_time_from)
    elif upload_time_to:
        queryset = queryset.filter(upload__created_at__time__lte=upload_time_to)
    else:
        upload_time_from_raw = upload_time_to_raw = ""

    order = request.GET.get("order", "newest").strip()
    orderings = {
        "newest": ("-upload__created_at", "-upload_id", "ordinal"),
        "oldest": ("upload__created_at", "upload_id", "ordinal"),
        "name_asc": ("upload__original_filename", "upload__created_at", "ordinal"),
        "name_desc": ("-upload__original_filename", "-upload__created_at", "ordinal"),
        "number_asc": ("document_number", "-upload__created_at", "ordinal"),
        "number_desc": ("-document_number", "-upload__created_at", "ordinal"),
    }
    if order not in orderings:
        order = "newest"

    return queryset, {
        "query": query,
        "status": status,
        "document_type": document_type,
        "date_text": date_text,
        "supplier": supplier,
        "upload_id": source_upload_id,
        "source_upload_name": source_upload_name,
        "upload_date_from": upload_date_from_raw,
        "upload_date_to": upload_date_to_raw,
        "upload_time_from": upload_time_from_raw,
        "upload_time_to": upload_time_to_raw,
        "order": order,
        "orderings": orderings,
    }

@login_required
def document_list(request):
    queryset, filters = filtered_documents_for_user(request)
    total_results = queryset.count()
    page_obj = Paginator(queryset.order_by(*filters["orderings"][filters["order"]]), 50).get_page(request.GET.get("page"))
    return render(request, "documents/list.html", {
        "page_obj": page_obj, "query": filters["query"], "status_filter": filters["status"],
        "status_options": Document.Status.choices, "type_filter": filters["document_type"],
        "type_options": DOCUMENT_TYPE_LABELS.items(), "date_filter": filters["date_text"],
        "supplier_filter": filters["supplier"], "total_results": total_results, "source_upload_id": filters["upload_id"], "source_upload_name": filters["source_upload_name"],
        "upload_date_from": filters["upload_date_from"], "upload_date_to": filters["upload_date_to"],
        "upload_time_from": filters["upload_time_from"], "upload_time_to": filters["upload_time_to"],
        "order_filter": filters["order"],
    })


class _CsvEcho:
    def write(self, value):
        return value


def _spreadsheet_safe(value):
    value = "" if value is None else str(value)
    if value.startswith(("=", "+", "-", "@", "\\t", "\\r")):
        return "'" + value
    return value


@login_required
def export_documents_csv(request):
    queryset, _filters = filtered_documents_for_user(request)
    queryset = queryset.order_by(*_filters["orderings"][_filters["order"]]).values_list(
        "document_number", "document_type", "document_date_text", "supplier_name",
        "supplier_invoice_reference", "status", "start_page", "end_page",
        "upload__original_filename", "created_at",
    )
    pseudo_buffer = _CsvEcho()
    writer = csv.writer(pseudo_buffer)
    def rows():
        yield writer.writerow(["رقم المستند", "نوع المستند", "تاريخ المستند", "المورد", "مرجع فاتورة المورد", "الحالة", "من الصفحة", "إلى الصفحة", "الملف المصدر", "تاريخ الأرشفة"])
        for row in queryset.iterator(chunk_size=1000):
            yield writer.writerow([_spreadsheet_safe(value) for value in row])
    response = StreamingHttpResponse(rows(), content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="smartarchive_documents.csv"'
    response["X-Content-Type-Options"] = "nosniff"
    return response


@login_required
def document_detail(request, document_id: int):
    document = get_object_or_404(Document.objects.select_related("upload"), pk=document_id, upload__owner=request.user, upload__deleted_at__isnull=True)
    quality_report = DocumentQualityReport.objects.filter(document=document).first()
    return render(request, "documents/detail.html", {
        "document": document, "quality_report": quality_report,
        "candidates": document.number_candidates.all().select_related("ocr_run"),
        "runs": document.ocr_runs.all(), "decisions": document.review_decisions.all(),
        "identifiers": document.identifiers.filter(is_primary=False),
        "identifier_options": document.identifiers.all(),
        "document_type_label": DOCUMENT_TYPE_LABELS.get(document.document_type, "غير مصنف"),
        "document_type_options": DOCUMENT_TYPE_LABELS.items(),
        "identifier_type_options": IDENTIFIER_LABELS.items(),
    })


def _document_is_processing(document):
    job = ProcessingJob.objects.filter(upload=document.upload).only("status").first()
    return bool(job and job.status in {ProcessingJob.Status.QUEUED, ProcessingJob.Status.RUNNING})


def _refresh_upload_rollups(upload):
    active_documents = upload.documents.filter(is_deleted=False)
    upload.document_count = active_documents.count()
    update_fields = ["document_count"]
    if upload.status in {Upload.Status.COMPLETED, Upload.Status.PARTIAL}:
        needs_review = active_documents.filter(review_required=True).exists()
        upload.status = Upload.Status.PARTIAL if needs_review else Upload.Status.COMPLETED
        update_fields.append("status")
    upload.save(update_fields=update_fields)


def _refresh_quality_report(upload):
    try:
        from engines.quality.evaluator import evaluate_upload
        evaluate_upload(upload, persist=True)
    except Exception:
        # Editing a name must succeed even if an optional quality refresh fails.
        logger.exception("QUALITY_REFRESH_AFTER_MANUAL_EDIT_FAILED upload=%s", upload.pk)


@login_required
@require_POST
@transaction.atomic
def update_document(request, document_id: int):
    document = get_object_or_404(
        Document.objects.select_for_update().select_related("upload"),
        pk=document_id,
        upload__owner=request.user,
        upload__deleted_at__isnull=True,
    )
    if document.is_deleted:
        messages.error(request, "لا يمكن تعديل مستند موجود في سلة المحذوفات. استعده أولاً.")
        return redirect("document_detail", document_id=document.pk)
    if _document_is_processing(document):
        messages.warning(request, "لا يمكن تعديل المستند أثناء معالجة الملف المصدر.")
        return redirect("document_detail", document_id=document.pk)

    previous = {"number": document.document_number, "type": document.document_type}
    new_type = request.POST.get("document_type", document.document_type).strip()
    if new_type not in DOCUMENT_TYPE_LABELS:
        messages.error(request, "نوع المستند المحدد غير صالح.")
        return redirect("document_detail", document_id=document.pk)

    # A reviewer may explicitly promote any existing identifier. Otherwise the
    # primary field follows the document-type policy and the main number input.
    selected_primary_id = request.POST.get("primary_identifier_id", "").strip()
    selected_primary = None
    if selected_primary_id:
        if not selected_primary_id.isdigit():
            messages.error(request, "اختيار المعرف الأساسي غير صالح.")
            return redirect("document_detail", document_id=document.pk)
        selected_primary = document.identifiers.filter(pk=int(selected_primary_id)).first()
        if selected_primary is None:
            messages.error(request, "المعرف المحدد لا يتبع هذا المستند.")
            return redirect("document_detail", document_id=document.pk)
        selected_field_name = f"identifier_{selected_primary.pk}"
        selected_value = request.POST.get(selected_field_name, selected_primary.value).strip()
        new_number = safe_document_number(selected_value)
        primary_key = selected_primary.field_key
        if not new_number:
            messages.error(request, "لا يمكن اعتماد معرف فارغ كرقم أساسي.")
            return redirect("document_detail", document_id=document.pk)
    else:
        new_number = safe_document_number(request.POST.get("document_number", ""))
        primary_key = PRIMARY_FIELD_BY_TYPE.get(new_type, "document_number")

    add_key = request.POST.get("new_identifier_key", "").strip()
    add_value = request.POST.get("new_identifier_value", "").strip()[:100]
    if add_value and add_key not in IDENTIFIER_LABELS:
        messages.error(request, "نوع الرقم الإضافي غير صالح.")
        return redirect("document_detail", document_id=document.pk)
    if add_value and not normalize_number(add_value):
        messages.error(request, "قيمة المعرف الجديد غير صالحة.")
        return redirect("document_detail", document_id=document.pk)
    for identifier in document.identifiers.all():
        field_name = f"identifier_{identifier.pk}"
        if field_name in request.POST:
            posted_value = request.POST.get(field_name, "").strip()
            if posted_value and not normalize_number(posted_value):
                messages.error(request, "إحدى قيم المعرفات غير صالحة؛ لم يتم حفظ أي تعديل.")
                return redirect("document_detail", document_id=document.pk)

    # Adding a value of the type's canonical primary key replaces the main
    # number unless the user explicitly selected another existing identifier.
    if add_value and not selected_primary and add_key == primary_key:
        new_number = safe_document_number(add_value)

    duplicate = False
    if new_number:
        new_normalized = normalize_number(new_number)
        duplicate = any(
            normalize_number(existing_number) == new_normalized
            for existing_number in Document.objects.filter(
                upload=document.upload, document_type=new_type, is_deleted=False
            ).exclude(pk=document.pk).exclude(document_number="").values_list("document_number", flat=True)
        )

    document.document_type = new_type
    document.document_number = new_number
    document.suggested_name = new_number
    document.document_date_text = request.POST.get("document_date_text", "").strip()[:24]
    document.supplier_name = request.POST.get("supplier_name", "").strip()[:180]
    document.supplier_invoice_reference = request.POST.get("supplier_invoice_reference", "").strip()[:64]
    if new_number:
        document.status = Document.Status.NEEDS_REVIEW if duplicate else Document.Status.REVIEWED
        document.review_required = bool(duplicate)
        document.review_reason = "duplicate_number_in_upload" if duplicate else ""
    else:
        document.status = Document.Status.NEEDS_REVIEW
        document.review_required = True
        document.review_reason = "manual_identifier_missing"

    # Edited identifiers become manual evidence but are never promoted here.
    # The one-primary service performs the only promotion at the end.
    for identifier in list(document.identifiers.all()):
        field_name = f"identifier_{identifier.pk}"
        if field_name not in request.POST:
            continue
        value = request.POST.get(field_name, "").strip()[:100]
        if not value:
            identifier.delete()
            continue
        normalized_value = normalize_number(value)[:100]
        duplicate_manual = DocumentIdentifier.objects.filter(
            document=document,
            field_key=identifier.field_key,
            normalized_value=normalized_value,
            source=DocumentIdentifier.Source.MANUAL,
        ).exclude(pk=identifier.pk).first()
        if duplicate_manual:
            identifier.delete()
            continue
        identifier.value = value
        identifier.normalized_value = normalized_value
        identifier.source = DocumentIdentifier.Source.MANUAL
        identifier.confidence = None
        identifier.is_verified = True
        identifier.is_primary = False
        identifier.save(update_fields=[
            "value", "normalized_value", "source", "confidence",
            "is_verified", "is_primary", "updated_at",
        ])

    if add_value:
        normalized = normalize_number(add_value)[:100]
        DocumentIdentifier.objects.update_or_create(
            document=document,
            field_key=add_key,
            normalized_value=normalized,
            source=DocumentIdentifier.Source.MANUAL,
            defaults={
                "label": IDENTIFIER_LABELS[add_key],
                "value": add_value,
                "is_primary": False,
                "is_verified": True,
            },
        )

    document.save(update_fields=[
        "document_type", "document_number", "suggested_name", "document_date_text", "supplier_name",
        "supplier_invoice_reference", "status", "review_required", "review_reason", "updated_at",
    ])

    # Demote every old primary and promote exactly one row representing the
    # name that the user will see/download. Empty numbers intentionally have 0.
    set_primary_identifier(
        document,
        value=document.document_number,
        field_key=primary_key,
        source=DocumentIdentifier.Source.MANUAL,
        label=IDENTIFIER_LABELS.get(primary_key, "رقم المستند"),
        confidence=None,
        verified=not duplicate and bool(document.document_number),
    )
    if document.supplier_invoice_reference:
        DocumentIdentifier.objects.update_or_create(
            document=document,
            field_key="supplier_invoice_reference",
            normalized_value=normalize_number(document.supplier_invoice_reference)[:100],
            source=DocumentIdentifier.Source.MANUAL,
            defaults={
                "label": IDENTIFIER_LABELS["supplier_invoice_reference"],
                "value": document.supplier_invoice_reference,
                "is_primary": False,
                "is_verified": True,
            },
        )

    ReviewDecision.objects.create(
        document=document,
        reviewer=request.user,
        previous_number=previous["number"],
        approved_number=document.document_number,
        decision="manual_edit",
        notes=request.POST.get("notes", "").strip()[:2000],
    )
    AuditEvent.objects.create(
        actor=request.user,
        action="document.manually_edited",
        entity_type="Document",
        entity_id=str(document.pk),
        metadata={
            "previous": previous,
            "new": {"number": document.document_number, "type": document.document_type, "primary_field_key": primary_key},
            "duplicate_same_type": duplicate,
            "explicit_identifier_promotion": bool(selected_primary),
        },
        ip_address=request.META.get("REMOTE_ADDR"),
    )
    try:
        from apps.ingestion.sequence_audit import refresh_upload_sequence_audit
        refresh_upload_sequence_audit(document.upload, persist=True)
    except Exception:
        logger.exception("SEQUENCE_AUDIT_REFRESH_AFTER_MANUAL_EDIT_FAILED upload=%s", document.upload_id)
    _refresh_upload_rollups(document.upload)
    _refresh_quality_report(document.upload)
    if duplicate:
        messages.warning(request, "تم حفظ التعديل، لكن الرقم مكرر في مستند آخر من النوع نفسه داخل الملف؛ أبقيناه قيد المراجعة.")
    else:
        messages.success(request, "تم حفظ بيانات المستند ومعرفاته بنجاح.")
    return redirect("document_detail", document_id=document.pk)


@login_required
@require_POST
@transaction.atomic
def soft_delete_document(request, document_id: int):
    document = get_object_or_404(Document.objects.select_for_update().select_related("upload"), pk=document_id, upload__owner=request.user, upload__deleted_at__isnull=True)
    if _document_is_processing(document):
        messages.warning(request, "لا يمكن حذف مستند أثناء معالجة الملف المصدر.")
        return redirect("document_detail", document_id=document.pk)
    if not document.is_deleted:
        document.is_deleted = True
        document.deleted_at = timezone.now()
        document.deleted_by = request.user
        document.save(update_fields=["is_deleted", "deleted_at", "deleted_by", "updated_at"])
        _refresh_upload_rollups(document.upload)
        AuditEvent.objects.create(actor=request.user, action="document.trashed", entity_type="Document", entity_id=str(document.pk), metadata={"upload_id": document.upload_id, "ordinal": document.ordinal}, ip_address=request.META.get("REMOTE_ADDR"))
    messages.success(request, "تم نقل المستند إلى سلة المحذوفات. يمكنك استعادته لاحقًا.")
    return redirect("document_trash")


@login_required
def document_trash(request):
    documents = Document.objects.filter(upload__owner=request.user, upload__deleted_at__isnull=True, is_deleted=True).select_related("upload").order_by("-deleted_at")
    page_obj = Paginator(documents, 50).get_page(request.GET.get("page"))
    return render(request, "documents/trash.html", {"page_obj": page_obj})


@login_required
@require_POST
@transaction.atomic
def restore_document(request, document_id: int):
    document = get_object_or_404(Document.objects.select_for_update().select_related("upload"), pk=document_id, upload__owner=request.user, upload__deleted_at__isnull=True, is_deleted=True)
    if _document_is_processing(document):
        messages.warning(request, "لا يمكن استعادة المستند أثناء معالجة الملف المصدر.")
        return redirect("document_trash")
    document.is_deleted = False
    document.deleted_at = None
    document.deleted_by = None
    document.save(update_fields=["is_deleted", "deleted_at", "deleted_by", "updated_at"])
    _refresh_upload_rollups(document.upload)
    AuditEvent.objects.create(actor=request.user, action="document.restored", entity_type="Document", entity_id=str(document.pk), metadata={"upload_id": document.upload_id}, ip_address=request.META.get("REMOTE_ADDR"))
    messages.success(request, "تمت استعادة المستند إلى المكتبة.")
    return redirect("document_trash")


@login_required
@require_POST
@transaction.atomic
def permanently_delete_document(request, document_id: int):
    document = get_object_or_404(Document.objects.select_for_update().select_related("upload"), pk=document_id, upload__owner=request.user, upload__deleted_at__isnull=True, is_deleted=True)
    if _document_is_processing(document):
        messages.warning(request, "لا يمكن حذف مستند نهائيًا أثناء معالجة الملف المصدر.")
        return redirect("document_trash")
    upload = document.upload
    output_name = document.output_file.name if document.output_file else ""
    AuditEvent.objects.create(actor=request.user, action="document.permanently_deleted", entity_type="Document", entity_id=str(document.pk), metadata={"upload_id": upload.pk, "output_file": output_name}, ip_address=request.META.get("REMOTE_ADDR"))
    document.delete()
    _refresh_upload_rollups(upload)
    if output_name:
        from django.core.files.storage import default_storage
        transaction.on_commit(lambda name=output_name: default_storage.delete(name))
    messages.success(request, "تم حذف المستند نهائيًا.")
    return redirect("document_trash")


@login_required
def document_pdf(request, document_id: int):
    document = get_object_or_404(Document, pk=document_id, upload__owner=request.user, upload__deleted_at__isnull=True, is_deleted=False)
    if not document.output_file:
        raise Http404("PDF output is not available")
    try:
        stream = document.output_file.open("rb")
    except (FileNotFoundError, OSError):
        raise Http404("PDF output is missing")
    response = FileResponse(stream, content_type="application/pdf")
    response["Content-Disposition"] = f'inline; filename="{document.display_name}"'
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response
