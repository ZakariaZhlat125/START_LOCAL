from __future__ import annotations

from collections import defaultdict

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.audit.models import AuditEvent
from apps.documents.models import Document
from apps.ingestion.models import Upload
from apps.ingestion.sequence_audit import refresh_upload_sequence_audit
from apps.recognition.models import NumberCandidate
from engines.naming.decision import CandidateEvidence, decide_document_number
from engines.naming.extraction import select_primary_candidates
from engines.naming.normalization import safe_document_number


RETRYABLE_REASONS = {
    "conflicting_candidates",
    "insufficient_independent_evidence",
    "low_confidence_evidence",
    # Re-check if updated type/field rules now recognize an existing candidate.
    # Secondary references (including VAT registration numbers) remain secondary.
    "no_primary_field_for_type",
    # Older uploads may have been held only because a focus pass was unreadable.
    # The current policy treats a missing focus read as neutral; a strong
    # contradictory focus candidate is still included in the evidence and vetoes approval.
    "label_focus_disagreement",
}


def _candidate_payload(candidate: NumberCandidate) -> dict:
    run = candidate.ocr_run
    if candidate.source == NumberCandidate.Source.PDF_TEXT:
        run_key = "pdf_text"
    elif run is not None:
        profile = run.preprocessing_profile or "default"
        run_key = f"tesseract:{run.dpi}:{run.psm}:{profile}"
    else:
        run_key = "tesseract:unknown:unknown:unknown"
    return {
        "value": candidate.normalized_value,
        "source": candidate.source,
        "run_key": run_key,
        "confidence": float(candidate.confidence) if candidate.confidence is not None else None,
        "field_key": candidate.field_key,
        "priority": candidate.priority,
        "candidate_id": candidate.pk,
    }


def _decision_for_document(document: Document) -> tuple[object, list[dict], str]:
    rows = list(document.number_candidates.select_related("ocr_run").all())
    payloads = [_candidate_payload(row) for row in rows]
    primary = select_primary_candidates(payloads, document.document_type)
    if not primary:
        reason = "no_primary_field_for_type" if payloads else "no_labelled_number"
        return None, [], reason

    evidence = [
        CandidateEvidence(
            value=item["value"],
            source=item["source"],
            run_key=item["run_key"],
            confidence=item["confidence"],
            field_key=item["field_key"],
        )
        for item in primary
    ]
    decision = decide_document_number(
        evidence,
        minimum_ocr_runs=max(2, int(settings.OCR_AUTO_APPROVAL_MIN_RUNS)),
        minimum_confidence=float(settings.OCR_MIN_WORD_CONFIDENCE),
        support_confidence=float(getattr(settings, "OCR_MIN_SUPPORT_CONFIDENCE", 40)),
        minimum_distinct_dpis=2,
    )
    return decision, primary, decision.reason


