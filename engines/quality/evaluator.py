from __future__ import annotations

from collections import Counter, defaultdict
from decimal import Decimal
import logging
import re

from django.conf import settings
from django.db import transaction

from apps.documents.models import Document
from apps.quality.models import DocumentQualityReport
from engines.naming.decision import CandidateEvidence, decide_document_number
from engines.naming.extraction import select_primary_candidates
from engines.quality.rules import (
    find_overlapping_ranges,
    is_saudi_vat_number,
    normalize_arabic_text,
    parse_document_date,
    validate_page_range,
)

logger = logging.getLogger(__name__)
ENGINE_VERSION = "1.0"


def _finding(area: str, code: str, severity: str, title: str, detail: str, **extra) -> dict:
    item = {
        "area": area,
        "code": code,
        "severity": severity,
        "title": title,
        "detail": detail,
    }
    if extra:
        item.update(extra)
    return item


def _candidate_payload(candidate) -> dict:
    run = candidate.ocr_run
    if candidate.source == "pdf_text":
        run_key = "pdf_text"
    elif run is not None:
        run_key = f"tesseract:{run.dpi}:{run.psm}:{run.preprocessing_profile or 'default'}"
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


def _dpi_from_run_key(run_key: str) -> int | None:
    parts = run_key.split(":")
    candidate = parts[1] if len(parts) > 1 and parts[0] == "tesseract" else parts[0]
    return int(candidate) if candidate.isdigit() else None


