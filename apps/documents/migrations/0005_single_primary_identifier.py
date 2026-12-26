import unicodedata

from django.db import migrations, models


FIELD_ORDER = {
    "purchase_return": ("return_number",),
    "journal_entry": ("journal_number",),
    "tax_invoice": ("sales_invoice_number", "invoice_serial", "invoice_number"),
    "sales_invoice": ("sales_invoice_number", "invoice_serial", "invoice_number"),
    "purchase_invoice": ("purchase_invoice_number", "invoice_number", "document_number"),
    "unknown": ("document_number", "invoice_serial", "invoice_number", "journal_number", "return_number", "sales_invoice_number", "purchase_invoice_number"),
}
SOURCE_ORDER = {"manual": 0, "pdf_text": 1, "tesseract": 2, "barcode": 3, "legacy": 4}
LABELS = {
    "purchase_return": "رقم المردود",
    "journal_entry": "رقم القيد اليومي",
    "tax_invoice": "الرقم التسلسلي للفاتورة",
    "sales_invoice": "رقم فاتورة المبيعات",
    "purchase_invoice": "رقم فاتورة المشتريات",
    "unknown": "رقم المستند",
}


def normalize(value):
    text = unicodedata.normalize("NFKC", str(value or "")).upper().strip()
    output = []
    for char in text:
        if char.isspace() or char in "\u200b\u200c\u200d\ufeff":
            continue
        try:
            output.append(str(unicodedata.digit(char)))
        except (TypeError, ValueError):
            output.append(char)
    return "".join(output).replace("/", "-").replace("\\", "-").strip(" .,:;#-_")


def normalize_single_primary(apps, schema_editor):
    db = schema_editor.connection.alias
    Document = apps.get_model("documents", "Document")
    DocumentIdentifier = apps.get_model("documents", "DocumentIdentifier")
    NumberCandidate = apps.get_model("recognition", "NumberCandidate")

    documents_seen = 0
    primary_created = 0
    no_number = 0
    for document in Document.objects.using(db).all().iterator(chunk_size=500):
        documents_seen += 1
        related = DocumentIdentifier.objects.using(db).filter(document_id=document.pk)
        related.filter(is_primary=True).update(is_primary=False)
        main_value = str(document.document_number or "").strip()
        normalized_main = normalize(main_value)
        if not normalized_main:
            no_number += 1
            continue

        preferred = FIELD_ORDER.get(document.document_type, FIELD_ORDER["unknown"])
        rank_by_key = {key: index for index, key in enumerate(preferred)}
        rows = list(related.all())
        matches = [
            row for row in rows
            if row.field_key in rank_by_key
            and (normalize(row.normalized_value) == normalized_main or normalize(row.value) == normalized_main)
        ]

        if matches:
            def row_rank(row):
                confidence = float(row.confidence) if row.confidence is not None else -1.0
                return (
                    rank_by_key.get(row.field_key, 999),
                    0 if row.is_verified else 1,
                    SOURCE_ORDER.get(row.source, 9),
                    -confidence,
                    row.pk,
                )
            chosen = min(matches, key=row_rank)
            DocumentIdentifier.objects.using(db).filter(pk=chosen.pk).update(is_primary=True)
            continue

        # Recover provenance from a matching OCR candidate if the structured
        # backfill did not retain the canonical row. Otherwise mark it as a
        # legacy migration value rather than falsely labelling it manual/OCR.
        candidate_rows = []
        for candidate in NumberCandidate.objects.using(db).filter(document_id=document.pk).iterator():
            if candidate.field_key in rank_by_key and (
                normalize(candidate.normalized_value) == normalized_main
                or normalize(candidate.value) == normalized_main
            ):
                candidate_rows.append(candidate)
        if candidate_rows:
            def candidate_rank(candidate):
                confidence = float(candidate.confidence) if candidate.confidence is not None else -1.0
                return (
                    rank_by_key.get(candidate.field_key, 999),
                    0 if candidate.accepted else 1,
                    SOURCE_ORDER.get(candidate.source, 9),
                    -confidence,
                    candidate.pk,
                )
            candidate = min(candidate_rows, key=candidate_rank)
            source = candidate.source if candidate.source in {"pdf_text", "tesseract"} else "legacy"
            field_key = candidate.field_key
            label = candidate.label or LABELS.get(document.document_type, "رقم المستند")
            confidence = candidate.confidence
            verified = bool(candidate.accepted or not document.review_required)
        else:
            source = "manual" if document.status == "reviewed" else "legacy"
            field_key = preferred[0] if preferred else "document_number"
            label = LABELS.get(document.document_type, "رقم المستند")
            confidence = document.confidence
            verified = bool(document.status == "reviewed" or not document.review_required)

        created = DocumentIdentifier.objects.using(db).create(
            document_id=document.pk,
            field_key=field_key,
            label=str(label or field_key)[:120],
            value=main_value[:100],
            normalized_value=normalized_main[:100],
            source=source,
            confidence=confidence,
            is_primary=True,
            is_verified=verified,
            notes="استعادة رابط الرقم الأساسي من بيانات الاسم القديمة" if source == "legacy" else "",
        )
        primary_created += 1

    print(
        f"Single-primary normalization: documents={documents_seen}, "
        f"fallback_identifiers_created={primary_created}, documents_without_main_number={no_number}"
    )


# This migration intentionally contains only data normalization and the choices-state
# update. The PostgreSQL partial unique constraint is added in 0006, after this
# migration transaction has committed, avoiding pending-trigger-events during index creation.
class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0004_document_management"),
        ("recognition", "0003_ocrrun_cache_hit"),
    ]

    operations = [
        migrations.RunPython(normalize_single_primary, migrations.RunPython.noop),
        migrations.AlterField(
            model_name="documentidentifier",
            name="source",
            field=models.CharField(
                choices=[
                    ("pdf_text", "طبقة نص PDF"),
                    ("tesseract", "OCR"),
                    ("barcode", "باركود"),
                    ("manual", "إدخال يدوي"),
                    ("legacy", "رقم موروث من السجل السابق"),
                ],
                max_length=16,
            ),
        ),
    ]
