from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    initial = True
    dependencies = [("documents", "0001_initial")]
    operations = [
        migrations.CreateModel(
            name="OCRRun",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("source", models.CharField(choices=[("pdf_text", "PDF text layer"), ("tesseract", "Tesseract OCR")], max_length=16)),
                ("dpi", models.PositiveSmallIntegerField(default=0)),
                ("psm", models.PositiveSmallIntegerField(default=0)),
                ("language", models.CharField(blank=True, max_length=40)),
                ("elapsed_ms", models.PositiveIntegerField(default=0)),
                ("average_confidence", models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True)),
                ("raw_text", models.TextField(blank=True)),
                ("error_message", models.CharField(blank=True, max_length=500)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("document", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="ocr_runs", to="documents.document")),
            ],
            options={"ordering": ["created_at"]},
        ),
        migrations.CreateModel(
            name="NumberCandidate",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("source", models.CharField(choices=[("pdf_text", "PDF text"), ("tesseract", "Tesseract")], max_length=16)),
                ("value", models.CharField(max_length=100)),
                ("normalized_value", models.CharField(db_index=True, max_length=100)),
                ("label", models.CharField(blank=True, max_length=80)),
                ("context", models.CharField(blank=True, max_length=500)),
                ("confidence", models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True)),
                ("accepted", models.BooleanField(default=False)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("document", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="number_candidates", to="documents.document")),
                ("ocr_run", models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.CASCADE, related_name="candidates", to="recognition.ocrrun")),
            ],
            options={"ordering": ["-confidence", "created_at"]},
        ),
        migrations.AddIndex(model_name="ocrrun", index=models.Index(fields=["document", "source"], name="ocrrun_doc_source_idx")),
        migrations.AddIndex(model_name="numbercandidate", index=models.Index(fields=["document", "normalized_value"], name="candidate_doc_value_idx")),
    ]
