from __future__ import annotations

import re
from dataclasses import dataclass

from .normalization import normalize_arabic_text, normalize_number


@dataclass(frozen=True)
class LabelDefinition:
    field_key: str
    pattern: re.Pattern[str]
    priority: int
    label_kind: str = "primary"


def _label(field_key: str, pattern: str, priority: int, label_kind: str = "primary") -> LabelDefinition:
    return LabelDefinition(field_key, re.compile(pattern, re.IGNORECASE), priority, label_kind)


# A VAT registration ID is never an automatic document-name candidate.
_VAT_LABEL_PATTERN = (
    r"(?:الرقم\s*(?:الضريبي|الموحد)|رقم\s*(?:التسجيل\s*)?الضريبي|"
    r"رقم\s*ضريبي|رقم\s*ضريبه\s*القيمه\s*المضافه|"
    r"\btax\s*(?:registration\s*(?:number|no\.?|id|#)|number|no\.?|code|id)\b|"
    r"\bvat\s*(?:registration\s*)?(?:number|no\.?|code|id|#)|\bTRN\b)"
)
_VAT_LABEL = re.compile(_VAT_LABEL_PATTERN, re.IGNORECASE)
VAT_FIELD_KEYS = frozenset({
    "tax_registration_number", "vat_number", "vat_id", "tax_number",
    "tax_code", "tax_id", "vat_registration_number", "trn",
    "supplier_vat", "customer_vat", "supplier_tax_registration_number",
    "customer_tax_registration_number",
})


def looks_like_vat_registration(value: str | None) -> bool:
    """Conservative Saudi VAT-shaped number: review rather than auto-name."""
    normalized = normalize_number(value or "")
    if not re.fullmatch(r"[0-9 -]+", normalized):
        return False
    digits = re.sub(r"[^0-9]", "", normalized)
    return len(digits) == 15 and digits.startswith("3") and digits.endswith("3")


def is_vat_label(label: str | None) -> bool:
    text = normalize_arabic_text(label or "").strip(" :;#./|")
    return bool(_VAT_LABEL.fullmatch(text))


def is_vat_field(field_key: str | None) -> bool:
    return (field_key or "").casefold() in VAT_FIELD_KEYS


def candidate_value(item: dict) -> str:
    return normalize_number(str(item.get("normalized_value") or item.get("value") or ""))


def exclude_vat_candidates(candidates) -> list[dict]:
    """Remove VAT from every primary alias, including mistaken OCR field labels.

    Explicit tax registration evidence in any OCR run quarantines the identical
    value in all runs of this document, even when another run mislabels the field.
    A VAT-shaped numeric token is independently barred from automatic naming.
    """
    candidates = list(candidates)
    tax_values = {
        candidate_value(item) for item in candidates
        if is_vat_field(item.get("field_key")) or is_vat_label(item.get("label"))
    }
    tax_values.discard("")
    return [
        item for item in candidates
        if not is_vat_field(item.get("field_key"))
        and not is_vat_label(item.get("label"))
        and candidate_value(item) not in tax_values
        and not looks_like_vat_registration(candidate_value(item))
    ]


