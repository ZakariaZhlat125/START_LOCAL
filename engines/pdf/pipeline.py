from __future__ import annotations

import hashlib
import logging
import time
import tempfile
from collections import Counter, deque
from contextlib import ExitStack
from dataclasses import replace
from pathlib import Path

from django.core.files import File

import pymupdf as fitz
from django.conf import settings
from django.db import transaction
from django.db.models import Count, Sum
from django.utils import timezone

from apps.documents.models import Document, DocumentIdentifier
from apps.documents.identifier_service import set_primary_identifier
from apps.documents.primary_policy import choose_primary_candidate
from apps.ingestion.models import ProcessingJob, Upload
from apps.processing.task_manager import journal
from apps.processing.cancellation import checkpoint, finish_cancelled, TaskCancelled
from apps.processing.task_state import delivery_allowed, needs_cleanup, progress_event
from apps.ingestion.constants import ANY_BARCODE_MODE, SINGLE_DOCUMENT_MODE, SPLIT_ONLY_MODE
from apps.ingestion.sequence_audit import refresh_upload_sequence_audit
from apps.recognition.models import NumberCandidate, OCRRun
from engines.barcode.reader import normalize_barcode_value, scan_pdf_barcode_pages, verify_pdf_separator_pages
from engines.naming.decision import CandidateEvidence, decide_document_number
from engines.naming.extraction import select_primary_candidates
from engines.naming.normalization import normalize_arabic_text, normalize_number, safe_document_number
from engines.naming.metadata import extract_document_metadata
from engines.naming.sequences import complete_serial_range, extract_range_hint, verify_serial_sequence
from engines.ocr.page_worker import (
    _cache_dir, _cache_path, _safe_cache_path, _read_cache, _write_cache,
    _ocr_cache_identity, _serialize_recognition, _deserialize_recognition,
    _recognize_page_from_source, read_cached_page,
)
from engines.ocr.fast_serial import FastRead
from engines.ocr.supervisor import OCRSupervisor
from engines.resource_policy import plan as resource_plan, merge_ocr_metrics
from engines.pdf.errors import ProcessingError
from engines.pdf.sections import build_invoice_sections, build_sections
from engines.barcode.invoices import redact_symbols
from engines.pdf.checkpoints import EvidenceStore, engine_revision, scan_with_checkpoint, digest, assert_split_manifest

logger = logging.getLogger(__name__)

# Documents needing the full recognition between two checks of free resources.
_FULL_OCR_BATCH = 24


def _sha256(path: str, chunk_size: int = 4 * 1024 * 1024) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as stream:
        while chunk := stream.read(chunk_size):
            digest.update(chunk)
    return digest.hexdigest()


def _update_job(job: ProcessingJob, *, stage: str | None = None, progress: int | None = None) -> None:
    checkpoint(job)
    old_stage, old_progress = job.stage, job.progress
    if stage is not None:
        job.stage = stage
    if progress is not None:
        job.progress = max(0, min(100, int(progress)))
    job.heartbeat_at = timezone.now()
    job.save(update_fields=["stage", "progress", "heartbeat_at", "updated_at"])
    if progress_event(old_stage, old_progress, job.stage, job.progress):
        journal(job.upload_id, "progress", stage=job.stage, progress=job.progress, attempt=job.attempt_count, task_id=job.task_id)


def _barcode_cache_identity(source_hash: str, total_pages: int, target: str) -> dict:
    return {
        "kind": "barcode-pages",
        "verification_revision": "v3-p2-initial-only-1",
        "version": getattr(settings, "BARCODE_CACHE_VERSION", 1),
        "source_sha256": source_hash,
        "total_pages": total_pages,
        "separator_target": target,
        "scan_dpi": settings.BARCODE_SCAN_DPI,
        "retry_dpi": settings.BARCODE_RETRY_DPI,
        "verify_dpi": getattr(settings, "BARCODE_VERIFY_DPI", settings.BARCODE_RETRY_DPI),
        "final_dpi": getattr(settings, "BARCODE_FINAL_DPI", 260),
        "rescue_dpi": getattr(settings, "BARCODE_RESCUE_DPI", 220),
        "max_pixels": settings.PDF_MAX_PIXELS,
    }


def _load_barcode_cache(source_hash: str, total_pages: int, target: str):
    if not getattr(settings, "BARCODE_CACHE_ENABLED", True):
        return None, None
    path = _safe_cache_path("barcode", _barcode_cache_identity(source_hash, total_pages, target))
    if path is None:
        return None, None
    cached = _read_cache(path, getattr(settings, "OCR_CACHE_TTL_DAYS", 90))
    if not cached or cached.get("total_pages") != total_pages:
        return None, path
    try:
        pages = cached["pages"]
        result = {int(index): list(dict.fromkeys(str(v) for v in values)) for index, values in pages.items()}
        if set(result) != set(range(total_pages)):
            return None, path
        # A reusable barcode map must prove it contains the requested separator.
        # Older or malformed negative maps are never allowed to become cache hits.
        if not any(target in values for values in result.values()):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove negative barcode cache %s", path, exc_info=True)
            return None, path
        return result, path
    except (KeyError, TypeError, ValueError):
        try:
            path.unlink(missing_ok=True)
        except OSError:
            logger.warning("Could not remove invalid barcode cache %s", path, exc_info=True)
        return None, path


def _saved_fast_reads(store, starts):
    raw = store.read("fast-serial") if store else None
    try:
        reads = {
            int(start): FastRead(bool(item["labelled"]), str(item["value"]),
                                 *(_deserialize_recognition(item["recognition"]) if item["value"] else ()))
            for start, item in raw.items()
        }
    except (AttributeError, KeyError, TypeError, ValueError):
        return None
    return reads if set(reads) == set(starts) else None


def _complete_red_batch(supervisor, source_path, sections, filename, reads):
    """Try page two behind a small receipt only for a complete red-serial batch."""
    hint = extract_range_hint(filename)
    if not hint or len(reads) != len(sections) or len(reads) != hint[1] - hint[0] + 1:
        return None

    def red(read):
        return (read.value and read.bundle and read.bundle.attempts
                and read.bundle.attempts[-1].profile == "arabic_serial_template")

    pending = [s for s in sections if not reads[s.start_index].value]
    if sum(bool(red(read)) for read in reads.values()) < max(3, len(reads) - 1):
        return None
    batch = reads.copy()
    if pending:
        section = pending[0]
        start = section.start_index
        if reads[start].labelled or section.end_index <= start:
            return None
        with fitz.open(source_path) as source:
            first = source[start]
            if first.rect.height >= first.rect.width or first.rect.width >= 500 or first.get_text().strip():
                return None
        for _, reading in supervisor.read_serials(source_path, [start + 1]):
            if red(reading):
                batch[start] = replace(reading, bundle=replace(reading.bundle, page_number=2))
    if all(red(read) for read in batch.values()) and complete_serial_range(
            filename, [read.value for read in batch.values()]):
        return batch
    return None


