from __future__ import annotations

from collections import defaultdict

from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.ingestion.models import Upload
from apps.recognition.models import NumberCandidate
from engines.naming.extraction import extract_number_candidates


class Command(BaseCommand):
    help = (
        "Re-parse existing OCRRun.raw_text with the current field-boundary parser. "
        "It never runs OCR or rewrites PDF files. Dry-run by default."
    )

    def add_arguments(self, parser):
        parser.add_argument("--upload-id", type=int, required=True)
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Persist candidate corrections. Without this flag, only preview changes.",
        )

    def handle(self, *args, **options):
        upload_id = options["upload_id"]
        apply_changes = options["apply"]
        try:
            upload = Upload.objects.get(pk=upload_id)
        except Upload.DoesNotExist as exc:
            raise CommandError(f"Upload {upload_id} does not exist.") from exc

        totals = defaultdict(int)
        documents = (
            upload.documents.filter(review_required=True)
            .exclude(status="reviewed")
            .prefetch_related("ocr_runs", "number_candidates", "review_decisions")
            .order_by("ordinal")
        )

        for document in documents:
            if document.review_decisions.exists():
                totals["skipped_manual_review"] += 1
                continue

            old_rows = list(document.number_candidates.select_related("ocr_run"))
            if any(row.accepted for row in old_rows):
                totals["skipped_accepted_candidates"] += 1
                continue

            runs = [run for run in document.ocr_runs.all() if run.raw_text]
            if not runs:
                totals["skipped_without_saved_ocr_text"] += 1
                continue

            old_by_key = {}
            for row in old_rows:
                if row.ocr_run_id is None:
                    continue
                key = (row.ocr_run_id, row.source, row.field_key, row.normalized_value)
                old_by_key[key] = row

            parsed_by_key = {}
            for run in runs:
                for candidate in extract_number_candidates(run.raw_text):
                    key = (run.pk, run.source, candidate.field_key, candidate.normalized_value)
                    parsed_by_key.setdefault(key, (run, candidate))

            matched = []
            added = []
            for key, (run, candidate) in parsed_by_key.items():
                old = old_by_key.get(key)
                if old is not None:
                    matched.append((old, candidate))
                    continue
                added.append(NumberCandidate(
                    document=document,
                    ocr_run=run,
                    source=run.source,
                    page_number=run.page_number,
                    field_key=candidate.field_key,
                    priority=candidate.priority,
                    value=candidate.value[:100],
                    normalized_value=candidate.normalized_value[:100],
                    label=candidate.label[:80],
                    context=candidate.context[:500],
                    # Confidence is deliberately left unknown for newly found
                    # candidates. OCRRun stores the page average, not the exact
                    # label-line confidence; using it as if it were line-level
                    # evidence could incorrectly auto-approve a number.
                    confidence=None,
                    accepted=False,
                ))

            retained_keys = set(parsed_by_key)
            excluded = [
                row for row in old_rows
                if row.ocr_run_id is not None
                and (row.ocr_run_id, row.source, row.field_key, row.normalized_value) not in retained_keys
                and row.field_key != "legacy_nonprimary"
            ]

            totals["documents_scanned"] += 1
            totals["matched_existing"] += len(matched)
            totals["new_unscored"] += len(added)
            totals["excluded_legacy_candidates"] += len(excluded)

            self.stdout.write(
                f"{'WOULD_REFRESH' if not apply_changes else 'REFRESH'} "
                f"document={document.pk} ordinal={document.ordinal} "
                f"matched={len(matched)} new_unscored={len(added)} "
                f"excluded={len(excluded)}"
            )

            if apply_changes:
                with transaction.atomic():
                    for old, candidate in matched:
                        changed = []
                        if old.label != candidate.label[:80]:
                            old.label = candidate.label[:80]
                            changed.append("label")
                        if old.context != candidate.context[:500]:
                            old.context = candidate.context[:500]
                            changed.append("context")
                        if changed:
                            old.save(update_fields=changed)
                    for old in excluded:
                        old.field_key = "legacy_nonprimary"
                        old.priority = 0
                        old.accepted = False
                        old.save(update_fields=["field_key", "priority", "accepted"])
                    if added:
                        NumberCandidate.objects.bulk_create(added, batch_size=500)

        self.stdout.write("")
        self.stdout.write(f"Upload: {upload.pk} — {upload.original_filename}")
        for key in (
            "documents_scanned", "matched_existing", "new_unscored",
            "excluded_legacy_candidates", "skipped_manual_review",
            "skipped_accepted_candidates", "skipped_without_saved_ocr_text",
        ):
            self.stdout.write(f"{key}: {totals[key]}")

        if not apply_changes:
            self.stdout.write(self.style.WARNING(
                "DRY RUN ONLY. No database rows were changed. Re-run with --apply to "
                "exclude stale candidates that cross field boundaries and refresh stored "
                "contexts. OCR and PDF files remain untouched."
            ))
        else:
            self.stdout.write(self.style.SUCCESS(
                "Saved OCR candidates refreshed. Old false positives were retained as "
                "legacy_nonprimary audit rows. Exact candidate confidence was preserved; "
                "new candidates have no confidence and cannot be auto-approved on their own."
            ))