# Primary identifiers. Keep similarly worded business fields separate:
# - invoice_number: ordinary invoice number
# - tax_invoice_number / invoice_serial: tax invoice serial/number
# - journal_number: accounting entry number
# - document_number: generic document number
# - return_number: purchase-return number
_LABELS: tuple[LabelDefinition, ...] = (
    _label("return_number", r"(?:رقم\s*(?:المردود|مردود\s*المشتريات)|المردود\s*رقم|return\s*(?:invoice\s*)?(?:number|no\.?|#))", 125),
    _label("journal_number", r"(?:رقم\s*(?:القيد|قيد(?:\s*(?:اليوميه|اليومية))?)|القيد\s*رقم|journal\s*(?:entry\s*)?(?:number|no\.?|#)|voucher\s*(?:number|no\.?|#))", 120),
    _label("sales_invoice_number", r"(?:رقم\s*(?:فاتوره|الفاتوره|الفاتورة)\s*(?:المبيعات|مبيعات)|sales\s*invoice\s*(?:number|no\.?|#))", 116),
    _label("purchase_invoice_number", r"(?:رقم\s*(?:فاتوره|الفاتوره|الفاتورة)\s*(?:المشتريات|مشتريات)|purchase\s*invoice\s*(?:number|no\.?|#))", 116),
    _label(
        "tax_invoice_number",
        r"(?:رقم\s*(?:فاتوره|الفاتوره|الفاتورة)\s*(?:الضريبيه|ضريبيه)|tax\s*invoice\s*(?:number|no\.?|#)|invoice\s*tax\s*(?:number|no\.?|#))",
        115,
    ),
    _label(
        "invoice_serial",
        r"(?:تسلسل\s*(?:الفاتوره|الفاتورة|الفقوره|الفتوره)|الرقم\s*التسلسلي\s*(?:للفاتوره|للفاتورة)|"
        r"(?:\b[est])?invoice\s*serial|imvoice\s*serial|invoce\s*serial|serial\s*(?:of\s*)?invoice)",
        114,
    ),
    _label(
        "invoice_number",
        r"(?:رقم\s*(?:الفاتوره|الفاتورة)(?!\s*(?:الضريبيه|ضريبيه))|"
        r"فاتوره\s*رقم|الفاتورة\s*رقم|invoice\s*(?:number|no\.?|#)|inv\s*\.?\s*(?:number|no\.?|#))",
        105,
    ),
    _label("document_number", r"(?:رقم\s*(?:المستند|الوثيقه|الوثيقة)|المستند\s*رقم|document\s*(?:number|no\.?|#)|doc\s*(?:number|no\.?|#))", 95),
    _label("receipt_number", r"(?:رقم\s*(?:الاشعار|الإشعار)|receipt\s*(?:number|no\.?|#))", 85),
)

# Secondary accounting references. They are stored and searchable but never
# promoted to the main document name unless the reviewer explicitly selects one.
_SECONDARY_LABELS: tuple[LabelDefinition, ...] = (
    _label("purchase_order_number", r"(?:رقم\s*(?:امر|أمر)\s*(?:الشراء|شراء)|purchase\s*order\s*(?:number|no\.?|#)|\bPO\s*(?:no\.?|number|#))", 92, "secondary"),
    _label("account_number", r"(?:رقم\s*الحساب|account\s*(?:number|no\.?|#))", 88, "secondary"),
    _label("customer_account_number", r"(?:رقم\s*حساب\s*العميل|customer\s*account\s*(?:number|no\.?|#)|customer\s*(?:number|no\.?|#))", 88, "secondary"),
    _label("supplier_account_number", r"(?:رقم\s*حساب\s*المورد|supplier\s*account\s*(?:number|no\.?|#)|vendor\s*(?:number|no\.?|#))", 88, "secondary"),
    _label("tax_registration_number", _VAT_LABEL_PATTERN, 86, "secondary"),
    _label("voucher_number", r"(?:رقم\s*السند|voucher\s*(?:number|no\.?|#))", 84, "secondary"),
    _label("credit_note_number", r"(?:رقم\s*اشعار\s*دائن|رقم\s*إشعار\s*دائن|credit\s*note\s*(?:number|no\.?|#))", 84, "secondary"),
    _label("debit_note_number", r"(?:رقم\s*اشعار\s*مدين|رقم\s*إشعار\s*مدين|debit\s*note\s*(?:number|no\.?|#))", 84, "secondary"),
    _label("delivery_note_number", r"(?:رقم\s*اذن\s*التسليم|رقم\s*إذن\s*التسليم|delivery\s*note\s*(?:number|no\.?|#))", 82, "secondary"),
    _label("payment_reference", r"(?:مرجع\s*الدفع|رقم\s*مرجع\s*الدفع|payment\s*reference|transaction\s*(?:reference|id))", 80, "secondary"),
)

