from django.db import models


class OCRRun(models.Model):
    class Source(models.TextChoices):
        PDF_TEXT = "pdf_text", "PDF text layer"
        TESSERACT = "tesseract", "Tesseract OCR"

    document = models.ForeignKey("documents.Document", on_delete=models.CASCADE, related_name="ocr_runs")
    source = models.CharField(max_length=16, choices=Source.choices)
    page_number = models.PositiveSmallIntegerField(default=1)
    dpi = models.PositiveSmallIntegerField(default=0)
    psm = models.PositiveSmallIntegerField(default=0)
    preprocessing_profile = models.CharField(max_length=24, blank=True)
    language = models.CharField(max_length=40, blank=True)
    elapsed_ms = models.PositiveIntegerField(default=0)
    average_confidence = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    raw_text = models.TextField(blank=True)
    error_message = models.CharField(max_length=500, blank=True)
    cache_hit = models.BooleanField(default=False, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["document", "source"], name="ocrrun_doc_source_idx")]

    def __str__(self) -> str:
        return f"{self.source} · Document {self.document_id}"


class NumberCandidate(models.Model):
    class Source(models.TextChoices):
        PDF_TEXT = "pdf_text", "PDF text"
        TESSERACT = "tesseract", "Tesseract"

    document = models.ForeignKey("documents.Document", on_delete=models.CASCADE, related_name="number_candidates")
    ocr_run = models.ForeignKey(OCRRun, on_delete=models.CASCADE, null=True, blank=True, related_name="candidates")
    source = models.CharField(max_length=16, choices=Source.choices)
    page_number = models.PositiveSmallIntegerField(default=1)
    line_box = models.JSONField(blank=True, null=True)
    field_key = models.CharField(max_length=32, default="invoice_number", db_index=True)
    priority = models.PositiveSmallIntegerField(default=0)
    value = models.CharField(max_length=100)
    normalized_value = models.CharField(max_length=100, db_index=True)
    label = models.CharField(max_length=80, blank=True)
    context = models.CharField(max_length=500, blank=True)
    confidence = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    accepted = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-confidence", "created_at"]
        indexes = [
            models.Index(fields=["document", "normalized_value"], name="candidate_doc_value_idx"),
            models.Index(fields=["document", "field_key", "normalized_value"], name="candidate_field_value_idx"),
        ]

    def __str__(self) -> str:
        return f"{self.value} · Document {self.document_id}"
