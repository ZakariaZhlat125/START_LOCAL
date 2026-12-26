from django.contrib import admin

from .models import DocumentQualityReport


@admin.register(DocumentQualityReport)
class DocumentQualityReportAdmin(admin.ModelAdmin):
    list_display = (
        "document", "overall_status", "ocr_status", "integrity_status",
        "business_status", "agreement_count", "distinct_dpi_count", "evaluated_at",
    )
    list_filter = ("overall_status", "ocr_status", "integrity_status", "business_status")
    search_fields = ("document__document_number", "document__upload__original_filename")
    readonly_fields = (
        "document", "overall_status", "ocr_status", "integrity_status", "business_status",
        "ocr_confidence", "agreement_count", "distinct_dpi_count", "expected_pdf_pages",
        "actual_pdf_pages", "findings", "metrics", "engine_version", "evaluated_at", "created_at",
    )
