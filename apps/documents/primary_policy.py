from __future__ import annotations

from engines.naming.normalization import normalize_number
from engines.naming.extraction import exclude_vat_candidates, looks_like_vat_registration


PRIMARY_FIELD_ORDER = {
    "purchase_return": ("return_number",),
    "journal_entry": ("journal_number",),
    "tax_invoice": ("tax_invoice_number", "purchase_invoice_number", "invoice_serial", "sales_invoice_number", "invoice_number"),
    "sales_invoice": ("sales_invoice_number", "tax_invoice_number", "invoice_serial", "invoice_number"),
    "purchase_invoice": ("purchase_invoice_number", "invoice_number", "invoice_serial"),
    "invoice": ("tax_invoice_number", "invoice_serial", "invoice_number", "sales_invoice_number", "purchase_invoice_number"),
    "document": ("document_number",),
    "unknown": ("journal_number", "return_number", "tax_invoice_number", "invoice_serial", "invoice_number", "sales_invoice_number", "purchase_invoice_number", "document_number"),
}

PRIMARY_FIELD_BY_TYPE = {
    "purchase_return": "return_number",
    "journal_entry": "journal_number",
    "tax_invoice": "tax_invoice_number",
    "sales_invoice": "sales_invoice_number",
    "purchase_invoice": "purchase_invoice_number",
    "invoice": "invoice_number",
    "document": "document_number",
    "unknown": "document_number",
}

_SOURCE_ORDER = {"pdf_text": 0, "tesseract": 1, "manual": 0, "barcode": 3, "legacy": 4}


def choose_primary_candidate(candidates, target_value: str, document_type: str):
    """Return one best matching field for an already-decided identifier value."""
    normalized_target = normalize_number(target_value)
    if not normalized_target or looks_like_vat_registration(normalized_target):
        return None
    candidates = exclude_vat_candidates(candidates)
    allowed_order = PRIMARY_FIELD_ORDER.get(document_type, PRIMARY_FIELD_ORDER["unknown"])
    field_rank = {key: index for index, key in enumerate(allowed_order)}
    matching = []
    for item in candidates:
        key = item.get("field_key") or ""
        value = item.get("value") or item.get("normalized_value") or ""
        if key not in field_rank or normalize_number(value) != normalized_target:
            continue
        try:
            priority = int(item.get("priority") or 0)
        except (TypeError, ValueError):
            priority = 0
        try:
            confidence = float(item.get("confidence")) if item.get("confidence") is not None else -1.0
        except (TypeError, ValueError):
            confidence = -1.0
        source = str(item.get("source") or "")
        try:
            candidate_id = int(item.get("candidate_id")) if item.get("candidate_id") is not None else 0
        except (TypeError, ValueError):
            candidate_id = 0
        matching.append(((-priority, field_rank[key], _SOURCE_ORDER.get(source, 9), -confidence, candidate_id, key), item))
    if not matching:
        return None
    matching.sort(key=lambda pair: pair[0])
    return matching[0][1]
