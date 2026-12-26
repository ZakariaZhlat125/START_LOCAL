import uuid
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import apps.ingestion.models


class Migration(migrations.Migration):
    initial = True
    dependencies = [migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(
            name="Upload",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("public_id", models.UUIDField(db_index=True, default=uuid.uuid4, editable=False, unique=True)),
                ("original_filename", models.CharField(max_length=255)),
                ("source_file", models.FileField(upload_to=apps.ingestion.models.source_upload_path)),
                ("sha256", models.CharField(blank=True, db_index=True, max_length=64)),
                ("status", models.CharField(choices=[("queued", "في قائمة الانتظار"), ("processing", "قيد المعالجة"), ("completed", "مكتمل"), ("partial", "مكتمل مع ملاحظات"), ("failed", "فشل")], db_index=True, default="queued", max_length=16)),
                ("total_pages", models.PositiveIntegerField(default=0)),
                ("separator_pages", models.PositiveIntegerField(default=0)),
                ("document_count", models.PositiveIntegerField(default=0)),
                ("error_message", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True, db_index=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("owner", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="archive_uploads", to=settings.AUTH_USER_MODEL)),
            ],
            options={"ordering": ["-created_at"]},
        ),
        migrations.CreateModel(
            name="ProcessingJob",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("status", models.CharField(choices=[("queued", "Queued"), ("running", "Running"), ("completed", "Completed"), ("failed", "Failed")], db_index=True, default="queued", max_length=16)),
                ("stage", models.CharField(default="queued", max_length=40)),
                ("progress", models.PositiveSmallIntegerField(default=0)),
                ("attempt_count", models.PositiveSmallIntegerField(default=0)),
                ("task_id", models.CharField(blank=True, max_length=80)),
                ("last_error", models.TextField(blank=True)),
                ("started_at", models.DateTimeField(blank=True, null=True)),
                ("heartbeat_at", models.DateTimeField(blank=True, null=True)),
                ("finished_at", models.DateTimeField(blank=True, null=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("upload", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="processing_job", to="ingestion.upload")),
            ],
        ),
        migrations.AddIndex(model_name="upload", index=models.Index(fields=["owner", "status", "-created_at"], name="upload_owner_status_idx")),
        migrations.AddIndex(model_name="processingjob", index=models.Index(fields=["status", "updated_at"], name="job_status_updated_idx")),
    ]