def _ocr_assessment(document: Document) -> tuple[str, dict, list[dict]]:
    rows = list(document.number_candidates.all())
    payloads = [_candidate_payload(row) for row in rows]
    primary = select_primary_candidates(payloads, document.document_type)
    findings: list[dict] = []

    if not primary:
        status = DocumentQualityReport.OCRStatus.UNAVAILABLE
        reason = "no_labelled_number" if not payloads else "no_primary_field_for_type"
        findings.append(_finding(
            "ocr", "ocr_number_unavailable", "review",
            "لم يتم استخراج رقم رئيسي واضح",
            "لم يجد المحرك رقمًا مرتبطًا بحقل أساسي مناسب لنوع المستند. لا يتم تخمين رقم من النص الحر.",
            reason=reason,
        ))
        return status, {
            "candidate_count": len(rows), "primary_candidate_count": 0,
            "candidate_values": [], "agreement_count": 0, "distinct_dpi_count": 0,
            "decision_reason": reason, "selected_value": "", "best_confidence": None,
        }, findings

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
    dpis_by_value: dict[str, set[int]] = defaultdict(set)
    runs_by_value: dict[str, set[str]] = defaultdict(set)
    for item in primary:
        if item["source"] != "tesseract" or ":label_focus" in item["run_key"]:
            continue
        dpi = _dpi_from_run_key(item["run_key"])
        if dpi is not None:
            dpis_by_value[item["value"]].add(dpi)
            runs_by_value[item["value"]].add(item["run_key"])
    confidences = [float(item["confidence"]) for item in primary if item["confidence"] is not None]
    best_confidence = max(confidences) if confidences else None

    decision = decide_document_number(
        evidence,
        minimum_ocr_runs=max(2, int(getattr(settings, "OCR_AUTO_APPROVAL_MIN_RUNS", 2))),
        minimum_confidence=float(getattr(settings, "OCR_MIN_WORD_CONFIDENCE", 80)),
        support_confidence=float(getattr(settings, "OCR_MIN_SUPPORT_CONFIDENCE", 40)),
        minimum_distinct_dpis=min(2, max(1, len(getattr(settings, "OCR_DPI_STEPS", [120, 170])))),
    )

    selected_values = sorted({item["value"] for item in primary})
    selected_dpi_count = (
        len(dpis_by_value.get(decision.value, set())) if decision.accepted
        else max((len(value) for value in dpis_by_value.values()), default=0)
    )
    selected_run_count = (
        len(runs_by_value.get(decision.value, set())) if decision.accepted
        else max((len(value) for value in runs_by_value.values()), default=0)
    )
    if decision.reason == "conflicting_candidates":
        status = DocumentQualityReport.OCRStatus.REVIEW
        findings.append(_finding(
            "ocr", "strong_identifier_conflict", "review",
            "تعارض بين قراءات أرقام رئيسية",
            "توجد قيم متنافسة مدعومة بدرجة ثقة تستوجب المراجعة. لم يختر النظام رقمًا بالأغلبية.",
            values=selected_values,
        ))
    elif decision.accepted and (
        document.document_number == decision.value
        or document.review_reason == "duplicate_number_in_upload"
    ):
        status = DocumentQualityReport.OCRStatus.VERIFIED
    elif document.status == Document.Status.REVIEWED and document.document_number:
        status = DocumentQualityReport.OCRStatus.WARNING
        findings.append(_finding(
            "ocr", "human_review_recorded", "info",
            "تم تسجيل اعتماد بشري",
            "الاسم الحالي اعتمده مراجع بشري؛ لا تزال قراءات OCR وحدها غير كافية لإثباته بصورة مستقلة.",
            selected_value=document.document_number,
        ))
    elif decision.reason in {"no_labelled_number", "no_primary_field_for_type"}:
        status = DocumentQualityReport.OCRStatus.UNAVAILABLE
        findings.append(_finding(
            "ocr", "ocr_number_unavailable", "review",
            "لا يوجد رقم رئيسي مناسب لنوع المستند",
            "لم يتم العثور على مرشح في حقل رقم المستند المتوقع لهذا النوع.",
            reason=decision.reason,
        ))
    else:
        status = DocumentQualityReport.OCRStatus.WARNING
        code = "ocr_low_confidence" if decision.reason == "low_confidence_evidence" else "ocr_support_insufficient"
        title = "ثقة القراءة منخفضة" if code == "ocr_low_confidence" else "الأدلة المستقلة غير كافية"
        detail = (
            "أفضل قراءة لا تحقق حد الثقة القوي المعتمد."
            if code == "ocr_low_confidence"
            else "لم تتوفر قراءات مستقلة كافية عبر مستويات DPI مختلفة لتأكيد الرقم."
        )
        findings.append(_finding("ocr", code, "warning", title, detail, reason=decision.reason))

    if decision.accepted and document.document_number and document.document_number != decision.value:
        findings.append(_finding(
            "ocr", "stored_number_differs_from_ocr", "warning",
            "الاسم المحفوظ يختلف عن نتيجة OCR",
            "الرقم المحفوظ لا يطابق الرقم الذي أكدته أدلة OCR. لم يتم تغيير الاسم تلقائيًا.",
            stored_value=document.document_number, ocr_value=decision.value,
        ))

    return status, {
        "candidate_count": len(rows),
        "primary_candidate_count": len(primary),
        "candidate_values": selected_values,
        "agreement_count": int(decision.agreement_count),
        "distinct_dpi_count": selected_dpi_count,
        "full_page_run_count": selected_run_count,
        "decision_reason": decision.reason,
        "selected_value": decision.value if decision.accepted else "",
        "best_confidence": round(best_confidence, 2) if best_confidence is not None else None,
    }, findings


def _inspect_pdf_page_count(document: Document) -> tuple[int | None, str]:
    if not document.output_file:
        return None, "output_pdf_missing"
    try:
        storage = document.output_file.storage
        if not storage.exists(document.output_file.name):
            return None, "output_pdf_missing"
        try:
            path = document.output_file.path
        except (AttributeError, NotImplementedError):
            path = None
        try:
            import pymupdf as fitz
        except ImportError:
            import fitz  # type: ignore
        if path:
            with fitz.open(path) as pdf:
                return int(pdf.page_count), ""
        with document.output_file.open("rb") as stream:
            data = stream.read()
        with fitz.open(stream=data, filetype="pdf") as pdf:
            return int(pdf.page_count), ""
    except Exception as exc:
        return None, f"output_pdf_unreadable:{type(exc).__name__}"


