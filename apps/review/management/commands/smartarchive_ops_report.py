from __future__ import annotations

from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.db.models import Avg, Count, F, Q
from django.utils import timezone

from apps.documents.models import Document
from apps.ingestion.models import ProcessingJob
from apps.review.models import ReviewDecision


class Command(BaseCommand):
    help = "Print a read-only quality and throughput report for recent SmartArchive operations."

    def add_arguments(self, parser):
        parser.add_argument("--days", type=int, default=30)
        parser.add_argument("--owner-id", type=int, default=None)

    def handle(self, *args, **options):
        days = options["days"]
        if days < 1 or days > 3650:
            raise CommandError("--days must be between 1 and 3650.")
        since = timezone.now() - timedelta(days=days)

        documents = Document.objects.filter(is_deleted=False, created_at__gte=since)
        jobs = ProcessingJob.objects.filter(
            status=ProcessingJob.Status.COMPLETED,
            finished_at__gte=since,
        )
        decisions = ReviewDecision.objects.filter(created_at__gte=since)
        if options["owner_id"] is not None:
            documents = documents.filter(upload__owner_id=options["owner_id"])
            jobs = jobs.filter(upload__owner_id=options["owner_id"])
            decisions = decisions.filter(document__upload__owner_id=options["owner_id"])

        doc_stats = documents.aggregate(
            total=Count("id"),
            pending=Count("id", filter=Q(review_required=True)),
            automatic=Count("id", filter=Q(status=Document.Status.IDENTIFIED, review_required=False)),
            human_reviewed=Count("id", filter=Q(status=Document.Status.REVIEWED)),
        )
        job_stats = jobs.aggregate(
            completed=Count("id"),
            avg_seconds=Avg("elapsed_ms"),
            avg_pages_per_second=Avg("pages_per_second"),
            avg_documents_per_minute=Avg("documents_per_minute"),
        )
        manual = decisions.filter(decision="manual_edit")
        manual_count = manual.count()
        corrections = manual.exclude(previous_number=F("approved_number")).count()

        self.stdout.write(self.style.MIGRATE_HEADING(f"SmartArchive quality/throughput report — last {days} days"))
        self.stdout.write(f"Documents: {doc_stats['total'] or 0}")
        self.stdout.write(f"Pending review: {doc_stats['pending'] or 0}")
        self.stdout.write(f"Automatically identified: {doc_stats['automatic'] or 0}")
        self.stdout.write(f"Human-reviewed: {doc_stats['human_reviewed'] or 0}")
        self.stdout.write(f"Completed processing jobs: {job_stats['completed'] or 0}")
        self.stdout.write(f"Average elapsed time: {(job_stats['avg_seconds'] or 0) / 1000:.2f} s")
        self.stdout.write(f"Average throughput: {job_stats['avg_pages_per_second'] or 0:.2f} pages/s")
        self.stdout.write(f"Average document throughput: {job_stats['avg_documents_per_minute'] or 0:.2f} documents/min")
        self.stdout.write(f"Manual edits: {manual_count}")
        self.stdout.write(f"Manual edits changing the main number: {corrections}")
        self.stdout.write(self.style.WARNING(
            "These figures are operational indicators, not OCR accuracy. Accuracy must be estimated from visually verified random samples."
        ))
