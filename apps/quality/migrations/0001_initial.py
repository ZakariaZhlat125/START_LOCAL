from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    initial = True
    dependencies = [("documents", "0003_postgres_fast_search")]

    operations = [
        migrations.CreateModel(
            name="DocumentQualityReport",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("overall_status", models.CharField(choices=[("verified", "اجتاز فحوص القراءة وسلامة الأرشفة"), ("warning", "اجتاز مع تنبيهات"), ("review", "يتطلب مراجعة"), ("failed", "فشل فحص سلامة الملف")], db_index=True, default="warning", max_length=16)),
                ("ocr_status", models.CharField(choices=[("verified", "القراءة مدعومة بأدلة مستقلة"), ("warning", "الأدلة غير كافية أو الثقة منخفضة"), ("review", "قراءات متعارضة"), ("unavailable", "لا يوجد رقم مرتبط بتسمية واضحة")], db_index=True, default="unavailable", max_length=16)),
                ("integrity_status", models.CharField(choices=[("verified", "سلامة الصفحات والملف مؤكدة"), ("warning", "تعذر إكمال بعض فحوص السلامة"), ("failed", "فشل فحص الملف أو نطاق الصفحات")], default="warning", max_length=16)),
                ("business_status", models.CharField(choices=[("not_verified", "غير متحقق من مصدر محاسبي خارجي"), ("warning", "تنبيهات تحقق داخلية")], default="not_verified", max_length=16)),
                ("ocr_confidence", models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True)),
                ("agreement_count", models.PositiveSmallIntegerField(default=0)),
                ("distinct_dpi_count", models.PositiveSmallIntegerField(default=0)),
                ("expected_pdf_pages", models.PositiveIntegerField(default=0)),
                ("actual_pdf_pages", models.PositiveIntegerField(blank=True, null=True)),
                ("findings", models.JSONField(blank=True, default=list)),
                ("metrics", models.JSONField(blank=True, default=dict)),
                ("engine_version", models.CharField(default="1.0", max_length=24)),
                ("evaluated_at", models.DateTimeField(auto_now=True, db_index=True)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("document", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE, related_name="quality_report", to="documents.document")),
            ],
            options={"ordering": ["-evaluated_at"]},
        ),
        migrations.AddIndex(
            model_name="documentqualityreport",
            index=models.Index(fields=["overall_status", "evaluated_at"], name="quality_status_eval_idx"),
        ),
    ]
