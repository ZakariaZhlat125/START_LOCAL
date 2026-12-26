from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Count, F, Q
from django.utils import timezone

from apps.documents.models import Document
from apps.recognition.models import NumberCandidate
from apps.review.models import ReviewDecision


class Command(BaseCommand):
    help = (
        "Read-only report of automatic naming, human review, and OCR evidence "
        "for the selected period or upload."
    )

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30)
        parser.add_argument("--upload-id", type=int, default=None)
        parser.add_argument("--owner-id", type=int, default=None)
        parser.add_argument("--top", type=int, default=12)

    def handle(self, *args, **options):
        days = options["days"]
        top = options["top"]
        if days < 1 or days > 3650:
            raise CommandError("--days must be between 1 and 3650.")
        if top < 1 or top > 50:
            raise CommandError("--top must be between 1 and 50.")

        since = timezone.now() - timedelta(days=days)
        docs = Document.objects.filter(is_deleted=False, upload__deleted_at__isnull=True)
        decisions = ReviewDecision.objects.filter(document__upload__deleted_at__isnull=True)
        # An explicit upload ID means inspect that entire upload, even when it
        # predates the default reporting window.
        if options["upload_id"] is not None:
            docs = docs.filter(upload_id=options["upload_id"])
            decisions = decisions.filter(document__upload_id=options["upload_id"])
        else:
            docs = docs.filter(created_at__gte=since)
            decisions = decisions.filter(created_at__gte=since)
        if options["owner_id"] is not None:
            docs = docs.filter(upload__owner_id=options["owner_id"])
            decisions = decisions.filter(document__upload__owner_id=options["owner_id"])

        final_docs = docs.exclude(status=Document.Status.PROCESSING)
        summary = final_docs.aggregate(
            total=Count("id"),
            automatic=Count(
                "id",
                filter=Q(
                    status=Document.Status.IDENTIFIED,
                    review_required=False,
                    document_number__gt="",
                ),
            ),
            human_reviewed=Count(
                "id",
                filter=Q(
                    status=Document.Status.REVIEWED,
                    review_required=False,
                    document_number__gt="",
                ),
            ),
            waiting=Count("id", filter=Q(review_required=True)),
            failed=Count("id", filter=Q(status=Document.Status.FAILED)),
        )
        total = summary["total"] or 0
        automatic = summary["automatic"] or 0
        human_reviewed = summary["human_reviewed"] or 0
        waiting = summary["waiting"] or 0
        finalized_names = automatic + human_reviewed
        automation_share = 100.0 * automatic / finalized_names if finalized_names else 0.0
        manual_edit = decisions.filter(decision="manual_edit")
        manual_edits = manual_edit.count()
        manual_edit_documents = manual_edit.values("document_id").distinct().count()
        corrected = manual_edit.exclude(previous_number=F("approved_number")).count()
        corrected_documents = manual_edit.exclude(
            previous_number=F("approved_number")
        ).values("document_id").distinct().count()

        title = "SmartArchive naming report"
        if options["upload_id"] is not None:
            title += f" — upload {options['upload_id']}"
        else:
            title += f" — last {days} days"
        self.stdout.write(self.style.MIGRATE_HEADING(title))
        self.stdout.write(f"Processed documents in scope: {total}")
        self.stdout.write(f"Automatically named: {automatic} ({100.0 * automatic / total:.1f}% of all in-scope documents)" if total else "Automatically named: 0")
        self.stdout.write(f"Human-reviewed and finalized: {human_reviewed} ({100.0 * human_reviewed / total:.1f}% of all in-scope documents)" if total else "Human-reviewed and finalized: 0")
        self.stdout.write(f"Still awaiting review: {waiting} ({100.0 * waiting / total:.1f}% of all in-scope documents)" if total else "Still awaiting review: 0")
        self.stdout.write(f"Failed: {summary['failed'] or 0}")
        self.stdout.write(f"Automation share among finalized names: {automation_share:.1f}%")
        self.stdout.write(
            f"Manual edit decisions: {manual_edits}; distinct documents edited: {manual_edit_documents}; "
            f"changed main number: {corrected}; distinct documents with a changed main number: {corrected_documents}"
        )

        self.stdout.write("\nReview reasons (largest first):")
        reason_rows = list(
            docs.filter(review_required=True)
            .values("review_reason")
            .annotate(count=Count("id"))
            .order_by("-count", "review_reason")[:top]
        )
        if not reason_rows:
            self.stdout.write("  none")
        for row in reason_rows:
            self.stdout.write(f"  {row['review_reason'] or '(blank)'}: {row['count']}")

        self.stdout.write("\nDocument types (automatic / reviewed / waiting):")
        type_rows = list(
            final_docs.values("document_type")
            .annotate(
                automatic=Count("id", filter=Q(status=Document.Status.IDENTIFIED, review_required=False, document_number__gt="")),
                reviewed=Count("id", filter=Q(status=Document.Status.REVIEWED, review_required=False, document_number__gt="")),
                waiting=Count("id", filter=Q(review_required=True)),
            )
            .order_by("document_type")
        )
        for row in type_rows:
            self.stdout.write(
                f"  {row['document_type'] or '(blank)'}: auto={row['automatic']}, "
                f"human={row['reviewed']}, waiting={row['waiting']}"
            )

        waiting_docs = docs.filter(review_required=True)
        no_candidates = no_ocr_runs = one_or_fewer_ocr_runs = 0
        evidence_query = (
            waiting_docs.order_by()
            .annotate(
                candidate_count=Count("number_candidates", distinct=True),
                run_count=Count("ocr_runs", distinct=True),
            )
            .values_list("candidate_count", "run_count")
        )
        for candidate_count, run_count in evidence_query.iterator(chunk_size=500):
            no_candidates += int(candidate_count == 0)
            no_ocr_runs += int(run_count == 0)
            one_or_fewer_ocr_runs += int(run_count <= 1)
        self.stdout.write("\nEvidence quality in the review queue:")
        self.stdout.write(f"  no labelled number candidates: {no_candidates}")
        self.stdout.write(f"  no OCR runs: {no_ocr_runs}")
        self.stdout.write(f"  one or fewer OCR runs: {one_or_fewer_ocr_runs}")

        candidate_fields = list(
            NumberCandidate.objects.filter(document__in=waiting_docs)
            .values("field_key")
            .annotate(count=Count("id"))
            .order_by("-count", "field_key")[:top]
        )
        self.stdout.write("\nMost common candidate fields in the review queue:")
        if not candidate_fields:
            self.stdout.write("  none")
        for row in candidate_fields:
            self.stdout.write(f"  {row['field_key']}: {row['count']}")

        self.stdout.write(self.style.WARNING(
            "Read-only report. No names, OCR evidence, PDFs, or review decisions were changed. "
            "Human-reviewed includes documents finalized by a reviewer; it is not an OCR accuracy measure."
        ))
