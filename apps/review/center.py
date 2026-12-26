from __future__ import annotations

from collections import defaultdict
from datetime import timedelta

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction
from django.db.models import Avg, Count, F, Q
from django.http import Http404
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_POST

from apps.audit.models import AuditEvent
from apps.documents.models import Document
from apps.ingestion.models import ProcessingJob, Upload
from apps.review.models import ReviewDecision
from engines.naming.normalization import normalize_arabic_text, normalize_number


REVIEW_REASON_LABELS = {
    "no_labelled_number": "لم يُعثر على رقم بجوار تسمية معروفة",
    "conflicting_candidates": "تعارض بين قراءات الرقم",
    "insufficient_independent_evidence": "الأدلة المستقلة غير كافية",
    "duplicate_number_in_upload": "رقم مكرر داخل عملية الرفع",
    "low_confidence_evidence": "ثقة القراءة أقل من الحد المعتمد",
    "no_primary_field_for_type": "لا يوجد رقم رئيسي مناسب لنوع المستند",
    "label_focus_disagreement": "القراءة المركّزة تختلف عن قراءة الصفحة",
    "manual_identifier_missing": "لم يُدخل رقم أساسي أثناء المراجعة",
}

HIGH_PRIORITY_REASONS = {"conflicting_candidates", "duplicate_number_in_upload"}
SAMPLE_ACTION = "precision_audit_sampled"
SAMPLE_CONFIRMED_ACTION = "precision_audit_confirmed"


def _safe_int(value: str, default: int = 0) -> int:
    try:
        result = int(value)
        return result if result >= 0 else default
    except (TypeError, ValueError):
        return default


def _performance_summary(user, since):
    jobs = list(
        ProcessingJob.objects.filter(
            upload__owner=user,
            upload__deleted_at__isnull=True,
            status=ProcessingJob.Status.COMPLETED,
            finished_at__gte=since,
        )
        .order_by("-finished_at")
        .values(
            "elapsed_ms", "pages_per_second", "documents_per_minute", "phase_metrics"
        )[:100]
    )
    phases = defaultdict(list)
    ocr_attempts = 0
    ocr_cache_hits = 0
    barcode_cache_hits = 0
    total_elapsed = []
    pages_rates = []
    document_rates = []

    for job in jobs:
        elapsed_ms = int(job.get("elapsed_ms") or 0)
        if elapsed_ms > 0:
            total_elapsed.append(elapsed_ms / 1000)
        if job.get("pages_per_second") is not None:
            pages_rates.append(float(job["pages_per_second"]))
        if job.get("documents_per_minute") is not None:
            document_rates.append(float(job["documents_per_minute"]))

        metrics = job.get("phase_metrics") or {}
        if not isinstance(metrics, dict):
            continue
        ocr_attempts += _safe_int(metrics.get("ocr_attempts"))
        ocr_cache_hits += _safe_int(metrics.get("ocr_cache_hits"))
        barcode_cache_hits += int(bool(metrics.get("barcode_cache_hit")))
        for key in ("barcode_scan_seconds", "split_pdf_seconds", "split_ocr_seconds", "quality_seconds"):
            value = metrics.get(key)
            try:
                numeric = float(value)
            except (TypeError, ValueError):
                continue
            if numeric >= 0:
                phases[key].append(numeric)

    phase_averages = {
        key: (sum(values) / len(values))
        for key, values in phases.items() if values
    }
    bottleneck_key = max(phase_averages, key=phase_averages.get) if phase_averages else ""
    bottleneck_labels = {
        "barcode_scan_seconds": "مسح الباركود",
        "split_pdf_seconds": "إنشاء ملفات PDF",
        "split_ocr_seconds": "OCR والتعرف على المستندات",
        "quality_seconds": "فحص الجودة",
    }
    cache_denominator = ocr_attempts + ocr_cache_hits

    return {
        "jobs_count": len(jobs),
        "average_elapsed_seconds": (sum(total_elapsed) / len(total_elapsed)) if total_elapsed else None,
        "average_pages_per_second": (sum(pages_rates) / len(pages_rates)) if pages_rates else None,
        "average_documents_per_minute": (sum(document_rates) / len(document_rates)) if document_rates else None,
        "ocr_attempts": ocr_attempts,
        "ocr_cache_hits": ocr_cache_hits,
        "ocr_cache_rate": (100.0 * ocr_cache_hits / cache_denominator) if cache_denominator else None,
        "barcode_cache_hits": barcode_cache_hits,
        "phase_averages": phase_averages,
        "bottleneck_label": bottleneck_labels.get(bottleneck_key, "غير متاح"),
    }