# Non-primary identifier labels. These phrases form hard boundaries when
# extracting a nearby primary number; otherwise a later supplier reference can
# be mistaken for the missing invoice number.
_REFERENCE_LABELS = re.compile(
    r"(?:"
    r"رقم\s*(?:فاتوره\s*المورد|فاتورة\s*المورد|المورد|العميل|الموظف|الحساب|التلفون|الهاتف|السجل\s*التجاري)|"
    r"(?:فاتوره|فاتورة)\s*المورد\s*(?:رقم|no\.?|number)|"
    r"مرجع\s*(?:فاتوره|فاتورة)\s*المورد|"
    r"الرقم\s*(?:الضريبي|الموحد)|"
    r"tax\s*(?:no\.?|number|code)|vat\s*(?:no\.?|number)|"
    r"supplier\s*(?:invoice\s*)?(?:reference|ref|no\.?|number)|"
    r"vendor\s*(?:invoice\s*)?(?:reference|ref|no\.?|number)|"
    r"customer\s*(?:no\.?|number)|account\s*(?:no\.?|number)|"
    r"cust(?:omer)?\s*\.?\s*cr\s*\.?\s*no\.?|"
    r"cr\s*\.?\s*no\.?|"
    r"customer\s*(?:registration|vat)\s*(?:no\.?|number)|"
    r"supplier\s*vat\s*(?:no\.?|number)|"
    r"commercial\s*registration|(?:رقم\s*)?السجل\s*التجاري|\bC\s*\.\s*R\s*\.?"
    r")",
    re.IGNORECASE,
)
_DATE_LABELS = re.compile(
    r"(?:تاريخ\s*(?:الفاتوره|المستند|المردود)|"
    r"invoice\s*date|document\s*date|return\s*date|"
    r"\bdate\b)",
    re.IGNORECASE,
)
_OTHER_FIELD_LABELS = re.compile(
    r"(?:اسم\s*(?:المورد|العميل)|supplier\s*name|vendor\s*name|"
    r"النوع|نوع\s*(?:الفاتوره|المستند)|currency|العمله|العمله|"
    r"المبلغ|الاجمالي|total\s*(?:amount)?|amount\s*due|"
    r"رقم\s*الامر|رقم\s*طلب|purchase\s*order)",
    re.IGNORECASE,
)
_PAGE_MARKER = re.compile(r"(?:\bpage\b|صفحه)\s*[:#-]?\s*\d+(?:\s*(?:of|من)\s*\d+)?", re.IGNORECASE)

# Any of these labels ends the value zone for the label currently being read.
_BOUNDARY_LABELS = re.compile(
    "(?:"
    + "|".join(
        f"(?:{pattern.pattern})"
        for pattern in (
            *(item.pattern for item in _LABELS),
            *(item.pattern for item in _SECONDARY_LABELS),
            _REFERENCE_LABELS,
            _VAT_LABEL,
            _DATE_LABELS,
            _OTHER_FIELD_LABELS,
        )
    )
    + ")",
    re.IGNORECASE,
)

# Bounded number token; long e-invoice serials are supported.
_NUMBER_TOKEN = re.compile(r"(?<![A-Z0-9])([A-Z]{0,5}[-/]?\d[A-Z0-9./_-]{0,31}|\d{1,32})(?![A-Z0-9])", re.IGNORECASE)
_DATE_ONLY = re.compile(r"^\d{1,2}[/-]\d{1,2}[/-]\d{2,4}$")
_DECIMAL_ONLY = re.compile(r"^\d+[.,]\d{1,2}$")


@dataclass(frozen=True)
class ExtractedCandidate:
    value: str
    normalized_value: str
    label: str
    context: str
    field_key: str = "invoice_number"
    priority: int = 0
    label_kind: str = "primary"
    line_index: int = 0


