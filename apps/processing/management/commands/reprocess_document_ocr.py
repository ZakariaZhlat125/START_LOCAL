from __future__ import annotations

from collections import Counter
from pathlib import Path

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
from engines.pdf.pipeline import (
    _persist_recognition,
    _recognize_page_from_source,
    _sha256,
)


def evaluate_bundle(bundle):
    """Evaluate fresh OCR evidence using the existing naming policy."""
    primary = select_primary_candidates(
        list(bundle.candidates),
        bundle.document_type,
    )

    evidence = [
        CandidateEvidence(
            value=item["value"],
            source=item["source"],
            run_key=item["run_key"],
            confidence=item["confidence"],
            field_key=item.get("field_key", ""),
        )
        for item in primary
    ]

    decision = decide_document_number(
        evidence,
        minimum_ocr_runs=max(
            2, int(settings.OCR_AUTO_APPROVAL_MIN_RUNS)
        ),
        minimum_confidence=float(settings.OCR_MIN_WORD_CONFIDENCE),
        support_confidence=float(
            getattr(settings, "OCR_MIN_SUPPORT_CONFIDENCE", 50)
        ),
        minimum_distinct_dpis=min(
            2, max(1, len(settings.OCR_DPI_STEPS))
        ),
    )

    confidence_values = [
        float(item["confidence"])
        for item in primary
        if item["confidence"] is not None
        and item["source"] == "tesseract"
    ]
    confidence = (
        sum(confidence_values) / len(confidence_values)
        if confidence_values else None
    )

    reason = decision.reason
    if bundle.candidates and not primary:
        reason = "no_primary_field_for_type"

    number = ""
    accepted = bool(decision.accepted)

    if accepted:
        number = safe_document_number(decision.value or "")
        if not number:
            accepted = False
            reason = "unsafe_number"

    return {
        "primary": primary,
        "decision": decision,
        "accepted": accepted,
        "number": number,
        "reason": reason,
        "confidence": confidence,
    }