def _read_confirmed_serials(supervisor, source_path, sections, filename, store, report):
    """Read every invoice serial quickly; keep those the sequence confirms.

    Returns ({start_index: (bundle, text)}, metrics). A document that is missing
    from the result is in doubt and needs the full recognition.
    """
    started = time.perf_counter()
    # Receipts sharing one page have no serial position of their own.
    per_page = Counter(section.start_index for section in sections)
    starts = [section.start_index for section in sections if per_page[section.start_index] == 1]
    reads = _saved_fast_reads(store, starts)
    if reads is None:
        reads = {}
        for start, read in supervisor.read_serials(source_path, starts):
            reads[start] = read
            report(len(reads), len(starts))
        if store:
            store.write("fast-serial", {str(start): {
                "labelled": read.labelled, "value": read.value,
                "recognition": _serialize_recognition(read.bundle, read.text) if read.value else None,
            } for start, read in reads.items()})
    confirmed = verify_serial_sequence(filename, [(reads[start].labelled, reads[start].value) for start in starts])
    if len(confirmed) < len(starts):
        batch = _complete_red_batch(supervisor, source_path, sections, filename, reads)
        if batch:
            reads = batch
            confirmed = set(range(len(starts)))
    result = {starts[i]: (reads[starts[i]].bundle, reads[starts[i]].text) for i in confirmed}
    return result, {
        "documents": len(sections), "invoices": sum(read.labelled for read in reads.values()),
        "read": sum(bool(read.value) for read in reads.values()), "confirmed": len(result),
        "seconds": round(time.perf_counter() - started, 3),
    }


def _persist_recognition(document: Document, bundle, combined_text: str, *, cache_hit: bool = False):
    document.ocr_text = combined_text[:100_000]
    document.normalized_text = normalize_arabic_text(combined_text[:100_000])
    document.document_type = bundle.document_type
    document.type_confidence = bundle.type_confidence or None
    metadata = extract_document_metadata(combined_text)
    document.document_date_text = metadata["document_date_text"]
    document.supplier_name = metadata["supplier_name"]
    document.supplier_invoice_reference = metadata["supplier_invoice_reference"]

    pdf_run = OCRRun.objects.create(
        document=document, source=OCRRun.Source.PDF_TEXT, page_number=bundle.page_number,
        raw_text=bundle.pdf_text[:100_000], elapsed_ms=0,
        average_confidence=100 if bundle.pdf_text else None, cache_hit=cache_hit,
    )
    run_by_key: dict[str, OCRRun] = {"pdf_text": pdf_run}

    for attempt in bundle.attempts:
        run = OCRRun.objects.create(
            document=document, source=OCRRun.Source.TESSERACT, page_number=bundle.page_number,
            dpi=attempt.dpi, psm=attempt.psm, preprocessing_profile=attempt.profile,
            language=settings.OCR_LANGUAGES, elapsed_ms=attempt.elapsed_ms,
            average_confidence=attempt.average_confidence, raw_text=attempt.text[:100_000],
            error_message=attempt.error, cache_hit=cache_hit,
        )
        run_by_key[f"tesseract:{attempt.dpi}:{attempt.psm}:{attempt.profile}"] = run

    primary = select_primary_candidates(list(bundle.candidates), bundle.document_type)
    primary_keys = {
        (item["value"], item["source"], item["run_key"], item.get("field_key", ""))
        for item in primary
    }
    all_evidence: list[CandidateEvidence] = []
    for item in bundle.candidates:
        field_key = (item.get("field_key") or "other_reference")[:48]
        source_key = item["source"]
        candidate_value = str(item["display_value"] or item["value"])[:100]
        normalized = str(item["value"] or "")[:100]
        identifier_normalized = normalize_number(candidate_value or normalized)[:100]
        run = run_by_key.get(item["run_key"])
        NumberCandidate.objects.create(
            document=document, ocr_run=run, source=source_key, page_number=bundle.page_number,
            field_key=field_key[:32], priority=item.get("priority", 0),
            value=candidate_value, normalized_value=normalized,
            label=str(item.get("label", ""))[:80], context=str(item.get("context", ""))[:500],
            confidence=item.get("confidence"),
        )
        if normalized:
            DocumentIdentifier.objects.update_or_create(
                document=document, field_key=field_key, normalized_value=identifier_normalized,
                source=source_key if source_key in {"pdf_text", "tesseract"} else "pdf_text",
                defaults={
                    "label": str(item.get("label") or field_key)[:120],
                    "value": candidate_value, "confidence": item.get("confidence"),
                    "is_primary": False, "is_verified": False,
                },
            )
        all_evidence.append(CandidateEvidence(
            value=item["value"], source=source_key, run_key=item["run_key"],
            confidence=item["confidence"], field_key=item.get("field_key", ""),
        ))

    evidence = [
        item for item in all_evidence
        if (item.value, item.source, item.run_key, item.field_key) in primary_keys
    ]
    decision = decide_document_number(
        evidence,
        minimum_ocr_runs=max(2, int(settings.OCR_AUTO_APPROVAL_MIN_RUNS)),
        minimum_confidence=settings.OCR_MIN_WORD_CONFIDENCE,
        support_confidence=getattr(settings, "OCR_MIN_SUPPORT_CONFIDENCE", 50),
        minimum_distinct_dpis=min(2, max(1, len(settings.OCR_DPI_STEPS))),
    )
    confidence_values = [
        float(item["confidence"]) for item in primary
        if item["confidence"] is not None and item["source"] == "tesseract"
    ]
    confidence = (sum(confidence_values) / len(confidence_values)) if confidence_values else None
    reason = decision.reason
    if bundle.candidates and not primary:
        reason = "no_primary_field_for_type"

    if metadata["supplier_invoice_reference"]:
        value = metadata["supplier_invoice_reference"]
        DocumentIdentifier.objects.update_or_create(
            document=document, field_key="supplier_invoice_reference",
            normalized_value=normalize_number(value)[:100], source="pdf_text",
            defaults={"label": "مرجع فاتورة المورد", "value": value[:100], "is_primary": False, "is_verified": False},
        )
    selected_primary = choose_primary_candidate(primary, decision.value, bundle.document_type) if decision.value else None
    if selected_primary is not None:
        primary_source = selected_primary.get("source")
        if primary_source not in {"pdf_text", "tesseract"}:
            primary_source = "pdf_text"
        set_primary_identifier(
            document,
            value=decision.value,
            field_key=selected_primary.get("field_key") or "document_number",
            source=primary_source,
            label=selected_primary.get("label") or selected_primary.get("field_key") or "رقم المستند",
            confidence=selected_primary.get("confidence"),
            verified=bool(decision.accepted),
        )
    else:
        DocumentIdentifier.objects.filter(document=document, is_primary=True).update(is_primary=False)
    return decision.value, decision.accepted, reason, confidence, bundle.document_type, bundle.type_confidence