def _valid_identifier(value: str) -> bool:
    value = value.strip(" .,:;#()[]{}")
    if not value or not any(char.isdigit() for char in value):
        return False
    if _DATE_ONLY.fullmatch(value) or _DECIMAL_ONLY.fullmatch(value):
        return False
    if len(value) > 32:
        return False
    digits = re.sub(r"\D", "", value)
    # All-zero OCR fragments (often read from separators, rules or stamps)
    # are not business identifiers. Short non-zero sequence numbers remain valid.
    if not digits or not digits.strip("0"):
        return False
    return bool(re.search(r"\d", value))


def _is_reference_label_match(text: str, start: int, end: int) -> bool:
    """True when a primary-looking label is actually inside a reference phrase."""
    for match in _REFERENCE_LABELS.finditer(text):
        if match.start() <= start and match.end() >= end:
            return True
    return False


def _value_segment_after_label(text: str, end: int, max_chars: int = 48) -> str:
    """Return only text between this label and the next semantic field label."""
    segment = text[end:min(len(text), end + max_chars)]
    boundary = _BOUNDARY_LABELS.search(segment)
    if boundary:
        segment = segment[:boundary.start()]
    # A date-shaped token is also a hard boundary, even if OCR lost its date label.
    date_token = re.search(r"\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b", segment)
    if date_token:
        segment = segment[:date_token.start()]
    return segment


_ADJACENT_LEFT = re.compile(r"(?<![A-Z0-9.,/_-])([0-9]{1,32})([ \t:;|/\[\](){},.\-\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069\u2018\u2019\u201c\u201d\x22\x27]{0,14})$", re.IGNORECASE)
_ADJACENT_RIGHT = re.compile(r"^[ \t:;|/\[\](){},.\-\u200e\u200f\u061c\u202a-\u202e\u2066-\u2069\u2018\u2019\u201c\u201d\x22\x27]{0,14}([0-9]{1,32})(?![A-Z0-9.,/_-])", re.IGNORECASE)


def _tight_numeric_left(text, start, minimum=1):
    match = _ADJACENT_LEFT.search(text[max(0, start-60):start])
    if not match:
        return []
    value = match.group(1)
    offset = max(0, start-60) + match.start(1)
    return [(value, offset)] if len(value) >= minimum and _valid_identifier(value) else []


def _tight_numeric_right(text, end, minimum=1):
    segment = _value_segment_after_label(text, end)
    match = _ADJACENT_RIGHT.match(segment)
    if not match:
        return []
    value = match.group(1)
    return [(value, end+match.start(1))] if len(value) >= minimum and _valid_identifier(value) else []


def _previous_label_owns_value(text, offset):
    prefix = text[:offset]
    prior = list(_BOUNDARY_LABELS.finditer(prefix))
    return bool(prior and not re.search(r"[A-Za-z0-9\u0600-\u06ff]", prefix[prior[-1].end():]))


_CR_LABEL = re.compile(r"(?:السجل\s*التجاري|commercial\s*registration|\bC\s*\.\s*R\s*\.?)", re.IGNORECASE)


def _right_serial_is_other_field(text, end, value, offset):
    # A neighbouring commercial-registration value rendered before its label
    # is not the invoice serial. Explicit serial value punctuation is respected.
    between = text[end:offset]
    if ":" in between or "#" in between:
        return False
    after = text[offset + len(value):offset + len(value) + 35]
    other = _CR_LABEL.search(after)
    return bool(other and not re.search(r"\d{4,}", after[:other.start()]))


