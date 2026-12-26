from __future__ import annotations

from collections import Counter, defaultdict
from datetime import datetime, timezone as datetime_timezone

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from apps.audit.models import AuditEvent
from apps.documents.models import Document, DocumentIdentifier
from apps.documents.identifier_service import set_primary_identifier
from apps.documents.primary_policy import choose_primary_candidate
from apps.ingestion.models import ProcessingJob, Upload
from apps.ingestion.sequence_audit import refresh_upload_sequence_audit
from apps.recognition.models import NumberCandidate
from engines.naming.decision import CandidateEvidence, decide_document_number
from engines.naming.extraction import extract_number_candidates, select_primary_candidates
from engines.naming.normalization import normalize_number, safe_document_number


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


def _refresh_document_candidates(document: Document) -> dict[str, int | bool]:
    """Refresh candidate rows from persisted OCR text; never invokes OCR."""
    totals: dict[str, int | bool] = {
        "matched": 0,
        "added": 0,
        "retired": 0,
        "skipped": False,
    }
    old_rows = list(document.number_candidates.select_related("ocr_run").all())
    if any(row.accepted for row in old_rows):
        totals["skipped"] = True
        return totals

    runs = [run for run in document.ocr_runs.all() if run.raw_text]
    if not runs:
        totals["skipped"] = True
        return totals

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

    added = []
    matched = []
    for key, (run, candidate) in parsed_by_key.items():
        existing = old_by_key.get(key)
        if existing is not None:
            matched.append((existing, candidate))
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
            # Do not copy OCRRun.average_confidence into a candidate's
            # word-level confidence. It is a page average, not field evidence.
            confidence=None,
            accepted=False,
        ))

    retained_keys = set(parsed_by_key)
    retired = [
        row for row in old_rows
        if row.ocr_run_id is not None
        and row.field_key != "legacy_nonprimary"
        and (row.ocr_run_id, row.source, row.field_key, row.normalized_value) not in retained_keys
    ]

    for row, candidate in matched:
        changed = []
        if row.priority != candidate.priority:
            row.priority = candidate.priority
            changed.append("priority")
        if row.label != candidate.label[:80]:
            row.label = candidate.label[:80]
            changed.append("label")
        if row.context != candidate.context[:500]:
            row.context = candidate.context[:500]
            changed.append("context")
        # Existing line-level confidence is intentionally preserved.
        if changed:
            row.save(update_fields=changed)

    for row in retired:
        row.field_key = "legacy_nonprimary"
        row.priority = 0
        row.accepted = False
        row.save(update_fields=["field_key", "priority", "accepted"])

    if added:
        NumberCandidate.objects.bulk_create(added, batch_size=500)
        for candidate in added:
            DocumentIdentifier.objects.update_or_create(
                document=document,
                field_key=candidate.field_key,
                normalized_value=candidate.normalized_value,
                source=candidate.source,
                defaults={
                    "label": candidate.label or candidate.field_key,
                    "value": candidate.value,
                    "confidence": candidate.confidence,
                    "is_primary": False,
                    "is_verified": False,
                },
            )

    totals["matched"] = len(matched)
    totals["added"] = len(added)
    totals["retired"] = len(retired)
    return totals


def _decision_for_document(document: Document):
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
        support_confidence=float(getattr(settings, "OCR_MIN_SUPPORT_CONFIDENCE", 50)),
        minimum_distinct_dpis=2,
    )
    return decision, primary, decision.reason