def _wilson_interval(successes: int, total: int, z: float = 1.96):
    """95% Wilson score interval; avoids false precision for small audit samples."""
    if total <= 0:
        return None, None
    proportion = successes / total
    z2 = z * z
    denominator = 1.0 + z2 / total
    center = (proportion + z2 / (2.0 * total)) / denominator
    margin = (
        z
        * ((proportion * (1.0 - proportion) / total) + (z2 / (4.0 * total * total))) ** 0.5
        / denominator
    )
    return max(0.0, center - margin), min(1.0, center + margin)


def _precision_sample_rows(user, *, limit: int = 2000):
    """Return recent, owner-scoped sampled auto-identifications and their audit state."""
    events = list(
        AuditEvent.objects.filter(
            action=SAMPLE_ACTION,
            entity_type="Document",
        ).order_by("-created_at")[:limit]
    )
    newest_by_document = {}
    for event in events:
        try:
            document_id = int(event.entity_id)
        except (TypeError, ValueError):
            continue
        newest_by_document.setdefault(document_id, event)

    if not newest_by_document:
        return [], {"total": 0, "completed": 0, "corrected": 0}

    documents = Document.objects.filter(
        pk__in=list(newest_by_document),
        upload__owner=user,
        upload__deleted_at__isnull=True,
        is_deleted=False,
    ).select_related("upload").prefetch_related("number_candidates")
    doc_by_id = {document.pk: document for document in documents}
    decisions = ReviewDecision.objects.filter(
        document_id__in=list(doc_by_id)
    ).order_by("document_id", "created_at")
    after_sample = defaultdict(list)
    for decision in decisions:
        sample_event = newest_by_document.get(decision.document_id)
        if sample_event and decision.created_at > sample_event.created_at:
            after_sample[decision.document_id].append(decision)

    rows = []
    completed = 0
    corrected = 0
    for document_id, event in newest_by_document.items():
        document = doc_by_id.get(document_id)
        if document is None:
            continue
        sample_decisions = after_sample.get(document_id, [])
        explicitly_confirmed = any(item.decision == "audit_ok" for item in sample_decisions)
        number_corrected = any(
            item.decision == "manual_edit" and item.previous_number != item.approved_number
            for item in sample_decisions
        )
        # A metadata-only save does not count as a completed precision audit.
        is_completed = explicitly_confirmed or number_corrected
        if is_completed:
            completed += 1
            if number_corrected:
                corrected += 1
        else:
            rows.append({"document": document, "sample_event": event})

    rows.sort(key=lambda row: row["sample_event"].created_at)
    successful = max(0, completed - corrected)
    lower, upper = _wilson_interval(successful, completed)
    return rows, {
        "total": len(doc_by_id),
        "completed": completed,
        "corrected": corrected,
        "successful": successful,
        "agreement_rate": (100.0 * successful / completed) if completed else None,
        "wilson_low": (100.0 * lower) if lower is not None else None,
        "wilson_high": (100.0 * upper) if upper is not None else None,
    }