class Command(BaseCommand):
    help = (
        "Re-run OCR on selected existing documents from the original upload PDF. "
        "Dry-run by default. Does not split, delete, or rewrite PDF files."
    )

    def add_arguments(self, parser):
        parser.add_argument("--upload-id", type=int, required=True)
        parser.add_argument(
            "--ordinals",
            required=True,
            help="Comma-separated document ordinals, e.g. 12,24,33",
        )
        parser.add_argument(
            "--apply",
            action="store_true",
            help="Save fresh OCR evidence and apply the existing naming policy.",
        )

    def handle(self, *args, **options):
        upload_id = options["upload_id"]
        apply_changes = options["apply"]

        try:
            ordinals = list(dict.fromkeys(
                int(part.strip())
                for part in options["ordinals"].split(",")
                if part.strip()
            ))
        except ValueError as exc:
            raise CommandError(
                "--ordinals must contain comma-separated integers."
            ) from exc

        if not ordinals or any(value < 1 for value in ordinals):
            raise CommandError("Provide at least one positive document ordinal.")

        try:
            upload = Upload.objects.get(pk=upload_id)
        except Upload.DoesNotExist as exc:
            raise CommandError(
                f"Upload {upload_id} does not exist."
            ) from exc

        if not upload.source_file:
            raise CommandError("Upload has no original source PDF.")

        source_path = Path(upload.source_file.path)
        if not source_path.is_file():
            raise CommandError(
                f"Original source PDF does not exist: {source_path}"
            )
        source_hash = _sha256(str(source_path))
        if upload.sha256 and upload.sha256 != source_hash:
            raise CommandError("Source PDF changed since ingestion.")

        documents = list(
            upload.documents
            .filter(ordinal__in=ordinals, is_deleted=False)
            .prefetch_related("review_decisions")
            .order_by("ordinal")
        )

        found_ordinals = {doc.ordinal for doc in documents}
        missing = sorted(set(ordinals) - found_ordinals)
        if missing:
            raise CommandError(
                f"Ordinals not found in upload {upload_id}: {missing}"
            )

        eligible = []
        for document in documents:
            if (
                document.document_number
                or document.status == Document.Status.REVIEWED
                or document.review_decisions.exists()
            ):
                self.stdout.write(
                    f"SKIP ordinal={document.ordinal}: manual_review"
                )
                continue

            if not document.review_required:
                self.stdout.write(
                    f"SKIP ordinal={document.ordinal}: review_not_required"
                )
                continue

            if document.number_candidates.filter(accepted=True).exists():
                self.stdout.write(
                    f"SKIP ordinal={document.ordinal}: accepted_candidate"
                )
                continue

            if (
                document.start_page < 1
                or document.end_page < document.start_page
            ):
                raise CommandError(
                    f"Invalid source page range for ordinal {document.ordinal}."
                )

            eligible.append(document)

        if not eligible:
            raise CommandError("No eligible documents were found.")

        self.stdout.write(
            f"Upload {upload.pk}: {upload.original_filename}"
        )
        self.stdout.write(
            f"Selected documents: {len(eligible)}"
        )
        self.stdout.write(
            "Reading the first page of each selected document "
            "from the original PDF."
        )

        # Complete OCR and decision planning before writing anything.
        # If OCR fails, the database remains untouched.
        plans = []

        for document in eligible:
            source_page_index = document.start_page - 1

            try:
                bundle, combined_text, _ = _recognize_page_from_source(
                    str(source_path),
                    source_page_index,
                    source_hash,
                )
                result = evaluate_bundle(bundle)
            except Exception as exc:
                raise CommandError(
                    f"OCR failed for ordinal {document.ordinal}: "
                    f"{type(exc).__name__}: {exc}"
                ) from exc

            plans.append({
                "document": document,
                "bundle": bundle,
                "combined_text": combined_text,
                **result,
            })

            candidate_summary = ", ".join(
                f"{item['value']}:{item['source']}:"
                f"{item['confidence']}"
                for item in result["primary"]
            ) or "none"

            self.stdout.write(
                f"OCR ordinal={document.ordinal} "
                f"candidates=[{candidate_summary}] "
                f"decision={result['reason']} "
                f"number={result['number'] or '-'}"
            )

        # Protect names already assigned to documents outside this operation.
        target_ids = [plan["document"].pk for plan in plans]

        already_used = {
            str(value).casefold()
            for value in Document.objects.filter(
                upload=upload,
                status__in=[
                    Document.Status.IDENTIFIED,
                    Document.Status.REVIEWED,
                ],
            )
            .exclude(pk__in=target_ids)
            .exclude(document_number="")
            .values_list("document_number", flat=True)
        }

        proposed_counts = Counter(
            plan["number"].casefold()
            for plan in plans
            if plan["accepted"] and plan["number"]
        )

        for plan in plans:
            number_key = plan["number"].casefold()

            plan["duplicate"] = bool(
                plan["accepted"]
                and (
                    number_key in already_used
                    or proposed_counts[number_key] > 1
                )
            )

            plan["will_accept"] = bool(
                plan["accepted"] and not plan["duplicate"]
            )

            if plan["duplicate"]:
                self.stdout.write(
                    f"DUPLICATE ordinal={plan['document'].ordinal} "
                    f"number={plan['number']} "
                    "result=review_required"
                )
            elif plan["will_accept"]:
                self.stdout.write(
                    f"WOULD_IDENTIFY ordinal={plan['document'].ordinal} "
                    f"number={plan['number']}"
                )
            else:
                self.stdout.write(
                    f"WOULD_REVIEW ordinal={plan['document'].ordinal} "
                    f"reason={plan['reason']}"
                )

        if not apply_changes:
            self.stdout.write("")
            self.stdout.write(self.style.WARNING(
                "DRY RUN ONLY. OCR was performed for selected pages, "
                "but no database rows or PDF files were changed. "
                "Use --apply to save these fresh OCR results."
            ))
            return

        applied = 0
        identified = 0
        sent_to_review = 0

        # Save all selected documents atomically.
        with transaction.atomic():
            locked_upload = Upload.objects.select_for_update().get(
                pk=upload.pk
            )

            for plan in plans:
                document = Document.objects.select_for_update().get(
                    pk=plan["document"].pk
                )

                # Recheck protection rules after acquiring the row lock.
                if (
                    document.is_deleted or document.document_number
                    or document.updated_at != plan["document"].updated_at
                    or document.status == Document.Status.REVIEWED
                    or document.review_decisions.exists()
                    or not document.review_required
                    or document.number_candidates.filter(
                        accepted=True
                    ).exists()
                ):
                    raise CommandError(
                        f"Document ordinal {document.ordinal} changed "
                        "while OCR was running. No changes were committed."
                    )

                old_run_ids = list(
                    document.ocr_runs.values_list("pk", flat=True)
                )

                # Preserve the previous candidates for audit, but prevent
                # their stale evidence from participating in new decisions.
                NumberCandidate.objects.filter(
                    document=document
                ).exclude(
                    field_key="legacy_nonprimary"
                ).update(
                    field_key="legacy_nonprimary",
                    priority=0,
                    accepted=False,
                )

                (
                    suggested_number,
                    accepted,
                    reason,
                    confidence,
                    document_type,
                    type_confidence,
                ) = _persist_recognition(
                    document,
                    plan["bundle"],
                    plan["combined_text"],
                )

                new_run_ids = list(
                    document.ocr_runs
                    .exclude(pk__in=old_run_ids)
                    .values_list("pk", flat=True)
                )

                safe_number = (
                    safe_document_number(suggested_number or "")
                    if accepted else ""
                )

                if accepted and not safe_number:
                    accepted = False
                    reason = "unsafe_number"

                if accepted and plan["duplicate"]:
                    accepted = False
                    reason = "duplicate_number_in_upload"

                boundary_review = document.review_reason in {
                    "unreadable_qr", "unconfirmed_invoice_boundary", "multiple_barcodes_on_page"
                }
                if accepted:
                    NumberCandidate.objects.filter(
                        document=document,
                        ocr_run_id__in=new_run_ids,
                        normalized_value=suggested_number,
                    ).update(accepted=True)

                    document.document_number = safe_number
                    document.suggested_name = safe_number
                    document.status = Document.Status.NEEDS_REVIEW if boundary_review else Document.Status.IDENTIFIED
                    document.review_required = boundary_review
                    if not boundary_review:
                        document.review_reason = ""
                    identified += 1
                else:
                    document.document_number = ""
                    document.suggested_name = ""
                    document.status = Document.Status.NEEDS_REVIEW
                    document.review_required = True
                    if not boundary_review:
                        document.review_reason = reason
                    sent_to_review += 1

                document.confidence = confidence
                document.document_type = document_type
                document.type_confidence = type_confidence or None

                document.save(update_fields=[
                    "document_number",
                    "suggested_name",
                    "status",
                    "review_required",
                    "review_reason",
                    "confidence",
                    "document_type",
                    "type_confidence",
                    "document_date_text",
                    "supplier_name",
                    "supplier_invoice_reference",
                    "ocr_text",
                    "normalized_text",
                    "updated_at",
                ])

                applied += 1

            refresh_upload_sequence_audit(locked_upload)

            remaining_review = locked_upload.documents.filter(
                review_required=True
            ).exists()

            locked_upload.status = (
                Upload.Status.PARTIAL
                if remaining_review
                else Upload.Status.COMPLETED
            )
            locked_upload.save(update_fields=["status"])

            AuditEvent.objects.create(
                actor=None,
                action="document.targeted_ocr_reprocessed",
                entity_type="Upload",
                entity_id=str(locked_upload.pk),
                metadata={
                    "ordinals": [plan["document"].ordinal for plan in plans],
                    "processed_documents": applied,
                    "identified_documents": identified,
                    "review_documents": sent_to_review,
                },
            )

        self.stdout.write("")
        self.stdout.write(self.style.SUCCESS(
            f"Completed: {applied} documents reprocessed; "
            f"{identified} identified; {sent_to_review} remain in review."
        ))
        self.stdout.write(
            "Original and split PDF files were not modified."
        )
