from django.db import models


class DocumentQualityReport(models.Model):
    """Auditable technical-quality report; business validation is explicit."""

    class OverallStatus(models.TextChoices):
        VERIFIED = "verified", "اجتاز فحوص القراءة وسلامة الأرشفة"
        WARNING = "warning", "اجتاز مع تنبيهات"
        REVIEW = "review", "يتطلب مراجعة"
        FAILED = "failed", "فشل فحص سلامة الملف"

    class OCRStatus(models.TextChoices):
        VERIFIED = "verified", "القراءة مدعومة بأدلة مستقلة"
        WARNING = "warning", "الأدلة غير كافية أو الثقة منخفضة"
        REVIEW = "review", "قراءات متعارضة"
        UNAVAILABLE = "unavailable", "لا يوجد رقم مرتبط بتسمية واضحة"

    class IntegrityStatus(models.TextChoices):
        VERIFIED = "verified", "سلامة الصفحات والملف مؤكدة"
        WARNING = "warning", "تعذر إكمال بعض فحوص السلامة"
        FAILED = "failed", "فشل فحص الملف أو نطاق الصفحات"

    class BusinessStatus(models.TextChoices):
        NOT_VERIFIED = "not_verified", "غير متحقق من مصدر محاسبي خارجي"
        WARNING = "warning", "تنبيهات تحقق داخلية"

    document = models.OneToOneField(
        "documents.Document",
        on_delete=models.CASCADE,
        related_name="quality_report",
    )
    overall_status = models.CharField(
        max_length=16, choices=OverallStatus.choices,
        default=OverallStatus.WARNING, db_index=True,
    )
    ocr_status = models.CharField(
        max_length=16, choices=OCRStatus.choices,
        default=OCRStatus.UNAVAILABLE, db_index=True,
    )
    integrity_status = models.CharField(
        max_length=16, choices=IntegrityStatus.choices,
        default=IntegrityStatus.WARNING,
    )
    business_status = models.CharField(
        max_length=16, choices=BusinessStatus.choices,
        default=BusinessStatus.NOT_VERIFIED,
    )
    ocr_confidence = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    agreement_count = models.PositiveSmallIntegerField(default=0)
    distinct_dpi_count = models.PositiveSmallIntegerField(default=0)
    expected_pdf_pages = models.PositiveIntegerField(default=0)
    actual_pdf_pages = models.PositiveIntegerField(null=True, blank=True)
    findings = models.JSONField(default=list, blank=True)
    metrics = models.JSONField(default=dict, blank=True)
    engine_version = models.CharField(max_length=24, default="1.0")
    evaluated_at = models.DateTimeField(auto_now=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-evaluated_at"]
        indexes = [
            models.Index(fields=["overall_status", "evaluated_at"], name="quality_status_eval_idx"),
        ]

    def __str__(self) -> str:
        return f"Quality report for document {self.document_id}: {self.overall_status}"
