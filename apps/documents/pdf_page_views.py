"""Owner-only page editor for the local SmartArchive archive."""
import hashlib
import json
import logging
import tempfile
from pathlib import Path

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.files import File
from django.db import DatabaseError, transaction
from django.http import Http404, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_GET, require_http_methods
from apps.audit.models import AuditEvent
from apps.ingestion.models import Upload, ProcessingJob
from apps.quality.models import DocumentQualityReport
from .models import Document
from .pdf_page_engine import (MAX_PAGES, digest, make_revision, open_pdf, preview_png,
                              revision_name, revision_page_count)

log = logging.getLogger(__name__)

EDIT = "document.pdf_pages_edited"
RESTORE = "document.pdf_pages_restored"

class EditorError(Exception):
    pass

def owned_document(request, document_id):
    return get_object_or_404(Document.objects.select_related("upload"), pk=document_id,
                             upload__owner=request.user, is_deleted=False)

def check_idle(document, upload, job):
    if (upload.status not in ("completed", "partial") or
        document.status in ("processing", "failed") or
        job is None or job.status != "completed" or
        getattr(upload, "is_deleted", False) or getattr(upload, "deleted_at", None)):
        raise EditorError("انتظر اكتمال معالجة الملف المصدر قبل تعديل صفحاته.")

def file_path(document, name=None):
    storage = document.output_file.storage
    key = name if name is not None else document.output_file.name
    if not key or not key.startswith(f"uploads/{document.upload.public_id}/"):
        raise EditorError("لا يوجد ملف PDF صالح في مساحة المستند.")
    path = Path(storage.path(key)).resolve()
    root = Path(storage.location).resolve()
    if not path.is_relative_to(root) or not path.is_file():
        raise EditorError("ملف PDF غير متاح.")
    return path

def version(document, path):
    st = path.stat()
    raw = [document.pk, document.output_file.name, str(document.updated_at), st.st_size, st.st_mtime_ns]
    return hashlib.sha256(json.dumps(raw, separators=(",", ":")).encode()).hexdigest()

def previous_revision(document):
    if revision_page_count(document.output_file.name, document.upload.public_id, document.public_id) is None:
        return None
    for event in AuditEvent.objects.filter(action=EDIT, entity_type="Document",
                                           entity_id=str(document.pk)).order_by("-pk"):
        data = event.metadata or {}
        if (data.get("new_file") == document.output_file.name and
            data.get("document_public_id") == str(document.public_id)):
            return data
    return None

def mark_review(document, upload, page_count, actor, action, metadata):
    # Preserve original OCR history and identifiers, but do not represent
    # the edited visual pages as newly OCR-verified.
    document.status = Document.Status.NEEDS_REVIEW
    document.review_required = True
    document.review_reason = "manual_pdf_pages_changed"
    document.save(update_fields=["output_file", "status", "review_required",
                                 "review_reason", "updated_at"])
    report = DocumentQualityReport.objects.filter(document=document).first()
    if not report:
        report = DocumentQualityReport.objects.create(document=document)
    if report:
        metadata["previous_quality"] = {"overall_status":report.overall_status, "ocr_status":report.ocr_status, "integrity_status":report.integrity_status, "actual_pdf_pages":report.actual_pdf_pages}
        report.overall_status = "review"
        report.ocr_status = "warning"
        report.integrity_status = "warning"
        report.ocr_confidence = None
        report.agreement_count = 0
        report.distinct_dpi_count = 0
        report.expected_pdf_pages = page_count
        report.actual_pdf_pages = page_count
        report.findings = [{"area":"ocr","code":"manual_pdf_pages_changed","severity":"warning",
            "title":"تم تعديل صفحات PDF يدوياً",
            "detail":"قراءات OCR القديمة تخص النسخة السابقة؛ تحقق من الرقم والصفحات مرة أخرى."}]
        report.metrics = {"manual_pdf_pages_changed": True, "actual_pdf_pages": page_count}
        report.save(update_fields=["overall_status","ocr_status","integrity_status","ocr_confidence",
                                  "agreement_count","distinct_dpi_count","expected_pdf_pages","actual_pdf_pages",
                                  "findings","metrics","evaluated_at"])
    if upload.status == "completed":
        upload.status = "partial"
        upload.save(update_fields=["status"])
    AuditEvent.objects.create(actor=actor, action=action, entity_type="Document",
                              entity_id=str(document.pk), metadata=metadata)