def _primary_located_values(text, match, field_key):
    if field_key == "invoice_serial":
        # Bilingual RTL invoices often put the value in a box immediately to
        # the left of Invoice Serial. Prefer the tight numeric value over stray
        # OCR fragments to the right of the label, but preserve a real conflict
        # if both sides contain different plausible numbers.
        left = _tight_numeric_left(text, match.start())
        right = _tight_numeric_right(text, match.end())
        # Do not associate a previous field's value with the serial label.
        if left:
            value, offset = left[0]
            if _previous_label_owns_value(text, offset):
                # A nearby earlier semantic label owns that numeric token.
                left = []
        left = [(v,o) for v,o in left if not looks_like_vat_registration(v)]
        right = [(v,o) for v,o in right if not looks_like_vat_registration(v)
                 and not _right_serial_is_other_field(text, match.end(), v, o)]
        if left and right and normalize_number(left[0][0]) != normalize_number(right[0][0]):
            return []  # unresolved same-row association, not a guessing rule
        if left or right:
            return left or right
        # Do not re-enter a loose numeric search after rejecting an adjacent
        # field. Preserve previously supported explicit alphanumeric serials.
        tail = _value_segment_after_label(text, match.end())
        explicit = re.match(r"\s*[:#]\s*([A-Z]{1,5}[-/]?[0-9][A-Z0-9/_-]{0,25})(?![A-Z0-9])", tail, re.IGNORECASE)
        if explicit and _valid_identifier(explicit.group(1)):
            return [(explicit.group(1),match.end()+explicit.start(1))]
        return []
    return _tokens_near_label_with_positions(text, match.start(), match.end())


def _tokens_near_label_with_positions(text: str, start: int, end: int) -> list[tuple[str, int]]:
    """Find a nearby identifier and preserve its character offset in the OCR text.

    The offset lets the caller associate a number found in a joined two-line
    search with the correct Tesseract confidence and bounding box.
    """
    after = _value_segment_after_label(text, end)
    after_matches = list(_NUMBER_TOKEN.finditer(after))
    after_tokens = [
        (match.group(1).strip(" .,:;#()[]{}"), end + match.start(1))
        for match in after_matches
    ]
    after_tokens = [(value, offset) for value, offset in after_tokens if _valid_identifier(value)]
    if after_tokens:
        # Ignore a spurious standalone OCR zero when a real identifier follows.
        non_zero = [(value, offset) for value, offset in after_tokens if value.strip("0")]
        return (non_zero or after_tokens)[:1]

    # Some RTL OCR runs place the value immediately before the label. Only use
    # a tightly adjacent token; never search back across a previous field.
    before_start = max(0, start - 80)
    before = text[before_start:start]
    if (
        _REFERENCE_LABELS.search(before)
        or _DATE_LABELS.search(before)
        or _OTHER_FIELD_LABELS.search(before)
        or _PAGE_MARKER.search(before)
    ):
        return []
    prior_boundaries = list(_BOUNDARY_LABELS.finditer(before))
    before_offset = before_start
    if prior_boundaries:
        boundary_end = prior_boundaries[-1].end()
        before = before[boundary_end:]
        before_offset += boundary_end

    before_matches = list(_NUMBER_TOKEN.finditer(before))
    for match in reversed(before_matches):
        value = match.group(1).strip(" .,:;#()[]{}")
        gap = len(before) - match.end()
        if gap <= 12 and _valid_identifier(value) and value.strip("0"):
            return [(value, before_offset + match.start(1))]
    return []


def _tokens_near_label(text: str, start: int, end: int) -> list[str]:
    """Backward-compatible value-only wrapper for nearby identifier lookup."""
    return [value for value, _offset in _tokens_near_label_with_positions(text, start, end)]


