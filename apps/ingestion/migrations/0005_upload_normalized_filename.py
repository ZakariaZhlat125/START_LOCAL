from __future__ import annotations

import re
import unicodedata

from django.db import migrations, models

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_ARABIC_LETTERS = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ـ": ""})
_DIACRITICS = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED]")
_WHITESPACE = re.compile(r"\s+")


def normalize_name(value):
    text = str(value or "").replace("\\", "/").rsplit("/", 1)[-1]
    text = unicodedata.normalize("NFKC", text)
    text = _WHITESPACE.sub(" ", text).strip()
    return text.casefold()[:255]


def normalize_search_name(value):
    text = str(value or "").replace("\\", "/").rsplit("/", 1)[-1]
    text = unicodedata.normalize("NFKC", text)
    text = text.translate(_ARABIC_DIGITS).translate(_ARABIC_LETTERS)
    text = _DIACRITICS.sub("", text).replace("：", ":").replace("﹕", ":")
    text = text.casefold()
    for separator in ("_", "-", ".", "/", "\\"):
        text = text.replace(separator, " ")
    return " ".join(text.split())[:512]


def backfill_normalized_filenames(apps, schema_editor):
    Upload = apps.get_model("ingestion", "Upload")
    last_pk = 0
    while True:
        batch = list(
            Upload.objects.filter(pk__gt=last_pk)
            .only("id", "original_filename")
            .order_by("pk")[:1000]
        )
        if not batch:
            break
        for upload in batch:
            upload.normalized_filename = normalize_name(upload.original_filename)
            upload.search_normalized_filename = normalize_search_name(upload.original_filename)
        Upload.objects.bulk_update(
            batch, ["normalized_filename", "search_normalized_filename"], batch_size=1000
        )
        last_pk = batch[-1].pk


def create_postgres_filename_search_index(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS smartarchive_upload_search_name_trgm "
            "ON ingestion_upload USING gin (search_normalized_filename gin_trgm_ops)"
        )


def drop_postgres_filename_search_index(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("DROP INDEX IF EXISTS smartarchive_upload_search_name_trgm")


class Migration(migrations.Migration):
    dependencies = [("ingestion", "0004_upload_separator_barcode")]

    operations = [
        migrations.AddField(
            model_name="upload",
            name="normalized_filename",
            field=models.CharField(blank=True, default="", max_length=255),
        ),
        migrations.AddField(
            model_name="upload",
            name="search_normalized_filename",
            field=models.CharField(blank=True, default="", max_length=512),
        ),
        migrations.RunPython(backfill_normalized_filenames, migrations.RunPython.noop),
        migrations.AddIndex(
            model_name="upload",
            index=models.Index(fields=["owner", "normalized_filename"], name="upload_owner_name_idx"),
        ),
        migrations.RunPython(create_postgres_filename_search_index, drop_postgres_filename_search_index),
    ]
