from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("documents", "0001_initial")]

    operations = [
        migrations.AlterField(
            model_name="document",
            name="document_type",
            field=models.CharField(db_index=True, default="unknown", max_length=32),
        ),
        migrations.AddField(
            model_name="document",
            name="type_confidence",
            field=models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True),
        ),
        migrations.AddField(
            model_name="document",
            name="document_date_text",
            field=models.CharField(blank=True, db_index=True, max_length=24),
        ),
        migrations.AddField(
            model_name="document",
            name="supplier_name",
            field=models.CharField(blank=True, db_index=True, max_length=180),
        ),
        migrations.AddField(
            model_name="document",
            name="supplier_invoice_reference",
            field=models.CharField(blank=True, db_index=True, max_length=64),
        ),
        migrations.AddIndex(
            model_name="document",
            index=models.Index(fields=["document_type", "status", "created_at"], name="doc_type_status_date_idx"),
        ),
    ]
