from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion
import unicodedata


def backfill_document_identifiers(apps, schema_editor):
    Document = apps.get_model("documents", "Document")
    NumberCandidate = apps.get_model("recognition", "NumberCandidate")
    DocumentIdentifier = apps.get_model("documents", "DocumentIdentifier")

    primary_by_type = {
        "purchase_return": {"return_number"},
        "journal_entry": {"journal_number"},
        "tax_invoice": {"invoice_serial", "invoice_number"},
        "sales_invoice": {"sales_invoice_number", "invoice_serial", "invoice_number"},
        "purchase_invoice": {"purchase_invoice_number", "invoice_number", "document_number"},
    }

    def normalize_value(raw):
        text = unicodedata.normalize("NFKC", str(raw or "")).upper()
        output = []
        for char in text:
            if char.isspace() or char in "\u200b\u200c\u200d\ufeff":
                continue
            try:
                output.append(str(unicodedata.digit(char)))
            except (TypeError, ValueError):
                output.append(char)
        return "".join(output).replace("/", "-").replace("\\", "-").strip(" .,:;#-_")
    pending = []
    seen = set()

    def add(document_id, field_key, label, value, normalized, source, confidence=None, primary=False, verified=False):
        value = str(value or "").strip()
        normalized = str(normalized or "").strip()
        if not value or not normalized:
            return
        key = (document_id, field_key, normalized, source)
        if key in seen:
            return
        seen.add(key)
        pending.append(DocumentIdentifier(
            document_id=document_id,
            field_key=field_key,
            label=(label or field_key)[:120],
            value=value[:100],
            normalized_value=normalized[:100],
            source=source,
            confidence=confidence,
            is_primary=primary,
            is_verified=verified,
        ))

    docs = {doc.pk: doc for doc in Document.objects.all().iterator()}
    accepted_main_sources = {}
    for candidate in NumberCandidate.objects.all().iterator():
        doc = docs.get(candidate.document_id)
        if doc is None:
            continue
        if (
            candidate.accepted
            and doc.document_number
            and normalize_value(candidate.normalized_value) == normalize_value(doc.document_number)
        ):
            accepted_main_sources.setdefault(doc.pk, candidate.source)
        add(
            candidate.document_id,
            candidate.field_key or "other_reference",
            candidate.label,
            candidate.value,
            candidate.normalized_value,
            candidate.source,
            candidate.confidence,
            (candidate.field_key in primary_by_type.get(doc.document_type, set())),
            candidate.accepted,
        )

    for doc in docs.values():
        if doc.document_number:
            key = {
                "purchase_return": "return_number",
                "journal_entry": "journal_number",
                "tax_invoice": "invoice_serial",
                "sales_invoice": "sales_invoice_number",
                "purchase_invoice": "purchase_invoice_number",
            }.get(doc.document_type, "document_number")
            source = "manual" if doc.status == "reviewed" else accepted_main_sources.get(doc.pk, "tesseract")
            value = doc.document_number
            add(
                doc.pk, key, "رقم المستند المعتمد", value, normalize_value(value),
                source, doc.confidence, True, doc.status == "reviewed" or not doc.review_required,
            )
        if doc.supplier_invoice_reference:
            value = doc.supplier_invoice_reference
            add(
                doc.pk, "supplier_invoice_reference", "مرجع فاتورة المورد", value,
                normalize_value(value), "tesseract", None, False, False,
            )
        for barcode in (doc.barcode_values or []):
            value = str(barcode).strip()
            if value:
                add(
                    doc.pk, "barcode_value", "باركود داخل المستند", value,
                    normalize_value(value), "barcode", None, False, False,
                )

    DocumentIdentifier.objects.bulk_create(pending, batch_size=1000, ignore_conflicts=True)


def reverse_backfill(apps, schema_editor):
    # Identifier rows are an additive index. Keep them when rolling back schema
    # unless the entire new table is removed by the reverse CreateModel step.
    pass


class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0003_postgres_fast_search"),
        ("recognition", "0002_candidate_context_and_ocr_profiles"),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name="document",
            name="is_deleted",
            field=models.BooleanField(db_index=True, default=False),
        ),
        migrations.AddField(
            model_name="document",
            name="deleted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="document",
            name="deleted_by",
            field=models.ForeignKey(
                blank=True,
                null=True,
                on_delete=django.db.models.deletion.SET_NULL,
                related_name="deleted_smartarchive_documents",
                to=settings.AUTH_USER_MODEL,
            ),
        ),
        migrations.CreateModel(
            name="DocumentIdentifier",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("field_key", models.CharField(db_index=True, max_length=48)),
                ("label", models.CharField(blank=True, max_length=120)),
                ("value", models.CharField(max_length=100)),
                ("normalized_value", models.CharField(db_index=True, max_length=100)),
                ("source", models.CharField(choices=[("pdf_text", "طبقة نص PDF"), ("tesseract", "OCR"), ("barcode", "باركود"), ("manual", "إدخال يدوي")], max_length=16)),
                ("confidence", models.DecimalField(blank=True, decimal_places=2, max_digits=5, null=True)),
                ("is_primary", models.BooleanField(db_index=True, default=False)),
                ("is_verified", models.BooleanField(db_index=True, default=False)),
                ("notes", models.CharField(blank=True, max_length=255)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("document", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE, related_name="identifiers", to="documents.document")),
            ],
            options={"ordering": ["-is_primary", "field_key", "id"]},
        ),
        migrations.AddConstraint(
            model_name="documentidentifier",
            constraint=models.UniqueConstraint(fields=("document", "field_key", "normalized_value", "source"), name="docid_doc_key_value_src_uq"),
        ),
        migrations.AddIndex(
            model_name="documentidentifier",
            index=models.Index(fields=["document", "field_key"], name="docid_doc_field_idx"),
        ),
        migrations.AddIndex(
            model_name="documentidentifier",
            index=models.Index(fields=["document", "is_primary"], name="docid_doc_primary_idx"),
        ),
        migrations.RunPython(backfill_document_identifiers, reverse_backfill),
    ]
