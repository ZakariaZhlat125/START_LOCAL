from django.contrib import admin
from .models import Document, DocumentIdentifier


@admin.register(Document)
class DocumentAdmin(admin.ModelAdmin):
    list_display = ["id", "upload", "ordinal", "document_number", "document_type", "status", "review_required", "is_deleted"]
    list_filter = ["status", "review_required", "document_type", "is_deleted"]
    search_fields = ["document_number", "suggested_name", "ocr_text", "identifiers__value"]
    readonly_fields = [field.name for field in Document._meta.fields]


@admin.register(DocumentIdentifier)
class DocumentIdentifierAdmin(admin.ModelAdmin):
    list_display = ["document", "field_key", "value", "source", "is_primary", "is_verified"]
    list_filter = ["field_key", "source", "is_primary", "is_verified"]
    search_fields = ["value", "normalized_value", "document__document_number"]
    readonly_fields = ["is_primary"]
