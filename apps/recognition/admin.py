from django.contrib import admin
from .models import NumberCandidate, OCRRun


@admin.register(OCRRun)
class OCRRunAdmin(admin.ModelAdmin):
    list_display = ["id", "document", "source", "dpi", "psm", "elapsed_ms", "average_confidence"]
    list_filter = ["source", "dpi", "psm"]
    search_fields = ["raw_text"]
    readonly_fields = [field.name for field in OCRRun._meta.fields]


@admin.register(NumberCandidate)
class NumberCandidateAdmin(admin.ModelAdmin):
    list_display = ["id", "document", "normalized_value", "source", "confidence", "accepted"]
    list_filter = ["source", "accepted"]
    search_fields = ["value", "normalized_value", "context"]
    readonly_fields = [field.name for field in NumberCandidate._meta.fields]