def edit_or_restore(request, document_id):
    with transaction.atomic():
        initial = owned_document(request, document_id)
        upload = get_object_or_404(Upload.objects.select_for_update(), pk=initial.upload_id,
                                   owner=request.user)
        job = ProcessingJob.objects.select_for_update().filter(upload=upload).first()
        doc = get_object_or_404(Document.objects.select_for_update(), pk=document_id,
                                upload=upload, is_deleted=False)
        check_idle(doc, upload, job)
        current = file_path(doc)
        token = version(doc, current)
        if request.POST.get("version") != token:
            raise EditorError("تغير المستند منذ فتح المعاينة. أعد فتح المحرر قبل الحفظ.")
        if request.POST.get("confirm") != "YES":
            raise EditorError("يجب تأكيد حفظ التعديل.")
        old_name = doc.output_file.name
        old_hash = digest(current)
        with open_pdf(current) as pdf:
            old_count = pdf.page_count
        metadata = {"document_public_id":str(doc.public_id),"upload_id":upload.pk,
                    "previous_file":old_name,"previous_sha256":old_hash,
                    "previous_page_count":old_count}
        if request.POST.get("action") == "restore":
            prev = previous_revision(doc)
            if not prev:
                raise EditorError("لا توجد نسخة سابقة لهذا المستند.")
            target = file_path(doc, prev["previous_file"])
            if digest(target) != prev["previous_sha256"]:
                raise EditorError("تغيرت النسخة السابقة؛ لم تتم الاستعادة.")
            with open_pdf(target) as pdf:
                count = pdf.page_count
            doc.output_file.name = prev["previous_file"]
            metadata.update(new_file=doc.output_file.name,new_sha256=prev["previous_sha256"],new_page_count=count)
            mark_review(doc, upload, count, request.user, RESTORE, metadata)
        elif request.POST.get("action") == "save":
            plan_text = request.POST.get("plan", "")
            if len(plan_text) > 200000:
                raise EditorError("عدد الصفحات يتجاوز الحد المدعوم.")
            raw = json.loads(plan_text)
            # Generate next to the archive with enough space for one extra PDF.
            storage = doc.output_file.storage
            desired = revision_name(upload.public_id, doc.public_id, len(raw)) if isinstance(raw,list) else ""
            if not desired:
                raise ValueError("Invalid page plan")
            # The source stays untouched. FileStorage writes a unique new file.
            parent = Path(storage.path(desired)).parent
            parent.mkdir(parents=True, exist_ok=True)
            with tempfile.TemporaryDirectory(prefix="saedit_", dir=parent) as temp_dir:
                temp = Path(temp_dir) / "result.pdf"
                source_count, plan = make_revision(current, temp, raw)
                if source_count != old_count or version(doc,current) != token or digest(current) != old_hash:
                    raise EditorError("تغير الملف أثناء التعديل؛ لم يتم الحفظ.")
                new_hash = digest(temp)
                with temp.open("rb") as stream:
                    saved = storage.save(desired, File(stream), max_length=100)
                if saved != desired or digest(file_path(doc,saved)) != new_hash:
                    raise EditorError("لم يتم التحقق من النسخة الجديدة؛ بقيت النسخة السابقة معتمدة.")
            doc.output_file.name = saved
            metadata.update(new_file=saved,new_sha256=new_hash,new_page_count=len(plan),
                            page_plan=[{"page":p,"rotation":r} for p,r in plan],
                            removed_pages=sorted(set(range(1,old_count+1)) - {p for p,r in plan}))
            mark_review(doc, upload, len(plan), request.user, EDIT, metadata)
        else:
            raise EditorError("إجراء غير صالح.")
    # Database commit completed; prior files remain available for undo.

@login_required
@never_cache
@csrf_protect
@require_http_methods(["GET","POST"])
def page_editor(request, document_id):
    document = owned_document(request, document_id)
    if request.method == "POST":
        try:
            edit_or_restore(request, document_id)
        except EditorError as exc:
            messages.error(request, str(exc))
        except DatabaseError:
            log.exception("PDF_PAGE_EDIT_DB_ERROR document=%s", document_id)
            messages.error(request, "تعذر تأكيد الحفظ من قاعدة البيانات. أعد فتح المستند للتحقق من النسخة الحالية.")
        except (ValueError, KeyError, TypeError, OSError, RuntimeError):
            log.exception("PDF_PAGE_EDIT_FAILED document=%s", document_id)
            messages.error(request, "تعذر حفظ التعديل. بقي الملف السابق دون تغيير.")
        else:
            messages.success(request, "تم حفظ نسخة PDF. راجع رقم المستند وبياناته قبل الاعتماد.")
            return redirect("document_detail", document_id=document_id)
        return redirect("document_page_editor", document_id=document_id)
    try:
        job = ProcessingJob.objects.filter(upload=document.upload).first()
        check_idle(document, document.upload, job)
        path = file_path(document)
        with open_pdf(path) as pdf:
            count = pdf.page_count
        data = {"document": document,"page_total": count,"version":version(document,path),
                "can_restore": bool(previous_revision(document))}
    except (EditorError, ValueError, OSError, RuntimeError) as exc:
        data = {"document":document,"blocked":str(exc) if isinstance(exc,EditorError) else "تعذر فتح ملف PDF للتحرير."}
    return render(request, "documents/page_editor.html", data)

@login_required
@never_cache
@require_GET
def page_image(request, document_id, page):
    doc = owned_document(request, document_id)
    try:
        check_idle(doc, doc.upload, ProcessingJob.objects.filter(upload=doc.upload).first())
        path = file_path(doc)
        token = request.GET.get("v")
        if token != version(doc,path):
            return HttpResponse("Stale document",status=409)
        png = preview_png(path,page,int(request.GET.get("rotation","0")))
        if token != version(doc,path):
            return HttpResponse("Stale document",status=409)
    except (EditorError, ValueError, OSError, RuntimeError):
        raise Http404("PDF page unavailable")
    response = HttpResponse(png,content_type="image/png")
    response["X-Content-Type-Options"] = "nosniff"
    return response
