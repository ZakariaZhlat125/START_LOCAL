from django.contrib import admin
from .models import AuditEvent

@admin.register(AuditEvent)
class AuditEventAdmin(admin.ModelAdmin):
    list_display = ["id", "actor", "action", "entity_type", "entity_id", "created_at"]
    list_filter = ["action", "entity_type", "created_at"]
    search_fields = ["entity_id", "action"]
    readonly_fields = [field.name for field in AuditEvent._meta.fields]
