from django.contrib import admin
from django.contrib.auth import views as auth_views
from django.conf import settings
from django.db import connection
from django.http import JsonResponse
from django.urls import path

from apps.documents import views as document_views
from apps.documents import pdf_page_views
from apps.documents import downloads as document_downloads
from apps.ingestion import views as ingestion_views
from apps.ingestion import lifecycle_views as upload_lifecycle_views
from apps.ingestion import bulk_downloads as upload_bulk_downloads
from apps.review import views as review_views
from apps.review import center as review_center_views


def health(request):
    checks = {"database": "ok", "redis": "skipped" if settings.CELERY_TASK_ALWAYS_EAGER else "ok"}
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except Exception:
        checks["database"] = "error"

    if not settings.CELERY_TASK_ALWAYS_EAGER:
        try:
            import redis
            redis.Redis.from_url(
                settings.REDIS_URL,
                socket_connect_timeout=1,
                socket_timeout=1,
            ).ping()
        except Exception:
            checks["redis"] = "error"

    healthy = all(value != "error" for value in checks.values())
    return JsonResponse(
        {"status": "ok" if healthy else "unhealthy", "service": "SmartArchive", "checks": checks},
        status=200 if healthy else 503,
    )


from apps.processing import task_center as phase4_task_views

urlpatterns = [
    path("documents/<int:document_id>/pages/", pdf_page_views.page_editor, name="document_page_editor"),
    path("documents/<int:document_id>/pages/image/<int:page>/", pdf_page_views.page_image, name="document_page_image"),
    path("tasks/", phase4_task_views.task_center, name="task_center"),
    path("tasks/<int:upload_id>/history/", phase4_task_views.task_history, name="task_history"),
    path("admin/", admin.site.urls),
    path("health/", health, name="health"),
    path("accounts/login/", auth_views.LoginView.as_view(template_name="registration/login.html"), name="login"),
    path("accounts/logout/", auth_views.LogoutView.as_view(), name="logout"),
    path("", ingestion_views.dashboard, name="dashboard"),
    path("uploads/", upload_bulk_downloads.upload_list, name="upload_list"),
    path("uploads/trash/", upload_lifecycle_views.upload_trash, name="upload_trash"),
    path("uploads/trash/restore-selected/", upload_lifecycle_views.restore_selected_uploads, name="restore_selected_uploads"),
    path("uploads/trash/permanently-delete-selected/", upload_lifecycle_views.permanently_delete_selected_uploads, name="permanently_delete_selected_uploads"),
    path("uploads/trash/<int:upload_id>/restore/", upload_lifecycle_views.restore_upload, name="restore_upload"),
    path("uploads/trash/<int:upload_id>/permanently-delete/", upload_lifecycle_views.permanently_delete_upload_view, name="permanently_delete_upload"),
    path("uploads/download-selected/", upload_bulk_downloads.download_selected_uploads_zip, name="download_selected_uploads_zip"),
    path("uploads/delete-selected/", upload_lifecycle_views.delete_selected_uploads, name="delete_selected_uploads"),
    path("uploads/<int:upload_id>/delete/", upload_lifecycle_views.delete_upload, name="delete_upload"),
    path("uploads/new/", ingestion_views.upload_pdf, name="upload_pdf"),
    path("uploads/check-duplicate-names/", ingestion_views.check_duplicate_upload_names, name="check_duplicate_upload_names"),
    path("uploads/<int:upload_id>/", ingestion_views.upload_detail, name="upload_detail"),
    path("uploads/<int:upload_id>/documents.zip/", document_downloads.download_upload_documents_zip, name="download_upload_documents_zip"),
    path("uploads/<int:upload_id>/source/", ingestion_views.download_source, name="download_source"),
    path("uploads/<int:upload_id>/retry/", ingestion_views.retry_upload, name="retry_upload"),
    path("uploads/<int:upload_id>/refresh-naming/", ingestion_views.refresh_saved_naming, name="refresh_saved_naming"),
    path("documents/", document_views.document_list, name="document_list"),
    path("documents/export.csv", document_views.export_documents_csv, name="export_documents_csv"),
    path("documents/trash/", document_views.document_trash, name="document_trash"),
    path("documents/<int:document_id>/", document_views.document_detail, name="document_detail"),
    path("documents/<int:document_id>/update/", document_views.update_document, name="document_update"),
    path("documents/<int:document_id>/delete/", document_views.soft_delete_document, name="document_delete"),
    path("documents/<int:document_id>/restore/", document_views.restore_document, name="document_restore"),
    path("documents/<int:document_id>/delete-permanently/", document_views.permanently_delete_document, name="document_permanently_delete"),
    path("documents/<int:document_id>/pdf/", document_views.document_pdf, name="document_pdf"),
    path("documents/<int:document_id>/download/", document_downloads.download_document, name="download_document"),
    path("documents/download-selected/", document_downloads.download_selected, name="download_selected"),
    path("review/center/", review_center_views.review_center, name="review_center"),
    path("review/center/<int:document_id>/confirm-sample/", review_center_views.confirm_precision_sample, name="confirm_precision_sample"),
    path("documents/<int:document_id>/review/", review_views.review_document, name="review_document"),
]

# NextGen read-only bridge
from config.nextgen_api import api as nextgen_read_api
urlpatterns += [path("nextgen-api/<str:section>/", nextgen_read_api, name="nextgen_read_api")]