def _integrity_assessment(document: Document, overlap_ids: list[int], verify_pdf: bool) -> tuple[str, int | None, int, list[dict], dict]:
    findings: list[dict] = []
    expected_pages = int(document.page_count)
    actual_pages = None
    checks = {}
    range_ok, range_reason = validate_page_range(
        int(document.start_page), int(document.end_page), int(document.upload.total_pages or 0)
    )
    checks["source_page_range_valid"] = range_ok
    if not range_ok:
        findings.append(_finding(
            "integrity", range_reason, "critical", "نطاق صفحات المصدر غير صالح",
            "بداية المستند ونهايته لا تتفقان مع حدود الملف الأصلي.",
            start_page=document.start_page, end_page=document.end_page,
            upload_total_pages=document.upload.total_pages,
        ))

    if overlap_ids:
        findings.append(_finding(
            "integrity", "overlapping_source_pages", "critical",
            "تداخل صفحات بين مستندات ناتجة",
            "يوجد مستند آخر يشترك مع هذا المستند في صفحة مصدر واحدة أو أكثر.",
            other_document_ids=overlap_ids,
        ))
        checks["source_pages_overlap"] = True
    else:
        checks["source_pages_overlap"] = False

    if not document.output_file:
        checks["output_pdf_exists"] = False
        findings.append(_finding(
            "integrity", "output_pdf_missing", "critical", "ملف PDF الناتج غير موجود",
            "سجل المستند لا يحتوي على ملف PDF مستقل محفوظ.",
        ))
    else:
        try:
            exists = document.output_file.storage.exists(document.output_file.name)
            checks["output_pdf_exists"] = bool(exists)
        except Exception as exc:
            exists = False
            checks["output_pdf_exists"] = None
            findings.append(_finding(
                "integrity", "output_storage_check_failed", "warning",
                "تعذر فحص وجود ملف PDF في التخزين",
                "لم يتمكن النظام من تأكيد وجود الملف بسبب خطأ وصول إلى التخزين.",
                error=type(exc).__name__,
            ))
        if checks["output_pdf_exists"] is False:
            findings.append(_finding(
                "integrity", "output_pdf_missing", "critical", "ملف PDF الناتج غير موجود",
                "المسار المسجل لملف المستند لا يشير إلى ملف موجود في التخزين.",
            ))
        elif exists and verify_pdf:
            actual_pages, error = _inspect_pdf_page_count(document)
            checks["output_pdf_readable"] = not bool(error)
            checks["actual_pdf_pages"] = actual_pages
            if error:
                critical = error == "output_pdf_missing"
                findings.append(_finding(
                    "integrity", "output_pdf_unreadable", "critical",
                    "تعذر فتح ملف PDF الناتج",
                    "لم يتمكن فاحص الجودة من قراءة بيانات PDF؛ لم يتم تعديل الملف.",
                    error=error,
                ))
            elif actual_pages != expected_pages:
                findings.append(_finding(
                    "integrity", "pdf_page_count_mismatch", "critical",
                    "عدد صفحات PDF لا يطابق نطاق المصدر",
                    "عدد صفحات الملف الناتج يختلف عن عدد صفحات المصدر المخصص لهذا المستند.",
                    expected_pages=expected_pages, actual_pages=actual_pages,
                ))
        elif exists:
            checks["output_pdf_readable"] = None
            findings.append(_finding(
                "integrity", "pdf_deep_check_skipped", "warning",
                "فحص عدد صفحات PDF لم يُنفذ",
                "تم تجاوز الفحص العميق بناءً على خيار التشغيل.",
            ))

    try:
        source_exists = bool(document.upload.source_file and document.upload.source_file.storage.exists(document.upload.source_file.name))
        checks["source_pdf_exists"] = source_exists
        if not source_exists:
            findings.append(_finding(
                "integrity", "source_pdf_missing", "warning",
                "الملف الأصلي غير متاح في التخزين",
                "تعذر تأكيد وجود ملف الرفع الأصلي في موقع التخزين.",
            ))
    except Exception as exc:
        checks["source_pdf_exists"] = None
        findings.append(_finding(
            "integrity", "source_storage_check_failed", "warning",
            "تعذر فحص الملف الأصلي في التخزين",
            "لم يتمكن النظام من تأكيد وجود الملف الأصلي بسبب خطأ وصول إلى التخزين.",
            error=type(exc).__name__,
        ))

    critical_codes = {
        "source_start_before_first_page", "source_page_range_reversed",
        "source_end_after_last_page", "source_page_total_unavailable",
    }
    if any(item["code"] in critical_codes or item["severity"] == "critical" for item in findings):
        status = DocumentQualityReport.IntegrityStatus.FAILED
    elif any(item["severity"] == "warning" for item in findings):
        status = DocumentQualityReport.IntegrityStatus.WARNING
    else:
        status = DocumentQualityReport.IntegrityStatus.VERIFIED
    return status, actual_pages, expected_pages, findings, checks