@transaction.atomic
def refresh_upload_naming_from_saved_ocr(
    upload_id: int,
    *,
    actor=None,
    ip_address: str = "",
) -> dict[str, int]:
    """Apply current naming rules to saved OCR evidence without re-running OCR.

    Manual review decisions and previously accepted candidates are preserved.
    PDF outputs, source files, page ranges, and OCRRun rows are never rewritten.
    """
    upload = Upload.objects.select_for_update().get(pk=upload_id)
    job = ProcessingJob.objects.select_for_update().get(upload=upload)
    if job.status != ProcessingJob.Status.COMPLETED:
        raise ValueError("يمكن تحديث التسمية بعد اكتمال المعالجة فقط.")

    docs = list(
        upload.documents.filter(review_required=True, is_deleted=False)
        .select_for_update()
        .prefetch_related("ocr_runs", "number_candidates", "review_decisions")
        .order_by("ordinal")
    )

    stats: defaultdict[str, int] = defaultdict(int)
    proposals: list[tuple[Document, str, list[int], str, dict]] = []

    for document in docs:
        if document.has_manual_pdf_revision or document.review_reason == "manual_pdf_pages_changed":
            stats["manual_pdf_pages_preserved"] += 1
            continue
        if document.status == Document.Status.REVIEWED or document.review_decisions.exists():
            stats["manual_review_preserved"] += 1
            continue

        candidate_refresh = _refresh_document_candidates(document)
        if candidate_refresh["skipped"]:
            if document.number_candidates.filter(accepted=True).exists():
                stats["accepted_candidates_preserved"] += 1
            else:
                stats["without_saved_ocr_text"] += 1
            continue

        stats["documents_refreshed"] += 1
        stats["matched_candidates"] += int(candidate_refresh["matched"])
        stats["new_candidates"] += int(candidate_refresh["added"])
        stats["retired_legacy_candidates"] += int(candidate_refresh["retired"])

        decision, primary, reason = _decision_for_document(document)
        if decision is None or not decision.accepted:
            if reason:
                document.review_reason = reason
                document.save(update_fields=["review_reason", "updated_at"])
            stats[reason or "not_eligible"] += 1
            continue

        number = safe_document_number(decision.value)
        if not number:
            stats["unsafe_number"] += 1
            continue

        accepted_ids = [
            int(item["candidate_id"])
            for item in primary
            if normalize_number(item.get("value")) == normalize_number(decision.value)
            and item.get("candidate_id") is not None
        ]
        selected_primary = choose_primary_candidate(primary, decision.value, document.document_type)
        if selected_primary is None:
            stats["accepted_number_without_primary_candidate"] += 1
            continue
        proposals.append((document, number, accepted_ids, decision.reason, selected_primary))

    counts = Counter((document.document_type, normalize_number(number)) for document, number, _ids, _reason, _selected in proposals)
    proposal_ids = {document.pk for document, _number, _ids, _reason, _selected in proposals}
    already_used = {
        (doc_type, normalize_number(value))
        for doc_type, value in Document.objects.filter(
            upload=upload,
            is_deleted=False,
        ).exclude(document_number="").exclude(pk__in=proposal_ids).values_list("document_type", "document_number")
    }

    for document, number, candidate_ids, reason, selected_primary in proposals:
        duplicate_key = (document.document_type, normalize_number(number))
        if counts[duplicate_key] > 1 or duplicate_key in already_used:
            document.document_number = ""
            document.suggested_name = ""
            document.status = Document.Status.NEEDS_REVIEW
            document.review_required = True
            document.review_reason = "duplicate_number_in_upload"
            document.save(update_fields=[
                "document_number", "suggested_name", "status", "review_required",
                "review_reason", "updated_at",
            ])
            NumberCandidate.objects.filter(document=document).update(accepted=False)
            DocumentIdentifier.objects.filter(document=document).update(is_primary=False, is_verified=False)
            stats["duplicate_conflicts"] += 1
            continue

        NumberCandidate.objects.filter(document=document).update(accepted=False)
        NumberCandidate.objects.filter(document=document, pk__in=candidate_ids).update(accepted=True)
        selected = list(NumberCandidate.objects.filter(document=document, pk__in=candidate_ids))
        DocumentIdentifier.objects.filter(document=document).update(is_primary=False, is_verified=False)
        for candidate in selected:
            DocumentIdentifier.objects.update_or_create(
                document=document, field_key=candidate.field_key,
                normalized_value=normalize_number(candidate.normalized_value or candidate.value)[:100],
                source=candidate.source,
                defaults={
                    "label": candidate.label or candidate.field_key,
                    "value": candidate.value,
                    "confidence": candidate.confidence,
                    "is_primary": False,
                    "is_verified": True,
                },
            )
        document.document_number = number
        document.suggested_name = number
        document.status = Document.Status.IDENTIFIED
        document.review_required = False
        document.review_reason = ""
        document.save(update_fields=[
            "document_number", "suggested_name", "status", "review_required",
            "review_reason", "updated_at",
        ])
        selected_source = selected_primary.get("source")
        if selected_source not in {"pdf_text", "tesseract"}:
            selected_source = "pdf_text"
        set_primary_identifier(
            document,
            value=number,
            field_key=selected_primary.get("field_key") or "document_number",
            source=selected_source,
            label=selected_primary.get("label") or selected_primary.get("field_key") or "رقم المستند",
            confidence=selected_primary.get("confidence"),
            verified=True,
        )
        stats["auto_approved"] += 1

    sequence_audit = refresh_upload_sequence_audit(upload, job, persist=False)
    needs_review = upload.documents.filter(review_required=True, is_deleted=False).count()
    upload.status = Upload.Status.PARTIAL if needs_review else Upload.Status.COMPLETED
    upload.save(update_fields=["status"])

    metrics = dict(job.phase_metrics or {})
    metrics["sequence_audit"] = sequence_audit
    metrics["naming_refresh"] = {
        **dict(stats),
        "remaining_review": needs_review,
        "finished_at": timezone.now().astimezone(datetime_timezone.utc).isoformat(),
        "source": "saved_ocr_only",
    }
    job.phase_metrics = metrics
    job.save(update_fields=["phase_metrics", "updated_at"])

    AuditEvent.objects.create(
        actor=actor,
        action="document.naming_refreshed_from_saved_ocr",
        entity_type="Upload",
        entity_id=str(upload.pk),
        metadata={
            "auto_approved": stats["auto_approved"],
            "new_candidates": stats["new_candidates"],
            "remaining_review": needs_review,
            "engine_policy": "strong_or_three_run_medium_consensus_v3",
        },
        ip_address=ip_address,
    )

    return {**dict(stats), "remaining_review": needs_review}