def extract_number_candidates(text: str | None) -> list[ExtractedCandidate]:
    """Extract primary document identifiers from labelled OCR text.

    Candidate extraction is bounded by semantic field labels. A later date,
    supplier reference, VAT field, or other field cannot donate its number to
    the current invoice-number label. Unlabelled numbers are never promoted.
    """
    normalized = re.sub(r"[\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]", "", normalize_arabic_text(text))
    lines = [line.strip() for line in normalized.splitlines() if line.strip()]
    candidates: list[ExtractedCandidate] = []
    seen: set[tuple[str, str]] = set()

    for index, line in enumerate(lines):
        for definition in _LABELS:
            match = definition.pattern.search(line)
            search_text = line
            if not match and index + 1 < len(lines):
                combined = line + " " + lines[index + 1]
                match = definition.pattern.search(combined)
                search_text = combined
            if not match:
                continue
            if _is_reference_label_match(search_text, match.start(), match.end()):
                continue

            located_values = _primary_located_values(search_text, match, definition.field_key)

            # A label may be on one OCR line and its value on the next.
            # Keep the bounded extractor's semantic-field protections.
            if not located_values and index + 1 < len(lines):
                combined = line + " " + lines[index + 1]
                combined_match = definition.pattern.search(combined)
                if (
                    combined_match
                    and not _is_reference_label_match(
                        combined, combined_match.start(), combined_match.end()
                    )
                ):
                    combined_values = _primary_located_values(combined, combined_match, definition.field_key)
                    if combined_values:
                        search_text = combined
                        match = combined_match
                        located_values = combined_values

            if not located_values:
                continue
            value, token_offset = located_values[0]
            candidate_line_index = index + 1 if search_text != line and token_offset > len(line) else index
            normalized_value = normalize_number(value)
            if not normalized_value:
                continue

            context = search_text[
                max(0, match.start() - 65):min(len(search_text), match.end() + 90)
            ]
            key = (definition.field_key, normalized_value)
            if key in seen:
                continue
            seen.add(key)
            candidates.append(ExtractedCandidate(
                value=value,
                normalized_value=normalized_value,
                label=match.group(0).strip(),
                context=context,
                field_key=definition.field_key,
                priority=definition.priority,
                line_index=candidate_line_index,
            ))
    # Capture secondary accounting references as separate typed identifiers.
    # These never flow into the primary naming decision for another field.
    for index, line in enumerate(lines):
        for definition in _SECONDARY_LABELS:
            if definition.field_key == "tax_registration_number":
                # Prefer a directly adjacent value on either side, not values
                # across intervening business labels or table columns.
                for match in definition.pattern.finditer(line):
                    left = [(v,o) for v,o in _tight_numeric_left(line, match.start(), 8)
                            if looks_like_vat_registration(v) or not _previous_label_owns_value(line, o)]
                    right = _tight_numeric_right(line, match.end(), 8)
                    if not left and not right and index + 1 < len(lines):
                        combined = line + " " + lines[index+1]
                        right = _tight_numeric_right(combined, match.end(), 8)
                        # A next-line value immediately followed by another
                        # semantic label belongs to that field, not this VAT label.
                        right = [(v,o) for v,o in right if not (
                            o > len(line) and _BOUNDARY_LABELS.search(combined[o+len(v):])
                            and not looks_like_vat_registration(v)
                        )]
                    located = left + right
                    if left and right and left[0][0] != right[0][0]:
                        shaped = [(v,o) for v,o in located if looks_like_vat_registration(v)]
                        if shaped:
                            located = shaped
                    for value, offset in located:
                        normalized_value = normalize_number(value)
                        key = (definition.field_key, normalized_value)
                        if key not in seen:
                            seen.add(key)
                            candidates.append(ExtractedCandidate(
                                value=value, normalized_value=normalized_value,
                                label=match.group(0).strip(), context=line,
                                field_key=definition.field_key, priority=definition.priority,
                                label_kind="secondary", line_index=index + int(offset > len(line)),
                            ))
                continue
            match = definition.pattern.search(line)
            search_text = line
            if not match and index + 1 < len(lines):
                combined = line + " " + lines[index + 1]
                match = definition.pattern.search(combined)
                search_text = combined
            if not match:
                continue
            segment = _value_segment_after_label(search_text, match.end())
            token_matches = list(_NUMBER_TOKEN.finditer(segment))
            tokens = [
                (m.group(1).strip(" .,:;#()[]{}"), match.end() + m.start(1))
                for m in token_matches
            ]
            tokens = [(value, offset) for value, offset in tokens if _valid_identifier(value)]

            # Secondary labels can also be separated from values by OCR line breaks.
            if not tokens and index + 1 < len(lines):
                combined = line + " " + lines[index + 1]
                combined_match = definition.pattern.search(combined)
                if combined_match:
                    combined_segment = _value_segment_after_label(combined, combined_match.end())
                    combined_matches = list(_NUMBER_TOKEN.finditer(combined_segment))
                    combined_tokens = [
                        (m.group(1).strip(" .,:;#()[]{}"), combined_match.end() + m.start(1))
                        for m in combined_matches
                    ]
                    combined_tokens = [
                        (value, offset) for value, offset in combined_tokens
                        if _valid_identifier(value)
                    ]
                    if combined_tokens:
                        search_text = combined
                        match = combined_match
                        tokens = combined_tokens

            if not tokens:
                continue
            value, token_offset = tokens[0]
            candidate_line_index = index + 1 if search_text != line and token_offset > len(line) else index
            normalized_value = normalize_number(value)
            key = (definition.field_key, normalized_value)
            if not normalized_value or key in seen:
                continue
            seen.add(key)
            candidates.append(ExtractedCandidate(
                value=value,
                normalized_value=normalized_value,
                label=match.group(0).strip(),
                context=search_text[max(0, match.start() - 55):min(len(search_text), match.end() + 80)],
                field_key=definition.field_key,
                priority=definition.priority,
                label_kind="secondary",
                line_index=candidate_line_index,
            ))
    safe_primary = {
        (item["field_key"], item["normalized_value"])
        for item in exclude_vat_candidates([vars(item) for item in candidates])
    }
    return [item for item in candidates if item.label_kind != "primary" or
            (item.field_key, item.normalized_value) in safe_primary]