def _business_assessment(document: Document, duplicate_number: bool, duplicate_supplier_reference: bool) -> tuple[str, list[dict], dict]:
    findings: list[dict] = []
    checks = {"external_accounting_source_connected": False}
    has_warning = False

    if duplicate_number:
        has_warning = True
        findings.append(_finding(
            "business", "duplicate_document_number", "warning",
            "رقم المستند مكرر داخل الملف المرفوع",
            "يوجد مستند آخر من النوع نفسه يحمل رقم المستند ذاته. يلزم التأكد مما إذا كان تكرارًا مشروعًا أو نسخة مكررة.",
        ))
    if duplicate_supplier_reference:
        has_warning = True
        findings.append(_finding(
            "business", "duplicate_supplier_reference", "warning",
            "مرجع فاتورة المورد مكرر للمورد نفسه",
            "تكرر مرجع فاتورة المورد مع اسم المورد نفسه داخل الرفع. هذا تنبيه للمراجعة وليس حكمًا بأن الفاتورة خاطئة.",
        ))

    date_text = (document.document_date_text or "").strip()
    if date_text and parse_document_date(date_text) is None:
        has_warning = True
        findings.append(_finding(
            "business", "invalid_document_date", "warning",
            "صيغة تاريخ المستند غير قابلة للتحقق",
            "النص المستخرج كتاريخ لا يطابق تنسيق تاريخ رقمي صالح. لا يتم تصحيح التاريخ تلقائيًا.",
            date_text=date_text,
        ))
    if document.document_number and is_saudi_vat_number(document.document_number):
        has_warning = True
        findings.append(_finding(
            "business", "document_number_looks_like_vat", "warning",
            "رقم المستند يشبه رقم تسجيل ضريبة القيمة المضافة",
            "الرقم المحفوظ يطابق شكل رقم ضريبي سعودي؛ تحقق من الحقل الأصلي قبل اعتماده.",
        ))

    findings.append(_finding(
        "business", "external_ledger_not_connected", "info",
        "التحقق المحاسبي الخارجي غير متاح",
        "لم يتم ربط SmartArchive حاليًا بنظام ERP أو سجل محاسبي مرجعي؛ لذلك لا يدّعي هذا التقرير التحقق من صحة المعاملة أو مبالغها.",
    ))
    status = (
        DocumentQualityReport.BusinessStatus.WARNING
        if has_warning else DocumentQualityReport.BusinessStatus.NOT_VERIFIED
    )
    return status, findings, checks