def _save_section_pdf(source: fitz.Document, upload: Upload, section, ordinal: int, detected_by_page: dict[int, list[str]], separator_indexes: set[int], symbols=()) -> Document:
    if section.symbol_index is not None:
        value = symbols[section.symbol_index]["value"]
        barcodes = [value] if value else []
    else:
        barcodes = sorted({value for index in range(section.start_index, section.end_index + 1)
                           for value in detected_by_page.get(index, [])})
    document = Document.objects.create(
        upload=upload,
        ordinal=ordinal,
        start_page=section.start_index + 1,
        end_page=section.end_index + 1,
        status=Document.Status.PROCESSING,
        review_required=True,
        separator_before=(section.start_index - 1) in separator_indexes,
        separator_after=(section.end_index + 1) in separator_indexes,
        barcode_values=barcodes,
    )

    for barcode in document.barcode_values:
        normalized_barcode = normalize_number(normalize_barcode_value(str(barcode)))[:100]
        if normalized_barcode:
            DocumentIdentifier.objects.get_or_create(
                document=document, field_key="barcode_value", normalized_value=normalized_barcode,
                source=DocumentIdentifier.Source.BARCODE,
                defaults={"label": "باركود داخل المستند", "value": str(barcode)[:100], "is_primary": False, "is_verified": False},
            )

    temp_root = settings.PRIVATE_MEDIA_ROOT / "tmp"
    temp_root.mkdir(parents=True, exist_ok=True)
    temp_path = None
    output = fitz.open()
    try:
        output.insert_pdf(source, from_page=section.start_index, to_page=section.end_index)
        if symbols:
            redact_symbols(output[0], symbols, section.symbol_index)
        with tempfile.NamedTemporaryFile(prefix="section_", suffix=".pdf", dir=temp_root, delete=False) as temp_file:
            temp_path = Path(temp_file.name)
        if getattr(settings, "PDF_SPLIT_FAST_SAVE", True):
            # Source pages are copied unchanged. Avoid expensive full garbage
            # collection/content-stream cleaning for every split output.
            output.save(str(temp_path), garbage=1, deflate=bool(symbols), clean=False)
        else:
            output.save(str(temp_path), garbage=3, deflate=True, clean=True)
        with fitz.open(str(temp_path)) as verification:
            if verification.page_count != section.page_count:
                raise ProcessingError(
                    f"Split integrity failed for document {ordinal}: "
                    f"expected {section.page_count} pages, got {verification.page_count}."
                )
        with open(temp_path, "rb") as section_stream:
            document.output_file.save(
                f"{document.public_id}.pdf",
                File(section_stream, name=f"{document.public_id}.pdf"),
                save=False,
            )
        document.save(update_fields=["output_file", "updated_at"])
    finally:
        output.close()
        if temp_path and temp_path.exists():
            temp_path.unlink(missing_ok=True)

    return document


@transaction.atomic
def _apply_recognition(document: Document, bundle, combined_text: str, *, cache_hit: bool = False) -> Document:
    suggested_number, accepted, reason, confidence, document_type, type_confidence = _persist_recognition(
        document, bundle, combined_text, cache_hit=cache_hit
    )
    document.confidence = confidence
    document.document_type = document_type
    document.type_confidence = type_confidence or None

    if accepted:
        primary_candidates = select_primary_candidates(list(bundle.candidates), document.document_type)
        primary_field_keys = {item.get("field_key", "") for item in primary_candidates}
        if primary_field_keys:
            NumberCandidate.objects.filter(
                document=document,
                normalized_value=suggested_number,
                field_key__in=primary_field_keys,
            ).update(accepted=True)
        document.document_number = safe_document_number(suggested_number)
        document.suggested_name = document.document_number
        document.status = Document.Status.IDENTIFIED
        document.review_required = False
        document.review_reason = ""
    else:
        document.document_number = ""
        document.suggested_name = ""
        document.status = Document.Status.NEEDS_REVIEW
        document.review_required = True
        document.review_reason = reason

    document.save(update_fields=[
        "document_number", "suggested_name", "status", "review_required",
        "review_reason", "confidence", "document_type", "type_confidence",
        "document_date_text", "supplier_name", "supplier_invoice_reference",
        "ocr_text", "normalized_text", "updated_at",
    ])
    return document


