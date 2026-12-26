from django.db import migrations


def create_postgres_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        cursor.execute("CREATE EXTENSION IF NOT EXISTS pg_trgm")
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS smartarchive_doc_number_trgm "
            "ON documents_document USING gin (document_number gin_trgm_ops)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS smartarchive_doc_name_trgm "
            "ON documents_document USING gin (suggested_name gin_trgm_ops)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS smartarchive_doc_text_trgm "
            "ON documents_document USING gin (normalized_text gin_trgm_ops)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS smartarchive_supplier_name_trgm "
            "ON documents_document USING gin (supplier_name gin_trgm_ops)"
        )
        cursor.execute(
            "CREATE INDEX IF NOT EXISTS smartarchive_upload_name_trgm "
            "ON ingestion_upload USING gin (original_filename gin_trgm_ops)"
        )


def drop_postgres_indexes(apps, schema_editor):
    if schema_editor.connection.vendor != "postgresql":
        return
    with schema_editor.connection.cursor() as cursor:
        for name in (
            "smartarchive_doc_number_trgm",
            "smartarchive_doc_name_trgm",
            "smartarchive_doc_text_trgm",
            "smartarchive_supplier_name_trgm",
            "smartarchive_upload_name_trgm",
        ):
            cursor.execute(f"DROP INDEX IF EXISTS {name}")


class Migration(migrations.Migration):
    dependencies = [
        ("documents", "0002_document_intelligence_metadata"),
        ("ingestion", "0002_job_metrics_and_upload_size"),
    ]

    operations = [migrations.RunPython(create_postgres_indexes, drop_postgres_indexes)]