@login_required
def review_center(request):
    now = timezone.now()
    since = now - timedelta(days=30)
    tab = request.GET.get("tab", "queue").strip().lower()
    if tab not in {"queue", "samples"}:
        tab = "queue"

    queue = Document.objects.filter(
        upload__owner=request.user,
        upload__deleted_at__isnull=True,
        is_deleted=False,
        review_required=True,
    ).exclude(
        status=Document.Status.PROCESSING,
    ).exclude(
        upload__status__in=[Upload.Status.QUEUED, Upload.Status.PROCESSING],
    ).select_related("upload").prefetch_related("number_candidates__ocr_run", "ocr_runs")

    query = request.GET.get("q", "").strip()[:160]
    reason = request.GET.get("reason", "").strip()[:80]
    upload_id = request.GET.get("upload", "").strip()[:20]
    if query:
        normalized_query = normalize_arabic_text(query)
        normalized_number = normalize_number(query)
        queue = queue.filter(
            Q(document_number__icontains=normalized_query)
            | Q(suggested_name__icontains=normalized_query)
            | Q(normalized_text__icontains=normalized_query)
            | Q(supplier_name__icontains=normalized_query)
            | Q(supplier_invoice_reference__icontains=normalized_query)
            | Q(upload__original_filename__icontains=query)
            | Q(number_candidates__value__icontains=query)
            | Q(number_candidates__normalized_value__icontains=normalized_number)
            | Q(identifiers__normalized_value__icontains=normalized_number)
        ).distinct()
    reason_choices = sorted(
        value for value in Document.objects.filter(
            upload__owner=request.user, upload__deleted_at__isnull=True, is_deleted=False, review_required=True
        ).exclude(review_reason="").values_list("review_reason", flat=True).distinct()
    )
    if reason and reason in reason_choices:
        queue = queue.filter(review_reason=reason)
    else:
        reason = ""
    if upload_id.isdecimal():
        queue = queue.filter(upload_id=int(upload_id))
    else:
        upload_id = ""

    # Conflicts and duplicates are surfaced first because they can contaminate
    # the business index if ignored. No score here can automatically approve a file.
    from django.db.models import Case, IntegerField, Value, When
    queue = queue.annotate(
        review_priority=Case(
            When(review_reason__in=list(HIGH_PRIORITY_REASONS), then=Value(0)),
            When(review_reason="low_confidence_evidence", then=Value(1)),
            default=Value(2),
            output_field=IntegerField(),
        )
    ).order_by("review_priority", "upload__created_at", "upload_id", "ordinal")

    queue_total = queue.count()
    page_obj = Paginator(queue, 30).get_page(request.GET.get("page"))

    recent_documents = Document.objects.filter(
        upload__owner=request.user,
        upload__deleted_at__isnull=True,
        is_deleted=False,
        created_at__gte=since,
    )
    recent_counts = recent_documents.aggregate(
        total=Count("id"),
        pending=Count("id", filter=Q(review_required=True)),
        identified=Count("id", filter=Q(status=Document.Status.IDENTIFIED, review_required=False)),
        reviewed=Count("id", filter=Q(status=Document.Status.REVIEWED)),
    )
    manual_decisions = ReviewDecision.objects.filter(
        document__upload__owner=request.user,
        document__upload__deleted_at__isnull=True,
        created_at__gte=since,
        decision="manual_edit",
    )
    correction_count = manual_decisions.exclude(previous_number=F("approved_number")).count()
    manual_edit_count = manual_decisions.count()
    metrics = _performance_summary(request.user, since)
    sample_rows, sample_counts = _precision_sample_rows(request.user)
    sample_pending_count = len(sample_rows)

    upload_groups = list(
        queue.values("upload_id", "upload__original_filename")
        .annotate(pending_count=Count("id"))
        .order_by("-pending_count", "upload__original_filename")[:10]
    )

    return render(request, "review/center.html", {
        "tab": tab,
        "page_obj": page_obj,
        "queue_total": queue_total,
        "query": query,
        "reason_filter": reason,
        "reason_choices": [(value, REVIEW_REASON_LABELS.get(value, value)) for value in reason_choices],
        "upload_filter": upload_id,
        "upload_groups": upload_groups,
        "recent_counts": recent_counts,
        "correction_count": correction_count,
        "manual_edit_count": manual_edit_count,
        "correction_rate": (100.0 * correction_count / manual_edit_count) if manual_edit_count else None,
        "metrics": metrics,
        "sample_rows": sample_rows[:50],
        "sample_pending_count": sample_pending_count,
        "sample_counts": sample_counts,
        "reason_labels": REVIEW_REASON_LABELS,
        "now": now,
    })


@login_required
@require_POST
@transaction.atomic
def confirm_precision_sample(request, document_id: int):
    document = get_object_or_404(
        Document.objects.select_for_update().select_related("upload"),
        pk=document_id,
        upload__owner=request.user,
        upload__deleted_at__isnull=True,
        is_deleted=False,
    )
    if (
        document.review_required
        or document.status not in {Document.Status.IDENTIFIED, Document.Status.REVIEWED}
        or not document.document_number
    ):
        messages.error(request, "لم يعد هذا المستند ضمن نتائج التسمية التلقائية الصالحة للتدقيق.")
        return redirect(f"{reverse('review_center')}?tab=samples")

    sample_event = AuditEvent.objects.filter(
        action=SAMPLE_ACTION,
        entity_type="Document",
        entity_id=str(document.pk),
    ).order_by("-created_at").first()
    if sample_event is None:
        raise Http404("Precision audit sample not found")

    already_reviewed = ReviewDecision.objects.filter(
        document=document,
        decision="audit_ok",
        created_at__gt=sample_event.created_at,
    ).exists()
    if already_reviewed:
        messages.info(request, "سبق تسجيل مراجعة لهذه العينة.")
        return redirect(f"{reverse('review_center')}?tab=samples")

    note = request.POST.get("notes", "").strip()[:1000]
    ReviewDecision.objects.create(
        document=document,
        reviewer=request.user,
        previous_number=document.document_number,
        approved_number=document.document_number,
        decision="audit_ok",
        notes=note or "تم فحص المستند بصريًا وتأكيد صحة الرقم الأساسي.",
    )
    AuditEvent.objects.create(
        actor=request.user,
        action=SAMPLE_CONFIRMED_ACTION,
        entity_type="Document",
        entity_id=str(document.pk),
        metadata={
            "sample_batch": (sample_event.metadata or {}).get("sample_batch", ""),
            "confirmed_number": document.document_number,
        },
        ip_address=request.META.get("REMOTE_ADDR"),
    )
    messages.success(request, "تم تسجيل تأكيد العينة. ستُستخدم النتيجة لقياس دقة التسمية التلقائية على عينة مدققة.")
    return redirect(f"{reverse('review_center')}?tab=samples")