class Command(BaseCommand):
    help = (
        "Re-evaluate saved OCR candidates using the current naming policy, "
        "without rerunning OCR or deleting PDF files. Dry-run by default."
    )

    def add_arguments(self, parser):
        parser.add_argument("--upload-id", type=int, required=True)
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Persist approved names. Without this flag, only preview proposals.",
        )

    def handle(self, *args, **options):
        upload_id = options["upload_id"]
        apply_changes = options["apply"]
        try:
            upload = Upload.objects.get(pk=upload_id)
        except Upload.DoesNotExist as exc:
            raise CommandError(f"Upload {upload_id} does not exist.") from exc

        proposals: list[tuple[Document, str, int, str, list[int]]] = []
        skipped: defaultdict[str, int] = defaultdict(int)
        docs = (
            upload.documents.select_related("upload")
            .prefetch_related("review_decisions")
            .order_by("ordinal")
        )

        for document in docs:
            if document.has_manual_pdf_revision or document.review_reason == "manual_pdf_pages_changed":
                skipped["manual_pdf_pages_preserved"] += 1
                continue
            if document.status == Document.Status.REVIEWED or document.review_decisions.exists():
                skipped["manual_review_preserved"] += 1
                continue
            if not document.review_required or document.review_reason not in RETRYABLE_REASONS:
                skipped[document.review_reason or document.status] += 1
                continue

            decision, primary, reason = _decision_for_document(document)
            if decision is None or not decision.accepted:
                skipped[reason] += 1
                continue

            number = safe_document_number(decision.value)
            if not number:
                skipped["unsafe_number"] += 1
                continue
            accepted_candidate_ids = [
                int(item["candidate_id"])
                for item in primary
                if item["value"] == decision.value and item.get("candidate_id") is not None
            ]
            proposals.append((document, number, decision.agreement_count, decision.reason, accepted_candidate_ids))

        # Duplicate identifiers are not auto-approved. Both proposed documents
        # remain in review, and existing identified/reviewed names are protected.
        counts: defaultdict[str, int] = defaultdict(int)
        for _doc, number, _count, _reason, _ids in proposals:
            counts[number.casefold()] += 1
        already_used = {
            value.casefold()
            for value in Document.objects.filter(
                upload=upload,
                status__in=[Document.Status.IDENTIFIED, Document.Status.REVIEWED],
            ).exclude(document_number="").values_list("document_number", flat=True)
        }
        final_proposals = []
        for item in proposals:
            _document, number, _agreement_count, _reason, _ids = item
            if counts[number.casefold()] > 1 or number.casefold() in already_used:
                skipped["duplicate_number_in_upload"] += 1
                continue
            final_proposals.append(item)

        self.stdout.write(f"Upload: {upload.pk} — {upload.original_filename}")
        self.stdout.write(
            f"Policy: min_runs={max(2, int(settings.OCR_AUTO_APPROVAL_MIN_RUNS))}, "
            f"strong>={settings.OCR_MIN_WORD_CONFIDENCE}, "
            f"support>={getattr(settings, 'OCR_MIN_SUPPORT_CONFIDENCE', 40)}, distinct_DPI=2"
        )
        self.stdout.write(f"Eligible auto-naming proposals: {len(final_proposals)}")
        for document, number, agreement_count, reason, _ids in final_proposals:
            self.stdout.write(
                f"{'WOULD_APPLY' if not apply_changes else 'APPLY'} "
                f"document={document.pk} ordinal={document.ordinal} number={number} "
                f"support_runs={agreement_count} reason={reason}"
            )
        if skipped:
            self.stdout.write("Skipped/review reasons:")
            for reason, count in sorted(skipped.items()):
                self.stdout.write(f"  {reason}: {count}")

        if not apply_changes:
            self.stdout.write(self.style.WARNING(
                "DRY RUN ONLY. No database rows were changed. Re-run with --apply to save approved names."
            ))
            return

        applied = 0
        with transaction.atomic():
            for document, number, _agreement_count, _reason, candidate_ids in final_proposals:
                NumberCandidate.objects.filter(document=document).update(accepted=False)
                NumberCandidate.objects.filter(
                    document=document,
                    pk__in=candidate_ids,
                ).update(accepted=True)
                document.document_number = number
                document.suggested_name = number
                document.status = Document.Status.IDENTIFIED
                document.review_required = False
                document.review_reason = ""
                document.save(update_fields=[
                    "document_number", "suggested_name", "status", "review_required",
                    "review_reason", "updated_at",
                ])
                applied += 1

            refresh_upload_sequence_audit(upload)
            remaining_review = upload.documents.filter(review_required=True).exists()
            upload.status = Upload.Status.PARTIAL if remaining_review else Upload.Status.COMPLETED
            upload.save(update_fields=["status"])
            AuditEvent.objects.create(
                actor=None,
                action="document.naming_policy_reapplied",
                entity_type="Upload",
                entity_id=str(upload.pk),
                metadata={
                    "applied_documents": applied,
                    "policy": "strong80_support40_cross_dpi2",
                },
            )

        self.stdout.write(self.style.SUCCESS(
            f"Applied {applied} automatic names. OCR was not rerun; PDF files were not deleted or rewritten."
        ))
