from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.db import transaction
from django.shortcuts import get_object_or_404, redirect

from apps.audit.models import AuditEvent
from apps.ingestion.sequence_audit import refresh_upload_sequence_audit
from apps.documents.models import Document
from .forms import ReviewForm
from .models import ReviewDecision
from engines.naming.normalization import safe_document_number


@login_required
@transaction.atomic
def review_document(request, document_id: int):
    document = get_object_or_404(Document, pk=document_id, upload__owner=request.user, upload__deleted_at__isnull=True, is_deleted=False)
    if request.method != "POST":
        return redirect("document_detail", document_id=document.pk)
    form = ReviewForm(request.POST)
    if not form.is_valid():
        messages.error(request, "يرجى إدخال رقم مستند صالح.")
        return redirect("document_detail", document_id=document.pk)

    number = safe_document_number(form.cleaned_data["document_number"])
    if not number:
        messages.error(request, "الرقم المدخل لا يحتوي على أحرف أو أرقام صالحة.")
        return redirect("document_detail", document_id=document.pk)

    duplicate_exists = Document.objects.filter(
        upload=document.upload,
        document_number=number,
        is_deleted=False,
    ).exclude(pk=document.pk).exists()
    if duplicate_exists:
        messages.error(request, "هذا الرقم مستخدم بالفعل في مستند آخر داخل الملف نفسه.")
        return redirect("document_detail", document_id=document.pk)

    previous = document.document_number
    document.document_number = number
    document.suggested_name = number
    document.status = Document.Status.REVIEWED
    document.review_required = False
    document.review_reason = ""
    document.save(update_fields=[
        "document_number", "suggested_name", "status", "review_required",
        "review_reason", "updated_at",
    ])
    ReviewDecision.objects.create(
        document=document,
        reviewer=request.user,
        previous_number=previous,
        approved_number=number,
        decision="approved",
        notes=form.cleaned_data["notes"],
    )
    refresh_upload_sequence_audit(document.upload)
    AuditEvent.objects.create(
        actor=request.user,
        action="document.reviewed",
        entity_type="Document",
        entity_id=str(document.pk),
        metadata={"previous_number": previous, "approved_number": number},
        ip_address=request.META.get("REMOTE_ADDR"),
    )
    messages.success(request, "تم اعتماد رقم المستند وتسجيل قرار المراجعة.")
    return redirect("document_detail", document_id=document.pk)
