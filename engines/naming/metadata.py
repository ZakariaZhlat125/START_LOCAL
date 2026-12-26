from __future__ import annotations

import re

from .normalization import normalize_arabic_text

_DATE = re.compile(
    r"(?:تاريخ\s*(?:الفاتوره|المستند|المردود)|invoice\s*date|document\s*date|return\s*date)\s*[:：\-]?\s*(\d{1,4}[/-]\d{1,2}[/-]\d{1,4})",
    re.IGNORECASE,
)
_SUPPLIER = re.compile(r"(?:اسم\s*المورد|supplier\s*name)\s*[:：\-]?\s*([^\n]{3,140})", re.IGNORECASE)
_SUPPLIER_REFERENCE = re.compile(r"(?:رقم\s*فاتوره\s*المورد|supplier\s*invoice\s*(?:no\.?|number))\s*[:：\-]?\s*([A-Z0-9][A-Z0-9./_-]{1,31})", re.IGNORECASE)


def _clean_field(value: str, limit: int = 140) -> str:
    value = re.sub(r"\s+", " ", value).strip(" :؛-–—|·")
    # Strip common following labels/columns from OCR's flattened table rows.
    value = re.split(
        r"\s+(?:رقم\s*فاتوره\s*المورد|رقم\s*المورد|رقم\s*العميل|"
        r"الرقم\s*(?:الضريبي|الموحد)|رقم\s*الحساب|العمل(?:ة|ه)|التاريخ|"
        r"invoice\s*date|supplier\s*invoice|supplier\s*no|tax\s*no)",
        value,
        maxsplit=1,
        flags=re.IGNORECASE,
    )[0]
    return value[:limit].strip()


def extract_document_metadata(text: str | None) -> dict[str, str]:
    normalized = normalize_arabic_text(text)
    date_match = _DATE.search(normalized)
    supplier_match = _SUPPLIER.search(normalized)
    reference_match = _SUPPLIER_REFERENCE.search(normalized)
    return {
        "document_date_text": date_match.group(1) if date_match else "",
        "supplier_name": _clean_field(supplier_match.group(1)) if supplier_match else "",
        "supplier_invoice_reference": reference_match.group(1) if reference_match else "",
    }
