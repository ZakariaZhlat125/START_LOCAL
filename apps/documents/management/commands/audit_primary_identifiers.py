from django.core.management.base import BaseCommand
from django.db.models import Count, Q

from apps.documents.models import Document
from engines.naming.normalization import normalize_number


class Command(BaseCommand):
    help = "Audit the one-primary-identifier-per-document invariant."

    def add_arguments(self, parser):
        parser.add_argument("--examples", type=int, default=20)

    def handle(self, *args, **options):
        examples = max(0, min(int(options["examples"]), 100))
        base = Document.objects.all().annotate(
            primary_count=Count("identifiers", filter=Q(identifiers__is_primary=True))
        )
        with_main = base.exclude(document_number="")
        missing_primary = with_main.filter(primary_count=0)
        multiple_primary = base.filter(primary_count__gt=1)
        primary_without_main = base.filter(document_number="", primary_count__gt=0)

        mismatches = []
        for document in with_main.prefetch_related("identifiers").iterator(chunk_size=500):
            primary = next((item for item in document.identifiers.all() if item.is_primary), None)
            if primary and normalize_number(primary.value) != normalize_number(document.document_number):
                mismatches.append((document.pk, document.document_number, primary.field_key, primary.value))

        self.stdout.write(self.style.SUCCESS("Primary identifier audit"))
        self.stdout.write(f"Documents: {base.count()}")
        self.stdout.write(f"Documents with main number: {with_main.count()}")
        self.stdout.write(f"Documents with exactly one primary: {base.filter(primary_count=1).count()}")
        self.stdout.write(f"Documents with main number but no primary: {missing_primary.count()}")
        self.stdout.write(f"Documents with multiple primaries: {multiple_primary.count()}")
        self.stdout.write(f"Documents without main number but with primary: {primary_without_main.count()}")
        self.stdout.write(f"Primary/document-number mismatches: {len(mismatches)}")

        if examples:
            for title, queryset in (
                ("Missing primary examples", missing_primary),
                ("Multiple primary examples", multiple_primary),
            ):
                rows = list(queryset.values("id", "upload_id", "ordinal", "document_number", "document_type")[:examples])
                if rows:
                    self.stdout.write(title + ":")
                    for row in rows:
                        self.stdout.write(str(row))
            for row in mismatches[:examples]:
                self.stdout.write(f"Mismatch: document={row[0]} main={row[1]!r} primary={row[2]}:{row[3]!r}")

        if missing_primary.exists() or multiple_primary.exists() or primary_without_main.exists() or mismatches:
            self.stdout.write(self.style.WARNING("Review the exceptions above; do not auto-delete identifiers."))
        else:
            self.stdout.write(self.style.SUCCESS("PASS: every named document has one matching primary identifier; no document has more than one."))
