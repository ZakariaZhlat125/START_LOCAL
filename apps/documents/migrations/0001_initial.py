import uuid
from django.db import migrations, models
import django.db.models.deletion
import apps.documents.models


class Migration(migrations.Migration):
    initial = True
    dependencies = [("ingestion", "0001_initial")]
    operations = [
        migrations.CreateModel(
            name="Document",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("public_id", models.UUIDField(db_index=True, default=uuid.uuid4, editable=False, unique=True)),
                ("ordinal", models.PositiveIntegerField()),
                ("start_page", models.PositiveIntegerField(help_text="1-based inclusive source page")),
                ("end_page", models.PositiveIntegerField(help_text="1-based inclusive source page")),
                ("separator_before", models.BooleanField(default=False)),
                ("separator_after", models.BooleanField(default=False)),
                ("barcode_values", models.JSONField(blank=True, default=list)),
                ("output_file", models.FileField(blank=True, upload_to=apps.documents.models.document_file_path)),
                ("document_number", models.CharField(blank=True, db_index=True, max_length=100)),
                ("suggested_name", models.CharField(blank=True, max_length=160)),
                ("document_type", models.CharField(blank=True, max_length=80)),
                ("status", models.CharField(choices=[("processing", "قيد المعالجة"), ("identified", "تم التعرف"), ("needs_review", "تحتاج مراجعة"), ("reviewed", "تمت المراجعة"), ("failed", "تعذر المعالجة")], db_index=True, default="processing", max_length=20)),
                ("review_required", models.BooleanField(db_index=True, default=True)),
                ("review_reason", models.CharField(blank=True, max_length=255)),
                ("confidence", models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True)),
                ("ocr_text", models.TextField(blank=True)),
                ("normalized_text", models.TextField(blank=True)),
                ("processing_error", models.TextField(blank=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("upload", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="documents", to="ingestion.upload")),
            ],
            options={"ordering": ["ordinal"]},
        ),
        migrations.AddConstraint(model_name="document", constraint=models.UniqueConstraint(fields=("upload", "ordinal"), name="uniq_upload_document_ordinal")),
        migrations.AddIndex(model_name="document", index=models.Index(fields=["upload", "status"], name="doc_upload_status_idx")),
    ]
