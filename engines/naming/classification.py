from __future__ import annotations

import re
from dataclasses import dataclass

from .normalization import normalize_arabic_text


@dataclass(frozen=True)
class DocumentType:
    code: str
    label_ar: str
    confidence: float
    matched_signals: tuple[str, ...]


_RULES: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("purchase_return", "مردود مشتريات", (
        "فواتير مردود المشتريات", "purchase returns invoices", "purchase return invoice",
        "رقم المردود", "نوع المردود",
    )),
    ("journal_entry", "قيد يومية", (
        "قيد يوميه", "القيود اليوميه", "daily journal", "journal entry", "journal voucher", "رقم القيد",
    )),
    ("tax_invoice", "فاتورة ضريبية", (
        "فاتوره ضريبيه", "tax invoice", "invoice serial", "تسلسل الفاتوره",
        "رقم الفاتوره الضريبيه", "رقم فاتوره ضريبيه", "tax invoice number",
    )),
    ("purchase_invoice", "فاتورة مشتريات", (
        "فاتوره المشتريات", "فاتوره مشتريات", "فاتوره المشتريات المحليه", "local purchase invoice",
        "purchase invoice", "فواتير المشتريات",
    )),
    ("sales_invoice", "فاتورة مبيعات", (
        "فاتوره مبيعات", "sales invoice", "فاتوره بيع",
    )),
)

# These phrases are intentionally matched as whole semantic labels. A supplier
# invoice reference must not make a page look like a purchase invoice.
_SUPPLIER_INVOICE_REF = re.compile(
    r"(?:رقم\s*فاتور(?:ه|ة)\s*المورد|فاتور(?:ه|ة)\s*المورد\s*(?:رقم|no|number)|"
    r"supplier\s*invoice\s*(?:reference|ref|number|no)|vendor\s*invoice\s*(?:reference|ref|number|no))",
    re.IGNORECASE,
)
_GENERIC_INVOICE_LABEL = re.compile(
    r"(?:رقم\s*(?:الفاتوره|الفاتورة)(?!\s*(?:الضريبيه|ضريبيه))|"
    r"فاتور(?:ه|ة)\s*رقم|invoice\s*(?:number|no\.?|#))",
    re.IGNORECASE,
)
_DOCUMENT_LABEL = re.compile(r"(?:رقم\s*(?:المستند|الوثيقه|الوثيقة)|document\s*(?:number|no\.?|#))", re.IGNORECASE)


def classify_document_type(text: str | None) -> DocumentType:
    """Classify a page using document headings first, then explicit field labels.

    The archive has three broad families (invoice papers, journal entries and
    general documents), with purchase/return/sales/tax invoice subtypes. A bare
    "invoice number" label is classified as generic invoice; a VAT number label
    remains secondary and never drives the type.
    """
    normalized = normalize_arabic_text(text).casefold()

    scored: list[tuple[int, str, str, tuple[str, ...]]] = []
    for code, label, terms in _RULES:
        matches = tuple(term for term in terms if normalize_arabic_text(term).casefold() in normalized)
        if matches:
            score = sum(4 if len(term) > 12 else 3 for term in matches)
            scored.append((score, code, label, matches))

    if scored:
        scored.sort(reverse=True)
        best = scored[0]
        # A strong title wins over incidental reference labels. A close tie
        # between distinct document types is unresolved, not guessed.
        if len(scored) > 1 and scored[1][0] == best[0] and scored[1][1] != best[1]:
            return DocumentType("unknown", "مستند غير مصنف", 0.0, tuple(sorted(set(best[3] + scored[1][3]))))
        return DocumentType(best[1], best[2], min(0.99, 0.68 + 0.08 * len(best[3])), best[3])

    generic_match = _GENERIC_INVOICE_LABEL.search(normalized)
    generic_is_supplier_reference = bool(
        generic_match
        and any(
            ref.start() <= generic_match.start() and ref.end() >= generic_match.end()
            for ref in _SUPPLIER_INVOICE_REF.finditer(normalized)
        )
    )
    has_standalone_invoice_label = bool(generic_match and not generic_is_supplier_reference)

    # A supplier name + independent invoice-number field denotes local
    # purchases. Supplier invoice references later in the page do not suppress
    # this real primary field.
    if "اسم المورد" in normalized and has_standalone_invoice_label:
        return DocumentType("purchase_invoice", "فاتورة مشتريات", 0.78, ("اسم المورد", "رقم الفاتورة"))

    if has_standalone_invoice_label:
        return DocumentType("invoice", "فاتورة", 0.78, ("generic_invoice_number_label",))

    if _DOCUMENT_LABEL.search(normalized):
        return DocumentType("document", "مستند", 0.78, ("document_number_label",))

    return DocumentType("unknown", "مستند غير مصنف", 0.0, ())