def evaluate_upload(upload, *, persist: bool = True, verify_pdf: bool | None = None) -> dict:
    """Evaluate all split documents in an upload; optionally persist reports."""
    if verify_pdf is None:
        verify_pdf = bool(getattr(settings, "QUALITY_VERIFY_PDF_PAGE_COUNT", True))
    documents = list(
        upload.documents.filter(is_deleted=False).select_related("upload")
        .prefetch_related("number_candidates__ocr_run")
        .order_by("ordinal")
    )
    overlaps = find_overlapping_ranges(documents)
    ocr_assessments = {doc.pk: _ocr_assessment(doc) for doc in documents}
    proposed_numbers: dict[tuple[str, str], list[int]] = defaultdict(list)
    for doc in documents:
        proposed = doc.document_number or ocr_assessments[doc.pk][1].get("selected_value", "")
        normalized = re.sub(r"\s+", "", proposed or "").upper()
        if normalized:
            proposed_numbers[(doc.document_type, normalized)].append(doc.pk)
    duplicate_numbers = {key for key, ids in proposed_numbers.items() if len(ids) > 1}

    supplier_refs: dict[tuple[str, str, str], list[int]] = defaultdict(list)
    for item in documents:
        supplier = normalize_arabic_text(item.supplier_name).casefold().strip()
        reference = re.sub(r"\s+", "", item.supplier_invoice_reference or "").casefold()
        if supplier and reference:
            supplier_refs[(item.document_type, supplier, reference)].append(item.pk)
    duplicate_refs = {key for key, ids in supplier_refs.items() if len(ids) > 1}

    counts = Counter()
    report_rows = []
    for document in documents:
        ocr_status, ocr_metrics, ocr_findings = ocr_assessments[document.pk]
        integrity_status, actual_pages, expected_pages, integrity_findings, integrity_checks = _integrity_assessment(
            document, overlaps.get(document.pk, []), verify_pdf
        )
        business_number = document.document_number or ocr_metrics.get("selected_value", "")
        normalized_number = re.sub(r"\s+", "", business_number or "").upper()
        duplicate_number = bool(
            normalized_number and (document.document_type, normalized_number) in duplicate_numbers
        )
        supplier = normalize_arabic_text(document.supplier_name).casefold().strip()
        reference = re.sub(r"\s+", "", document.supplier_invoice_reference or "").casefold()
        duplicate_supplier_reference = bool(supplier and reference and (document.document_type, supplier, reference) in duplicate_refs)
        business_status, business_findings, business_checks = _business_assessment(
            document, duplicate_number, duplicate_supplier_reference
        )

        findings = [*ocr_findings, *integrity_findings, *business_findings]
        if document.has_manual_pdf_revision or document.review_reason == "manual_pdf_pages_changed":
            ocr_status = DocumentQualityReport.OCRStatus.WARNING
            findings.append(_finding("ocr", "manual_pdf_pages_changed", "warning",
                "تم تعديل صفحات PDF يدوياً",
                "قراءات OCR السابقة لا تثبت نتيجة النسخة المعدلة. تحقق من البيانات بصرياً."))
        if integrity_status == DocumentQualityReport.IntegrityStatus.FAILED:
            overall = DocumentQualityReport.OverallStatus.FAILED
        elif ocr_status in {
            DocumentQualityReport.OCRStatus.REVIEW,
            DocumentQualityReport.OCRStatus.UNAVAILABLE,
        }:
            overall = DocumentQualityReport.OverallStatus.REVIEW
        elif (
            ocr_status != DocumentQualityReport.OCRStatus.VERIFIED
            or integrity_status != DocumentQualityReport.IntegrityStatus.VERIFIED
            or business_status == DocumentQualityReport.BusinessStatus.WARNING
        ):
            overall = DocumentQualityReport.OverallStatus.WARNING
        else:
            overall = DocumentQualityReport.OverallStatus.VERIFIED

        primary_rows = list(document.number_candidates.all())
        primary_payloads = select_primary_candidates([_candidate_payload(row) for row in primary_rows], document.document_type)
        confidence_values = [float(item["confidence"]) for item in primary_payloads if item["confidence"] is not None]
        confidence = max(confidence_values) if confidence_values else None
        agreement_count = int(ocr_metrics.get("agreement_count", 0))
        dpi_count = int(ocr_metrics.get("distinct_dpi_count", 0))
        if document.has_manual_pdf_revision or document.review_reason == "manual_pdf_pages_changed":
            confidence = None
            agreement_count = 0
            dpi_count = 0
            ocr_metrics = dict(ocr_metrics, manual_pdf_pages_changed=True, historical_evidence_only=True)
        metrics = {
            "ocr": ocr_metrics,
            "integrity": {
                **integrity_checks,
                "expected_pdf_pages": expected_pages,
                "actual_pdf_pages": actual_pages,
                "overlapping_document_ids": overlaps.get(document.pk, []),
            },
            "business": business_checks,
        }
        values = {
            "overall_status": overall,
            "ocr_status": ocr_status,
            "integrity_status": integrity_status,
            "business_status": business_status,
            "ocr_confidence": Decimal(str(round(confidence, 2))) if confidence is not None else None,
            "agreement_count": agreement_count,
            "distinct_dpi_count": dpi_count,
            "expected_pdf_pages": expected_pages,
            "actual_pdf_pages": actual_pages,
            "findings": findings,
            "metrics": metrics,
            "engine_version": ENGINE_VERSION,
        }
        counts[overall] += 1
        counts[f"ocr_{ocr_status}"] += 1
        counts[f"integrity_{integrity_status}"] += 1
        counts[f"business_{business_status}"] += 1
        report_rows.append({"document_id": document.pk, "ordinal": document.ordinal, **values})

        if persist:
            DocumentQualityReport.objects.update_or_create(document=document, defaults=values)

    return {
        "upload_id": upload.pk,
        "documents_evaluated": len(documents),
        "persisted": bool(persist),
        "verify_pdf_page_count": bool(verify_pdf),
        "counts": dict(counts),
        "documents": report_rows,
    }
