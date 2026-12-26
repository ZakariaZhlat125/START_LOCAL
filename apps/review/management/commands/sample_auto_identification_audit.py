from __future__ import annotations

import random
import uuid
from datetime import timedelta

from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.documents.models import Document


class Command(BaseCommand):
    help = "Select a small random sample of automatically identified documents for human precision auditing."

    def add_arguments(self, parser):
        parser.add_argument("--sample-size", type=int, default=25)
        parser.add_argument("--days", type=int, default=30)
        parser.add_argument("--owner-id", type=int, default=None)
        parser.add_argument("--seed", type=int, default=None, help="Optional seed for repeatable test samples.")
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--population-limit", type=int, default=20000)

    def handle(self, *args, **options):
        sample_size = options["sample_size"]
        days = options["days"]
        population_limit = options["population_limit"]
        if sample_size < 1 or sample_size > 500:
            raise CommandError("--sample-size must be between 1 and 500.")
        if days < 1 or days > 3650:
            raise CommandError("--days must be between 1 and 3650.")
        if population_limit < sample_size or population_limit > 100000:
            raise CommandError("--population-limit must be between sample size and 100000.")

        cutoff = timezone.now() - timedelta(days=days)
        eligible = Document.objects.filter(
            status=Document.Status.IDENTIFIED,
            review_required=False,
            is_deleted=False,
            document_number__gt="",
            output_file__gt="",
            created_at__gte=cutoff,
        )
        if options["owner_id"] is not None:
            eligible = eligible.filter(upload__owner_id=options["owner_id"])

        # Bound the population scan so a large archive cannot create an unbounded
        # Python list. The pool remains recent and selection is randomized inside it.
        eligible_ids = list(
            eligible.order_by("-created_at").values_list("pk", flat=True)[:population_limit]
        )
        if not eligible_ids:
            self.stdout.write(self.style.WARNING("No automatically identified documents are eligible for sampling."))
            return

        # Sampling history is intentionally small; read its identifiers once
        # and intersect in Python rather than building a huge SQL IN clause.
        already_sampled = set(
            AuditEvent.objects.filter(
                action="precision_audit_sampled",
                entity_type="Document",
            ).values_list("entity_id", flat=True)
        )
        remaining = [pk for pk in eligible_ids if str(pk) not in already_sampled]
        if not remaining:
            self.stdout.write(self.style.WARNING("All documents in the eligible population were sampled previously."))
            return

        chosen_count = min(sample_size, len(remaining))
        chooser = random.Random(options["seed"]) if options["seed"] is not None else random.SystemRandom()
        chosen_ids = chooser.sample(remaining, chosen_count)
        batch_id = str(uuid.uuid4())
        self.stdout.write(f"Eligible population (bounded): {len(eligible_ids)}")
        self.stdout.write(f"Previously sampled in this population: {len(already_sampled)}")
        self.stdout.write(f"Selected for precision audit: {chosen_count}")
        self.stdout.write(f"Sample batch: {batch_id}")

        if options["dry_run"]:
            self.stdout.write(self.style.WARNING("DRY RUN: no audit records were written."))
            return

        docs = Document.objects.filter(pk__in=chosen_ids).select_related("upload")
        events = [
            AuditEvent(
                actor=None,
                action="precision_audit_sampled",
                entity_type="Document",
                entity_id=str(document.pk),
                metadata={
                    "sample_batch": batch_id,
                    "sampling_method": "random_without_replacement",
                    "population_limit": population_limit,
                    "window_days": days,
                    "document_type": document.document_type,
                },
            )
            for document in docs
        ]
        AuditEvent.objects.bulk_create(events, batch_size=500)
        self.stdout.write(self.style.SUCCESS(f"Created {len(events)} precision-audit sample records."))
        self.stdout.write("Open the Review Center > تدقيق عينات التسمية to visually inspect each PDF.")
