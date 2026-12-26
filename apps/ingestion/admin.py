from django.contrib import admin
from .models import ProcessingJob, Upload


class ProcessingJobInline(admin.StackedInline):
    model = ProcessingJob
    extra = 0
    readonly_fields = ["status", "stage", "progress", "attempt_count", "task_id", "last_error", "heartbeat_at"]


@admin.register(Upload)
class UploadAdmin(admin.ModelAdmin):
    list_display = ["id", "original_filename", "owner", "status", "total_pages", "document_count", "created_at", "deleted_at"]
    list_filter = ["status", "deleted_at", "created_at"]
    search_fields = ["original_filename", "sha256", "owner__username"]
    readonly_fields = ["public_id", "sha256", "total_pages", "separator_pages", "document_count", "created_at", "started_at", "finished_at", "deleted_at"]
    inlines = [ProcessingJobInline]


@admin.register(ProcessingJob)
class ProcessingJobAdmin(admin.ModelAdmin):
    list_display = ["id", "upload", "status", "stage", "progress", "attempt_count", "updated_at"]
    list_filter = ["status", "stage"]
    readonly_fields = [field.name for field in ProcessingJob._meta.fields]