def process_upload(upload_id: int, celery_task_id: str = "") -> dict:
    started = time.perf_counter()
    upload = Upload.objects.get(pk=upload_id)
    job, _ = ProcessingJob.objects.get_or_create(upload=upload)

    retrying_failed_job = False
    with transaction.atomic():
        job = ProcessingJob.objects.select_for_update().get(pk=job.pk)
        if job.status == ProcessingJob.Status.COMPLETED:
            return {"upload_id": upload_id, "status": "already_completed"}
        if job.status == ProcessingJob.Status.RUNNING:
            return {"upload_id": upload_id, "status": "already_running"}
        if celery_task_id and not delivery_allowed(job.status, job.task_id, celery_task_id):
            return {"upload_id": upload_id, "status": "delivery_ignored"}
        retrying_failed_job = needs_cleanup(job.status, job.attempt_count)
        job.status = ProcessingJob.Status.RUNNING
        job.stage = "validating"
        job.progress = 0
        job.attempt_count += 1
        job.task_id = celery_task_id
        job.last_error = ""
        job.started_at = timezone.now()
        job.heartbeat_at = timezone.now()
        job.finished_at = None
        job.save()
        upload.status = Upload.Status.PROCESSING
        upload.started_at = timezone.now()
        upload.error_message = ""
        upload.save(update_fields=["status", "started_at", "error_message"])

    journal(upload_id, "started", attempt=job.attempt_count, task_id=job.task_id)
    phase_metrics: dict[str, object] = {}
    failure_phase = "validating"
    try:
        checkpoint(job)
        source_path = upload.source_file.path
        if not upload.file_size_bytes:
            try:
                upload.file_size_bytes = Path(source_path).stat().st_size
                upload.save(update_fields=["file_size_bytes"])
            except OSError:
                pass
        source_hash = _sha256(source_path)
        if upload.sha256 and upload.sha256 != source_hash:
            raise ProcessingError("Source PDF changed; upload again before retrying.")
        if not upload.sha256:
            upload.sha256 = source_hash
            upload.save(update_fields=["sha256"])

        # Legacy single-document uploads are stored using the reserved marker.
        # Keep this path compatible with existing Upload rows and never scan/split
        # their internal invoice QR/barcodes.
        single_document_mode = upload.separator_barcode == SINGLE_DOCUMENT_MODE
        target = "" if single_document_mode else normalize_barcode_value(
            upload.separator_barcode or settings.SEPARATOR_BARCODE
        )
        split_only = upload.separator_barcode == SPLIT_ONLY_MODE
        any_barcode = split_only or upload.separator_barcode == ANY_BARCODE_MODE
        symbols_by_page = {}
        if any_barcode:
            target = ANY_BARCODE_MODE
        if not target and not single_document_mode:
            raise ProcessingError(
                "لم يتم تحديد باركود الفاصل. أدخل قيمة SEPARATOR_BARCODE في .env "
                "أو حدّدها لهذا الملف قبل إعادة المحاولة."
            )

        separator_indexes: list[int] = []
        detected_by_page: dict[int, list[str]] = {}
        total_pages = 0
        with fitz.open(source_path) as source:
            if not source.is_pdf:
                raise ProcessingError("The uploaded file is not a valid PDF.")
            if source.needs_pass:
                raise ProcessingError("Password-protected PDFs are not supported yet.")
            total_pages = source.page_count
            if total_pages < 1:
                raise ProcessingError("The PDF contains no pages.")

            checkpoint_metrics = {"barcode_pages_reused": 0, "ocr_documents_reused": 0, "ocr_documents_saved": 0}
            phase_metrics["checkpoints"] = checkpoint_metrics
            evidence_store = None
            if getattr(settings, "CHECKPOINTS_ENABLED", True):
                try:
                    evidence_store = EvidenceStore(settings.PRIVATE_MEDIA_ROOT, upload_id, {
                        "source": source_hash,
                        "barcode": _barcode_cache_identity(source_hash, total_pages, target),
                        "ocr": _ocr_cache_identity(source_hash, 0),
                        "engine": engine_revision(Path(__file__).resolve().parents[1]),
                    })
                except (OSError, ValueError, TypeError):
                    logger.warning("CHECKPOINT_INIT_FAILED upload=%s", upload_id, exc_info=True)
            checkpoint_metrics["enabled"] = evidence_store is not None
            barcode_store = evidence_store if getattr(settings, "BARCODE_CACHE_ENABLED", True) else None
            ocr_store = evidence_store if getattr(settings, "OCR_CACHE_ENABLED", True) else None
            if single_document_mode:
                detected_by_page = {}
                separator_indexes = []
                sections = build_sections(total_pages, [])
                phase_metrics.update({
                    "barcode_mode": "single_document",
                    "barcode_cache_hit": False,
                    "barcode_scan_seconds": 0.0,
                    "barcode_audit": {
                        "mode": "skipped_single_document",
                        "pages_scanned": 0,
                        "target_match_count": 0,
                        "verified_separator_pages": 0,
                    },
                })
                _update_job(job, stage="barcode_scan", progress=35)
            elif any_barcode:
                failure_phase = "barcode_initial"
                barcode_started = time.perf_counter()
                _update_job(job, stage="barcode_scan", progress=2)
                plan = resource_plan(Path(settings.BASE_DIR), "barcode", total_pages, settings.BARCODE_SCAN_WORKERS)

                def report_invoice_progress(done, total):
                    if done % max(1, settings.PROCESSING_PROGRESS_EVERY) == 0 or done == total:
                        checkpoint(job)
                        _update_job(job, stage="barcode_scan", progress=2 + round(35 * done / total))

                symbols_by_page = scan_pdf_barcode_pages(
                    source_path, total_pages, target, settings.BARCODE_SCAN_DPI,
                    settings.BARCODE_RETRY_DPI, settings.PDF_MAX_PIXELS,
                    workers=plan["workers"], parallel_min_pages=settings.BARCODE_SCAN_PARALLEL_MIN_PAGES,
                    source_document=source, progress=report_invoice_progress,
                )
                sections, separator_indexes = build_invoice_sections(total_pages, symbols_by_page)
                review_ranges = sorted({(s.start_index + 1, s.end_index + 1) for s in sections if s.review_reason})
                phase_metrics.update({
                    "barcode_mode": "any_barcode",
                    "resource_barcode": plan,
                    "barcode_scan_seconds": round(time.perf_counter() - barcode_started, 3),
                    "barcode_verified_separator_pages": len(separator_indexes),
                    "barcode_audit": {
                        "pages_scanned": total_pages,
                        "symbol_count": sum(len(hits) for hits in symbols_by_page.values()) - len(separator_indexes),
                        "review_ranges": [str(a) if a == b else f"{a}-{b}" for a, b in review_ranges],
                        "symbol_pages": [i + 1 for i, hits in symbols_by_page.items() if hits],
                    },
                })
            else:
                phase_metrics["barcode_mode"] = "barcode"
                _update_job(job, stage="barcode_scan", progress=2)
                barcode_started = time.perf_counter()
                failure_phase = "barcode_initial"
                barcode_plan = resource_plan(Path(settings.BASE_DIR), "barcode", total_pages, getattr(settings, "BARCODE_SCAN_WORKERS", 2))
                barcode_workers = barcode_plan["workers"]
                phase_metrics["resource_barcode"] = barcode_plan
                logger.info("RESOURCE_PLAN upload=%s stage=barcode workers=%s calibrated=%s reasons=%s", upload_id, barcode_workers, barcode_plan["calibrated"], barcode_plan["reasons"])
                progress_every = max(1, settings.PROCESSING_PROGRESS_EVERY)
                last_scan_progress = 2
                phase_metrics["processing_engine_revision"] = "P2-reliable-full-rescue"
                failure_phase = "barcode_initial"
                initial_started = time.perf_counter()

                def report_barcode_progress(done: int, total: int) -> None:
                    nonlocal last_scan_progress
                    checkpoint(job)
                    if done % progress_every == 0 or done == total:
                        # Keep progress monotonic if a spawned worker falls back
                        # to a sequential retry of the unreturned subset.
                        pct = max(last_scan_progress, 2 + round(24 * done / total))
                        if done == total or pct > last_scan_progress:
                            logger.info("BARCODE_PROGRESS upload=%s pages=%s/%s", upload_id, done, total)
                        last_scan_progress = pct
                        _update_job(job, stage="barcode_scan", progress=pct)

                detected_by_page, barcode_cache_path = _load_barcode_cache(
                    source_hash, total_pages, target
                )
                barcode_cache_hit = detected_by_page is not None
                if barcode_cache_hit:
                    for done in range(progress_every, total_pages + progress_every, progress_every):
                        report_barcode_progress(min(done, total_pages), total_pages)
                    if total_pages % progress_every:
                        report_barcode_progress(total_pages, total_pages)
                else:
                    detected_by_page = scan_with_checkpoint(
                        barcode_store, "initial", range(total_pages),
                        lambda indexes, progress, page_result: scan_pdf_barcode_pages(
                        source_path, total_pages, target,
                        settings.BARCODE_SCAN_DPI, settings.BARCODE_RETRY_DPI,
                        settings.PDF_MAX_PIXELS,
                        final_dpi=getattr(settings, "BARCODE_FINAL_DPI", 260),
                        workers=barcode_workers,
                        parallel_min_pages=getattr(settings, "BARCODE_SCAN_PARALLEL_MIN_PAGES", 96),
                        progress=progress, source_document=source, page_indexes=indexes, page_result=page_result,
                        ), report_barcode_progress, checkpoint_metrics,
                    )

                phase_metrics["barcode_initial_seconds"] = round(time.perf_counter() - initial_started, 3)
                failure_phase = "barcode_verification"
                # Freeze initial evidence before rescue mutates the working map.
                initial_page_map = {index: list(values) for index, values in detected_by_page.items()}
                phase_metrics["barcode_cache_hit"] = barcode_cache_hit
                phase_metrics["barcode_configured_workers"] = barcode_workers
                raw_target_pages = [
                    page_index for page_index, values in sorted(detected_by_page.items())
                    if target in values
                ]
                verification: dict[int, dict] = {}

                def verify_target_pages(page_indexes, verify_dpi: int, *, force: bool = False) -> None:
                    eligible = [i for i in sorted(set(page_indexes)) if i not in verification or
                                (force and not verification[i].get("accepted_as_separator"))]
                    started = time.perf_counter()
                    workers = resource_plan(Path(settings.BASE_DIR), "barcode", len(eligible), getattr(settings, "BARCODE_SCAN_WORKERS", 2))["workers"] if eligible else 1
                    logger.info("BARCODE_VERIFY_START upload=%s dpi=%s pages=%s workers=%s", upload_id, verify_dpi, len(eligible), workers)
                    def report_verify(done, total):
                        checkpoint(job)
                        if done % progress_every == 0 or done == total:
                            pct = 26 + round(3 * done / total) if not force else 35 + round(2 * done / total)
                            _update_job(job, stage="barcode_scan", progress=max(job.progress, pct))
                            logger.info("BARCODE_VERIFY_PROGRESS upload=%s dpi=%s pages=%s/%s", upload_id, verify_dpi, done, total)
                    results, backend = verify_pdf_separator_pages(
                        source_path, total_pages, target, verify_dpi, settings.PDF_MAX_PIXELS,
                        page_indexes=eligible, workers=workers,
                        source_document=source,
                        progress=report_verify,
                    )
                    phase_metrics.setdefault("barcode_verification_passes", []).append({
                        "pages": len(eligible), "backend": backend, "dpi": verify_dpi,
                        "seconds": round(time.perf_counter() - started, 3),
                    })
                    logger.info("BARCODE_VERIFY_END upload=%s dpi=%s pages=%s backend=%s seconds=%.3f", upload_id, verify_dpi, len(eligible), backend, time.perf_counter()-started)
                    for page_index, (accepted, detail) in results.items():
                        detail["source_page"] = page_index + 1
                        detail["verification_dpi"] = int(verify_dpi)
                        verification[page_index] = detail
                        if accepted and page_index not in separator_indexes:
                            separator_indexes.append(page_index)
                        elif not accepted and page_index in separator_indexes:
                            separator_indexes.remove(page_index)

                verify_dpi = int(getattr(settings, "BARCODE_VERIFY_DPI", settings.BARCODE_RETRY_DPI))
                verify_target_pages(raw_target_pages, verify_dpi)
                separator_indexes = sorted(set(separator_indexes))
                phase_metrics["barcode_target_match_pages_initial"] = len(raw_target_pages)

                # A filename range is only a QA hint. It never creates a number
                # or a separator. A modest shortfall triggers one bounded full-file
                # rescue pass, then every newly decoded target is re-verified.
                range_hint = extract_range_hint(upload.original_filename)
                expected_documents = (range_hint[1] - range_hint[0] + 1) if range_hint else None
                current_sections = build_sections(total_pages, separator_indexes)
                section_gap = (expected_documents - len(current_sections)) if expected_documents is not None else 0
                max_range_gap = max(5, min(25, int(expected_documents * 0.20))) if expected_documents else 0
                should_rescue = (not separator_indexes) or (0 < section_gap <= max_range_gap)

                if should_rescue:
                    failure_phase = "barcode_rescue"
                    rescue_dpi = max(
                        int(getattr(settings, "BARCODE_RESCUE_DPI", 220)),
                        int(settings.BARCODE_SCAN_DPI) + 1,
                    )
                    rescue_retry_dpi = max(
                        rescue_dpi, int(getattr(settings, "BARCODE_FINAL_DPI", 260))
                    )
                    rescue_started = time.perf_counter()
                    rescue_trigger = "no_verified_separator" if not separator_indexes else "filename_range_gap"
                    accepted_before_rescue = set(separator_indexes)
                    initial_target_indexes = set(raw_target_pages)
                    rescue_indexes = [i for i in range(total_pages) if i not in accepted_before_rescue]
                    # A page whose own barcode was read is in doubt only if it
                    # also resembles a separator; the scanner checks that first.
                    decoded_pages = [i for i, values in detected_by_page.items() if values and target not in values]
                    rescue_plan = resource_plan(Path(settings.BASE_DIR), "barcode", len(rescue_indexes), getattr(settings, "BARCODE_SCAN_WORKERS", 2))
                    rescue_workers = rescue_plan["workers"]
                    phase_metrics["resource_barcode_rescue"] = rescue_plan
                    logger.info("BARCODE_RESCUE_START upload=%s trigger=%s pages=%s workers=%s dpi=%s gap=%s", upload_id, rescue_trigger, len(rescue_indexes), rescue_workers, rescue_dpi, section_gap)
                    def report_rescue(done, total):
                        checkpoint(job)
                        if done % progress_every == 0 or done == total:
                            pct = 29 + round(6 * done / total)
                            _update_job(job, stage="barcode_scan", progress=max(job.progress, pct))
                            logger.info("BARCODE_RESCUE_PROGRESS upload=%s pages=%s/%s", upload_id, done, total)
                    rescue_map = scan_with_checkpoint(
                        barcode_store, "rescue", rescue_indexes,
                        lambda indexes, progress, page_result: scan_pdf_barcode_pages(
                        source_path, total_pages, target,
                        rescue_dpi, rescue_retry_dpi, settings.PDF_MAX_PIXELS,
                        final_dpi=rescue_retry_dpi,
                        workers=rescue_workers,
                        parallel_min_pages=getattr(settings, "BARCODE_SCAN_PARALLEL_MIN_PAGES", 96),
                        progress=progress, source_document=source, page_indexes=indexes, page_result=page_result,
                        decoded_pages=decoded_pages,
                        ), report_rescue,
                        checkpoint_metrics,
                    )
                    for page_index, values in rescue_map.items():
                        detected_by_page[page_index] = list(dict.fromkeys([
                            *detected_by_page.get(page_index, []), *values,
                        ]))
                    rescued_target_pages = [
                        page_index for page_index, values in rescue_map.items() if target in values
                    ]
                    # Re-evaluate pages at the higher DPI: a low-DPI false read
                    # may disappear, while a genuine divider may become clear.
                    failure_phase = "barcode_rescue_verification"
                    verify_target_pages(rescued_target_pages, rescue_retry_dpi, force=True)
                    separator_indexes = sorted(set(separator_indexes))
                    phase_metrics["barcode_rescue_dpi"] = rescue_dpi
                    phase_metrics["barcode_rescue_seconds"] = round(time.perf_counter() - rescue_started, 3)
                    phase_metrics["barcode_rescue_pages"] = len(rescue_indexes)
                    phase_metrics["barcode_rescue_confirmed_pages_skipped"] = len(accepted_before_rescue)
                    phase_metrics["barcode_rescue_trigger"] = rescue_trigger
                    phase_metrics["barcode_rescue_target_pages"] = len(rescued_target_pages)
                    phase_metrics["barcode_rescue_new_target_pages"] = len(set(rescued_target_pages) - initial_target_indexes)
                    # Counterfactual only: a raw-target-only rescue is not safe unless
                    # full-rescue parity has been demonstrated on a diverse corpus.
                    verified_after = set(separator_indexes) - accepted_before_rescue
                    raw_candidates = set(rescue_indexes) & initial_target_indexes
                    phase_metrics["barcode_rescue_shadow"] = {
                        "policy": "raw_target_only_counterfactual",
                        "applied": False,
                        "candidate_pages": len(raw_candidates),
                        "full_pages": len(rescue_indexes),
                        "new_verified_pages": len(verified_after),
                        "new_verified_outside_candidates": len(verified_after - raw_candidates),
                        "separator_parity_for_this_upload": not bool(verified_after - raw_candidates),
                        "already_decoded_pages": len(decoded_pages),
                    }
                    logger.info("BARCODE_RESCUE_END upload=%s seconds=%s shadow=%s", upload_id, phase_metrics["barcode_rescue_seconds"], phase_metrics["barcode_rescue_shadow"])

                failure_phase = "barcode_coverage"
                _update_job(job, stage="barcode_scan", progress=max(job.progress, 37))

                sections = build_sections(total_pages, separator_indexes)
                content_pages = [i for section in sections for i in range(section.start_index, section.end_index + 1)]
                if sorted(content_pages + separator_indexes) != list(range(total_pages)):
                    raise RuntimeError("Page coverage audit failed: missing or duplicate source pages")
                phase_metrics["barcode_page_coverage"] = {
                    "source_pages": total_pages, "content_pages": len(content_pages),
                    "separator_pages": len(separator_indexes), "complete": True,
                    "consecutive_separator_pairs": sum(b == a + 1 for a, b in zip(separator_indexes, separator_indexes[1:])),
                    "leading_separator": 0 in separator_indexes,
                    "trailing_separator": total_pages - 1 in separator_indexes,
                }
                target_match_pages = [
                    index + 1 for index, values in sorted(detected_by_page.items()) if target in values
                ]
                other_barcode_pages = [
                    (index, values) for index, values in sorted(detected_by_page.items())
                    if values and target not in values
                ]
                phase_metrics["barcode_audit"] = {
                    "target": target,
                    "pages_scanned": total_pages,
                    "pages_with_any_barcode": sum(bool(values) for values in detected_by_page.values()),
                    "target_match_count": len(target_match_pages),
                    "target_match_pages_first_500": target_match_pages[:500],
                    "target_match_page_list_truncated": len(target_match_pages) > 500,
                    "other_barcode_page_count": len(other_barcode_pages),
                    "other_barcode_page_samples": [
                        {"page": index + 1, "values": list(values[:5])}
                        for index, values in other_barcode_pages[:100]
                    ],
                    "other_barcode_sample_truncated": len(other_barcode_pages) > 100,
                }
                phase_metrics["barcode_verified_separator_pages"] = len(separator_indexes)
                phase_metrics["barcode_rejected_target_pages"] = sum(
                    1 for item in verification.values() if not item.get("accepted_as_separator")
                )
                phase_metrics["barcode_separator_verification"] = list(verification.values())[:100]
                if expected_documents is not None:
                    phase_metrics["barcode_filename_range_expected_documents"] = expected_documents
                    phase_metrics["barcode_sections_after_rescue"] = len(sections)
                    phase_metrics["barcode_sections_shortfall"] = max(0, expected_documents - len(sections))

                # Only cache complete scans that contain at least one visually
                # verified separator. Internal QR/barcodes remain page content.
                if (
                    barcode_cache_path is not None
                    and len(detected_by_page) == total_pages
                    and separator_indexes
                ):
                    _write_cache(barcode_cache_path, {
                        "total_pages": total_pages,
                        "pages": {str(index): values for index, values in initial_page_map.items()},
                    })

                phase_metrics["barcode_scan_seconds"] = round(time.perf_counter() - barcode_started, 3)
                if not separator_indexes:
                    observed = Counter(value for values in detected_by_page.values() for value in values)
                    examples = [
                        f"{value} (صفحات {','.join(str(i + 1) for i, vals in detected_by_page.items() if value in vals)[:90]})"
                        for value, _ in observed.most_common(5)
                    ]
                    observed_pages = sum(bool(values) for values in detected_by_page.values())
                    found_text = "؛ ".join(examples) if examples else "لم يُقرأ أي باركود"
                    rejected = phase_metrics.get("barcode_rejected_target_pages", 0)
                    raise ProcessingError(
                        f"لم يتم تأكيد صفحة فاصل للباركود '{target}'. "
                        f"التطابقات الخام: {len(target_match_pages)} صفحة؛ رفض الفحص البصري {rejected} صفحة. "
                        f"إجمالي صفحات الباركود المكتشفة: {observed_pages}. أمثلة: {found_text}. "
                        "لم يقسم النظام صفحات تبدو مستندات أو فواتير عادية؛ راجع صفحات التطابق في تقرير العملية."
                    )

            failure_phase = "split_manifest"
            split_manifest = {
                "total_pages": total_pages,
                "separator_indexes": sorted(separator_indexes),
                "sections": [[section.start_index, section.end_index] for section in sections],
                "filename": upload.original_filename,
                "single_document_mode": bool(single_document_mode),
            }
            if any_barcode:
                split_manifest["symbols"] = digest(symbols_by_page)
            phase_metrics["split_manifest_sha256"] = digest(split_manifest)
            phase_metrics["split_manifest_reused"] = assert_split_manifest(evidence_store, split_manifest)
            checkpoint(job)
            # A failed attempt may have produced a partial set of files. Remove that
            # attempt before restarting so the unique (upload, ordinal) constraint
            # and stored files remain consistent. Completed jobs are never reset.
            if retrying_failed_job:
                for previous_document in upload.documents.only("id", "output_file").iterator():
                    if previous_document.output_file:
                        previous_document.output_file.delete(save=False)
                upload.documents.all().delete()
                upload.document_count = 0
                upload.save(update_fields=["document_count"])

            upload.total_pages = total_pages
            upload.separator_pages = len(separator_indexes)
            upload.save(update_fields=["total_pages", "separator_pages"])
            if not sections:
                raise ProcessingError("The PDF contains separator pages but no document pages between them.")
            expected_content_pages = total_pages - len(set(separator_indexes))
            covered = [i for section in sections if section.symbol_index in (None, 0)
                       for i in range(section.start_index, section.end_index + 1)]
            if sorted(covered + separator_indexes) != list(range(total_pages)):
                raise ProcessingError("Missing or repeated source page")
            actual_content_pages = len(covered)
            if any_barcode:
                phase_metrics["barcode_page_coverage"] = {
                    "source_pages": total_pages, "content_pages": actual_content_pages,
                    "separator_pages": len(separator_indexes), "complete": True,
                }
            if actual_content_pages != expected_content_pages:
                raise ProcessingError(
                    f"Source page integrity failed: expected {expected_content_pages} content pages, "
                    f"planned {actual_content_pages}."
                )

            failure_phase = "splitting_and_ocr"
            _update_job(job, stage="splitting_and_ocr", progress=38)
            split_started = time.perf_counter()
            created = 0
            accepted_numbers: dict[tuple[str, str], Document] = {}
            pending_recognition = deque()
            ocr_plan = resource_plan(Path(settings.BASE_DIR), "ocr", len(sections), getattr(settings, "OCR_DOCUMENT_WORKERS", 2))
            phase_metrics["resource_ocr"] = ocr_plan
            split_pdf_seconds = 0.0
            processed = 0
            progress_start = 38

            def update_progress(*, force=True):
                share = (created + 5 * processed) / (6 * len(sections))
                pct = progress_start + round((98 - progress_start) * share)
                if force or pct != job.progress:
                    _update_job(job, stage="splitting_and_ocr", progress=pct)

            def report_fast(done, total):
                checkpoint(job)
                pct = 38 + round(10 * done / total)
                if pct != job.progress:
                    _update_job(job, stage="splitting_and_ocr", progress=pct)

            separator_set = set(separator_indexes)

            def save_section(section):
                nonlocal split_pdf_seconds
                checkpoint(job)
                split_one_started = time.perf_counter()
                document = _save_section_pdf(
                    source, upload, section, created + 1,
                    detected_by_page, separator_set, symbols_by_page.get(section.start_index, ()),
                )
                split_pdf_seconds += time.perf_counter() - split_one_started
                return document

            batch_metrics = []
            phase_metrics["resource_ocr_batches"] = []
            with ExitStack() as pool_stack:
                def open_pool(workers):
                    return pool_stack.enter_context(OCRSupervisor(
                        workers, mode=getattr(settings, "OCR_EXECUTION_MODE", "process"),
                        heartbeat=update_progress,
                    ))

                ocr_pool = None
                fast_reads = {}
                if getattr(settings, "FAST_SERIAL_ENABLED", True) and len(sections) >= 3:
                    ocr_pool = open_pool(ocr_plan["workers"])
                    fast_reads, phase_metrics["fast_serial"] = _read_confirmed_serials(
                        ocr_pool, source_path, sections, upload.original_filename, ocr_store, report_fast)
                    progress_start = 48
                    logger.info("FAST_SERIAL upload=%s metrics=%s", upload_id, phase_metrics["fast_serial"])
                    # An earlier full recognition of the same page is richer.
                    for start in list(fast_reads):
                        if read_cached_page(source_hash, start) is not None:
                            del fast_reads[start]

                full_total = sum(section.start_index not in fast_reads for section in sections)
                batches = [[]]
                doubtful = 0
                for section in sections:
                    if section.start_index not in fast_reads:
                        if doubtful == _FULL_OCR_BATCH:
                            batches.append([])
                            doubtful = 0
                        doubtful += 1
                    batches[-1].append(section)
                for batch_number, batch in enumerate(batches):
                    checkpoint(job)
                    batch_start = created
                    if batch_number == 0:
                        batch_plan = ocr_plan
                    else:
                        batch_plan = resource_plan(
                            Path(settings.BASE_DIR), "ocr", max(len(batch), ocr_pool.workers),
                            getattr(settings, "OCR_DOCUMENT_WORKERS", 2))
                    ocr_workers = batch_plan["workers"]
                    phase_metrics["resource_ocr_batches"].append({**batch_plan, "start_document": batch_start + 1})
                    logger.info("RESOURCE_PLAN upload=%s stage=ocr batch_start=%s workers=%s calibrated=%s reasons=%s", upload_id, batch_start + 1, ocr_workers, batch_plan["calibrated"], batch_plan["reasons"])
                    if ocr_pool is None or ocr_pool.workers != ocr_workers:
                        if ocr_pool is not None:
                            batch_metrics.append(ocr_pool.metrics())
                        pool_stack.close()
                        ocr_pool = open_pool(ocr_workers)
                    ocr_pool.share_pages = full_total < ocr_pool.workers

                    def consume_one():
                        nonlocal processed
                        document, ticket, restored, evidence_name = pending_recognition.popleft()
                        checkpoint(job)
                        fast = fast_reads.get(document.start_page - 1) if ticket is None and restored is None else None
                        if fast is not None:
                            bundle, combined_text = fast
                            cache_hit = False
                        elif restored is not None:
                            bundle, combined_text = restored
                            cache_hit = True
                            checkpoint_metrics["ocr_documents_reused"] += 1
                        else:
                            bundle, combined_text, cache_hit = ocr_pool.result(ticket)
                            all_failed = bool(bundle.attempts) and not bundle.pdf_text and all(item.error for item in bundle.attempts)
                            if ocr_store and not all_failed:
                                if ocr_store.write(evidence_name, _serialize_recognition(bundle, combined_text)):
                                    checkpoint_metrics["ocr_documents_saved"] += 1
                        checkpoint(job)
                        document = _apply_recognition(document, bundle, combined_text, cache_hit=cache_hit)
                        boundary_reason = sections[document.ordinal - 1].review_reason
                        if boundary_reason:
                            document.status = Document.Status.NEEDS_REVIEW
                            document.review_required = True
                            document.review_reason = boundary_reason
                            document.save(update_fields=["status", "review_required", "review_reason"])
                        if document.document_number:
                            normalized = (document.document_type, normalize_number(document.document_number))
                            if normalized in accepted_numbers:
                                previous_document = accepted_numbers[normalized]
                                for duplicate in (previous_document, document):
                                    duplicate.document_number = ""
                                    duplicate.suggested_name = ""
                                    duplicate.status = Document.Status.NEEDS_REVIEW
                                    duplicate.review_required = True
                                    duplicate.review_reason = "duplicate_number_in_upload"
                                    duplicate.save(update_fields=[
                                        "document_number", "suggested_name", "status",
                                        "review_required", "review_reason", "updated_at",
                                    ])
                                    NumberCandidate.objects.filter(document=duplicate).update(accepted=False)
                                    DocumentIdentifier.objects.filter(document=duplicate).update(is_primary=False, is_verified=False)
                            else:
                                accepted_numbers[normalized] = document
                        processed += 1
                        update_progress(force=False)
                        if processed % 5 == 0 or processed == len(sections):
                            logger.info("OCR_PROGRESS upload=%s documents=%s/%s", upload_id, processed, len(sections))

                    for section in batch:
                        document = save_section(section)
                        evidence_name = f"ocr-{section.start_index}-{section.end_index}"
                        restored = None
                        if ocr_store:
                            raw = ocr_store.read(evidence_name)
                            if raw is not None:
                                try:
                                    restored = _deserialize_recognition(raw)
                                except (KeyError, TypeError, ValueError, AttributeError):
                                    restored = None
                        needs_full = restored is None and section.start_index not in fast_reads
                        ticket = ocr_pool.submit(source_path, section.start_index, source_hash, split_only) if needs_full else None
                        pending_recognition.append((document, ticket, restored, evidence_name))
                        created += 1
                        update_progress(force=False)
                        while pending_recognition and (
                                pending_recognition[0][1] is None or ocr_pool.pending >= ocr_pool.max_pending):
                            consume_one()
                    while pending_recognition:
                        consume_one()
                if ocr_pool is not None:
                    batch_metrics.append(ocr_pool.metrics())

            phase_metrics.update(merge_ocr_metrics(batch_metrics))
            phase_metrics["header_only"] = split_only
            logger.info("CHECKPOINT_SUMMARY upload=%s metrics=%s", upload_id, checkpoint_metrics)

            phase_metrics["split_pdf_seconds"] = round(split_pdf_seconds, 3)
            phase_metrics["split_ocr_seconds"] = round(time.perf_counter() - split_started, 3)
            ocr_stats = OCRRun.objects.filter(
                document__upload=upload,
                source=OCRRun.Source.TESSERACT,
                cache_hit=False,
            ).aggregate(
                run_count=Count("id"),
                total_ms=Sum("elapsed_ms"),
            )
            phase_metrics["ocr_attempts"] = int(ocr_stats["run_count"] or 0)
            phase_metrics["ocr_total_seconds"] = round((ocr_stats["total_ms"] or 0) / 1000, 3)
            phase_metrics["ocr_cache_hits"] = OCRRun.objects.filter(
                document__upload=upload, source=OCRRun.Source.TESSERACT, cache_hit=True
            ).count()
            phase_metrics["sequence_audit"] = refresh_upload_sequence_audit(
                upload, job, persist=False
            )
            needs_review = Document.objects.filter(upload=upload, review_required=True, is_deleted=False).count()
            upload.document_count = created
            upload.save(update_fields=["document_count"])

        failure_phase = "quality_validation"
        _update_job(job, stage="quality_validation", progress=99)
        quality_started = time.perf_counter()
        try:
            from engines.quality.evaluator import evaluate_upload
            quality_result = evaluate_upload(upload, persist=True)
            phase_metrics["quality"] = {
                key: value for key, value in quality_result.items() if key != "documents"
            }
        except Exception as quality_exc:
            # Quality checks must never corrupt an otherwise successful PDF split.
            logger.exception("QUALITY_EVALUATION_FAILED upload=%s", upload_id)
            phase_metrics["quality"] = {
                "status": "unavailable",
                "error": f"{type(quality_exc).__name__}: {str(quality_exc)[:500]}",
            }
        phase_metrics["quality_seconds"] = round(time.perf_counter() - quality_started, 3)

        elapsed = round(time.perf_counter() - started, 3)
        phase_metrics["total_seconds"] = elapsed
        with transaction.atomic():
            Upload.objects.select_for_update().get(pk=upload_id)
            ProcessingJob.objects.select_for_update().get(pk=job.pk)
            checkpoint(job)
            upload.status = Upload.Status.PARTIAL if needs_review else Upload.Status.COMPLETED
            upload.finished_at = timezone.now()
            upload.save(update_fields=["document_count", "status", "finished_at"])
            job.phase_metrics = phase_metrics
            job.elapsed_ms = int(elapsed * 1000)
            job.pages_per_second = round(total_pages / elapsed, 2) if elapsed else None
            job.documents_per_minute = round(created * 60 / elapsed, 2) if elapsed else None
            job.status = ProcessingJob.Status.COMPLETED
            job.stage = "completed"
            job.progress = 100
            job.finished_at = timezone.now()
            job.heartbeat_at = timezone.now()
            job.save(update_fields=[
                "status", "stage", "progress", "phase_metrics", "elapsed_ms",
                "pages_per_second", "documents_per_minute", "finished_at",
                "heartbeat_at", "updated_at",
            ])

        journal(upload_id, "completed", attempt=job.attempt_count, task_id=job.task_id, progress=100, documents=created, needs_review=needs_review)
        elapsed = round(time.perf_counter() - started, 2)
        logger.info(
            "UPLOAD_PROCESSED id=%s pages=%s separators=%s documents=%s review=%s elapsed_seconds=%s",
            upload_id, total_pages, len(separator_indexes), created, needs_review, elapsed,
        )
        return {
            "upload_id": upload_id,
            "status": upload.status,
            "pages": total_pages,
            "separators": len(separator_indexes),
            "documents": created,
            "needs_review": needs_review,
            "elapsed_seconds": elapsed,
            "phase_metrics": phase_metrics,
            "pages_per_second": job.pages_per_second,
            "documents_per_minute": job.documents_per_minute,
        }

    except TaskCancelled:
        return finish_cancelled(job)
    except Exception as exc:
        logger.exception("UPLOAD_PROCESSING_FAILED id=%s phase=%s progress=%s", upload_id, failure_phase, job.progress)
        phase_metrics["failure_phase"] = failure_phase
        phase_metrics["failure_progress"] = job.progress
        phase_metrics["failure_partial_metrics"] = True
        job.phase_metrics = phase_metrics
        job.status = ProcessingJob.Status.FAILED
        job.stage = "failed"
        job.last_error = f"{type(exc).__name__}: {str(exc)[:2000]}"
        job.finished_at = timezone.now()
        job.heartbeat_at = timezone.now()
        job.save(update_fields=["status", "stage", "last_error", "finished_at", "heartbeat_at", "updated_at", "phase_metrics"])
        upload.status = Upload.Status.FAILED if not upload.documents.exists() else Upload.Status.PARTIAL
        upload.error_message = job.last_error
        upload.finished_at = timezone.now()
        upload.save(update_fields=["status", "error_message", "finished_at"])
        journal(upload_id, "failed", attempt=job.attempt_count, task_id=job.task_id, error_type=type(exc).__name__)
        raise
