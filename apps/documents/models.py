from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q


def document_file_path(instance: "Document", filename: str) -> str:
    return f"uploads/{instance.upload.public_id}/documents/{instance.public_id}.pdf"


class Document(models.Model):
    class Status(models.TextChoices):
        PROCESSING = "processing", "قيد المعالجة"
        IDENTIFIED = "identified", "تم التعرف"
        NEEDS_REVIEW = "needs_review", "تحتاج مراجعة"
        REVIEWED = "reviewed", "تمت المراجعة"
        FAILED = "failed", "تعذر المعالجة"

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False, db_index=True)
    upload = models.ForeignKey("ingestion.Upload", on_delete=models.CASCADE, related_name="documents")
    ordinal = models.PositiveIntegerField()
    start_page = models.PositiveIntegerField(help_text="1-based inclusive source page")
    end_page = models.PositiveIntegerField(help_text="1-based inclusive source page")
    separator_before = models.BooleanField(default=False)
    separator_after = models.BooleanField(default=False)
    barcode_values = models.JSONField(default=list, blank=True)
    output_file = models.FileField(upload_to=document_file_path, blank=True)

    document_number = models.CharField(max_length=100, blank=True, db_index=True)
    suggested_name = models.CharField(max_length=160, blank=True)
    document_type = models.CharField(max_length=32, default="unknown", db_index=True)
    type_confidence = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    document_date_text = models.CharField(max_length=24, blank=True, db_index=True)
    supplier_name = models.CharField(max_length=180, blank=True, db_index=True)
    supplier_invoice_reference = models.CharField(max_length=64, blank=True, db_index=True)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.PROCESSING, db_index=True)
    review_required = models.BooleanField(default=True, db_index=True)
    review_reason = models.CharField(max_length=255, blank=True)
    confidence = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    ocr_text = models.TextField(blank=True)
    normalized_text = models.TextField(blank=True)
    processing_error = models.TextField(blank=True)

    # Soft deletion keeps the PDF, OCR evidence and review history recoverable.
    is_deleted = models.BooleanField(default=False, db_index=True)
    deleted_at = models.DateTimeField(null=True, blank=True)
    deleted_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="deleted_smartarchive_documents",
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["ordinal"]
        constraints = [
            models.UniqueConstraint(fields=["upload", "ordinal"], name="uniq_upload_document_ordinal"),
        ]
        indexes = [
            models.Index(fields=["upload", "status"], name="doc_upload_status_idx"),
            models.Index(fields=["document_type", "status", "created_at"], name="doc_type_status_date_idx"),
        ]

    @property
    def manual_pdf_page_count(self):
        name = self.output_file.name or ""
        if "/e/" not in name:
            return None
        from .pdf_page_engine import revision_page_count
        return revision_page_count(name, self.upload.public_id, self.public_id)

    @property
    def has_manual_pdf_revision(self):
        return self.manual_pdf_page_count is not None

    @property
    def page_count(self) -> int:
        edited = self.manual_pdf_page_count
        return edited if edited is not None else max(0, self.end_page - self.start_page + 1)

    @property
    def display_name(self) -> str:
        if self.document_number:
            return f"{self.document_number}.pdf"
        pages = str(self.start_page) if self.start_page == self.end_page else f"{self.start_page}-{self.end_page}"
        return f"Pages_{pages}.pdf"

    @property
    def type_label(self) -> str:
        return {
            "purchase_return": "مردود مشتريات",
            "journal_entry": "قيد يومية",
            "tax_invoice": "فاتورة ضريبية",
            "invoice": "فاتورة",
            "document": "مستند",
            "purchase_invoice": "فاتورة مشتريات",
            "sales_invoice": "فاتورة مبيعات",
            "unknown": "غير مصنف",
        }.get(self.document_type, "غير مصنف")

    @property
    def review_reason_display(self) -> str:
        labels = {
            "no_labelled_number": "لم يتم العثور على رقم بجوار تسمية معروفة",
            "conflicting_candidates": "قراءات رقم المستند متعارضة",
            "insufficient_independent_evidence": "الأدلة المستقلة غير كافية لاعتماد الرقم",
            "duplicate_number_in_upload": "الرقم مكرر داخل الملف المرفوع",
            "low_confidence_evidence": "ثقة قراءة الرقم أقل من الحد المعتمد",
            "no_primary_field_for_type": "لم يتم العثور على حقل رقم مناسب لنوع المستند",
            "label_focus_disagreement": "قراءة التحقق المركّز اختلفت عن قراءة الصفحة الكاملة",
        }
        return labels.get(self.review_reason, self.review_reason or "لا توجد ملاحظات")

    def __str__(self) -> str:
        return f"{self.display_name} · Upload {self.upload_id}"


class DocumentIdentifier(models.Model):
    """Structured identifiers discovered in a document or added by a reviewer.

    OCR candidates remain immutable evidence in NumberCandidate. This model is
    the editable, user-facing business index and can hold more than one kind of
    identifier for the same document.
    """

    class Source(models.TextChoices):
        PDF_TEXT = "pdf_text", "طبقة نص PDF"
        TESSERACT = "tesseract", "OCR"
        BARCODE = "barcode", "باركود"
        MANUAL = "manual", "إدخال يدوي"
        LEGACY = "legacy", "رقم موروث من السجل السابق"

    document = models.ForeignKey(
        Document,
        on_delete=models.CASCADE,
        related_name="identifiers",
    )
    field_key = models.CharField(max_length=48, db_index=True)
    label = models.CharField(max_length=120, blank=True)
    value = models.CharField(max_length=100)
    normalized_value = models.CharField(max_length=100, db_index=True)
    source = models.CharField(max_length=16, choices=Source.choices)
    confidence = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    is_primary = models.BooleanField(default=False, db_index=True)
    is_verified = models.BooleanField(default=False, db_index=True)
    notes = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-is_primary", "field_key", "id"]
        constraints = [
            models.UniqueConstraint(
                fields=["document", "field_key", "normalized_value", "source"],
                name="docid_doc_key_value_src_uq",
            ),
            models.UniqueConstraint(
                fields=["document"],
                condition=Q(is_primary=True),
                name="uniq_doc_single_primary",
            ),
        ]
        indexes = [
            models.Index(fields=["document", "field_key"], name="docid_doc_field_idx"),
            models.Index(fields=["document", "is_primary"], name="docid_doc_primary_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.label or self.field_key}: {self.value} · Document {self.document_id}"