def select_primary_candidates(candidates: tuple[dict, ...] | list[dict], document_type: str) -> list[dict]:
    """Return all OCR evidence belonging to the correct semantic identifier family.

    Do not keep only the single highest-priority label: OCR may read the same
    printed field as ``invoice_number`` in one run and ``invoice_serial`` or
    ``tax_invoice_number`` in another. Their values must meet in one consensus
    pool. Secondary references (VAT, supplier, account, PO) are never promoted.
    """
    candidates = exclude_vat_candidates(candidates)
    groups = {
        # Label aliases that describe the same business identifier are compared
        # together. A dedicated label remains preferred later when storing the
        # primary DocumentIdentifier, but it cannot hide corroborating runs.
        "purchase_return": ({"return_number"},),
        "journal_entry": ({"journal_number"},),
        "tax_invoice": ({"tax_invoice_number", "purchase_invoice_number", "invoice_serial", "invoice_number", "sales_invoice_number"},),
        "sales_invoice": ({"sales_invoice_number", "tax_invoice_number", "invoice_serial", "invoice_number"},),
        # Some purchase papers expose the primary invoice identifier as
        # "Invoice Serial" rather than "Purchase Invoice Number". Keep that
        # alias in the same invoice-family consensus pool, but never allow a
        # generic document/journal/VAT reference to enter this group.
        "purchase_invoice": ({"purchase_invoice_number", "invoice_number", "invoice_serial"},),
        "invoice": ({"invoice_number", "tax_invoice_number", "invoice_serial", "sales_invoice_number", "purchase_invoice_number"},),
        "document": ({"document_number"},),
        "unknown": ({"journal_number"}, {"return_number"}, {"tax_invoice_number", "invoice_serial", "sales_invoice_number", "purchase_invoice_number", "invoice_number"}, {"document_number"}),
    }
    if document_type == "unknown":
        # Unknown classification must not silently prefer journal over invoice
        # (or invoice over document) when several identifier families are present.
        # Return a family only when exactly one semantic family is represented.
        present_groups = []
        for allowed in groups["unknown"]:
            matching = [item for item in candidates if item.get("field_key") in allowed]
            if matching:
                present_groups.append((allowed, matching))
        if len(present_groups) != 1:
            return []
        ordered_groups = (present_groups[0][0],)
    else:
        ordered_groups = groups.get(document_type, groups["unknown"])

    for allowed in ordered_groups:
        filtered = []
        for item in candidates:
            field_key = item.get("field_key")
            value = item.get("value", item.get("normalized_value", ""))
            if field_key not in allowed:
                continue
            filtered.append(item)
        if filtered:
            return filtered
    return []
