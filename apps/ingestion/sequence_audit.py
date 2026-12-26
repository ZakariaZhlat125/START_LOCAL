from __future__ import annotations

from apps.documents.models import Document
from apps.ingestion.models import ProcessingJob, Upload
from apps.recognition.models import NumberCandidate
from engines.naming.sequences import analyze_upload_sequence


def refresh_upload_sequence_audit(
    upload: Upload,
    job: ProcessingJob | None = None,
    *,
    persist: bool = True,
) -> dict:
    """Build the file-range audit; optionally persist it on the processing job."""
    job = job or ProcessingJob.objects.filter(upload=upload).first()
    if job is None:
        return {}

    records = list(
        Document.objects.filter(upload=upload, is_deleted=False)
        .order_by("ordinal")
        .values("ordinal", "document_number", "document_type", "review_required")
    )
    duplicate_candidates = list(
        NumberCandidate.objects.filter(
            document__upload=upload,
            document__is_deleted=False,
            document__review_reason="duplicate_number_in_upload",
        ).values("normalized_value", "value")
    )
    audit = analyze_upload_sequence(
        upload.original_filename,
        records,
        duplicate_candidates=duplicate_candidates,
    )
    if persist:
        metrics = dict(job.phase_metrics or {})
        metrics["sequence_audit"] = audit
        job.phase_metrics = metrics
        job.save(update_fields=["phase_metrics", "updated_at"])
    return audit
