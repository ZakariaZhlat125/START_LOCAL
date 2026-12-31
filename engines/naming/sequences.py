from __future__ import annotations

import re
from collections import Counter, defaultdict
from typing import Iterable

from .normalization import normalize_arabic_text, normalize_number

_RANGE_HINT = re.compile(
    r"من\s*(\d{1,9})\s*(?:الى|الي|to|[-–])\s*(\d{1,9})",
    re.IGNORECASE,
)
_MAX_RANGE_SPAN = 10_000
_MAX_DISPLAY_RANGES = 40
_TYPE_LABELS = {
    "journal_entry": "قيود يومية",
    "purchase_return": "مردود مشتريات",
    "purchase_invoice": "مشتريات محلية",
    "tax_invoice": "فاتورة ضريبية",
    "invoice": "فاتورة",
    "document": "مستند",
    "sales_invoice": "فاتورة مبيعات",
    "unknown": "غير مصنف",
}


def extract_range_hint(filename: str | None) -> tuple[int, int] | None:
    """Read an explicitly labelled range from the source filename.

    This hint is for quality-control reporting only. It never assigns,
    changes, or guesses a document identifier.
    """
    normalized = normalize_arabic_text(filename or "").replace("_", " ")
    match = _RANGE_HINT.search(normalized)
    if not match:
        return None
    first, last = int(match.group(1)), int(match.group(2))
    start, end = sorted((first, last))
    if end - start + 1 > _MAX_RANGE_SPAN:
        return None
    return start, end


def _compress_numbers(values: Iterable[int]) -> list[dict[str, int]]:
    ordered = sorted(set(values))
    if not ordered:
        return []
    ranges: list[dict[str, int]] = []
    start = previous = ordered[0]
    for value in ordered[1:]:
        if value == previous + 1:
            previous = value
            continue
        ranges.append({"start": start, "end": previous})
        if len(ranges) >= _MAX_DISPLAY_RANGES:
            return ranges
        start = previous = value
    if len(ranges) < _MAX_DISPLAY_RANGES:
        ranges.append({"start": start, "end": previous})
    return ranges


def _order_audit(items: list[tuple[int, int]]) -> dict:
    """Infer dominant source order and report deviations without renaming."""
    if len(items) < 3:
        return {"direction": "insufficient_data", "out_of_order": []}
    diffs = [current - previous for (_, previous), (_, current) in zip(items, items[1:])]
    positive = sum(diff > 0 for diff in diffs)
    negative = sum(diff < 0 for diff in diffs)
    total = positive + negative
    if not total or max(positive, negative) / total < 0.70:
        return {"direction": "unclear", "out_of_order": []}
    direction = "ascending" if positive > negative else "descending"
    violations = []
    for index, diff in enumerate(diffs, start=1):
        if (direction == "ascending" and diff < 0) or (direction == "descending" and diff > 0):
            ordinal, number = items[index]
            previous_ordinal, previous_number = items[index - 1]
            violations.append({
                "ordinal": ordinal,
                "number": number,
                "previous_ordinal": previous_ordinal,
                "previous_number": previous_number,
            })
    return {"direction": direction, "out_of_order": violations[:100]}


def analyze_upload_sequence(
    filename: str | None,
    records: Iterable[dict],
    duplicate_candidates: Iterable[dict] = (),
) -> dict:
    """Audit verified numeric IDs against a filename range hint.

    `records` contains accepted identifiers only. `duplicate_candidates` may
    contain identifier candidates from records deliberately downgraded to
    review because the same number appeared more than once in this upload.
    Review records are never counted as verified coverage.
    """
    hint = extract_range_hint(filename)
    rows = list(records)
    duplicate_rows = list(duplicate_candidates)
    review_count = sum(1 for row in rows if row.get("review_required"))
    base = {"hint": None, "review_documents": review_count}

    if hint is None:
        return {
            **base,
            "status": "no_range_hint",
            "message": "No explicit numeric range was found in the source filename.",
        }

    start, end = hint
    by_type: dict[str, list[tuple[int, int]]] = defaultdict(list)
    all_numeric: dict[str, list[tuple[int, int]]] = defaultdict(list)
    accepted_numeric_count = 0
    for row in rows:
        value = normalize_number(str(row.get("document_number") or ""))
        if not value.isdigit():
            continue
        accepted_numeric_count += 1
        number = int(value)
        kind = str(row.get("document_type") or "unknown")
        item = (int(row.get("ordinal") or 0), number)
        all_numeric[kind].append(item)
        if start <= number <= end:
            by_type[kind].append(item)

    duplicate_numbers = set()
    for row in duplicate_rows:
        value = normalize_number(str(row.get("normalized_value") or row.get("value") or ""))
        if value.isdigit() and start <= int(value) <= end:
            duplicate_numbers.add(int(value))

    if accepted_numeric_count == 0:
        return {
            **base,
            "status": "no_verified_identifiers",
            "hint": {"start": start, "end": end},
            "duplicate_numbers": sorted(duplicate_numbers)[:100],
            "message": "No accepted numeric identifiers are available yet; review items are not treated as verified coverage.",
        }

    if not by_type:
        return {
            **base,
            "status": "range_not_applicable",
            "hint": {"start": start, "end": end},
            "duplicate_numbers": sorted(duplicate_numbers)[:100],
            "message": "Accepted numeric identifiers do not match this filename range; the range was not applied.",
        }

    ranked = sorted(by_type.items(), key=lambda item: len(item[1]), reverse=True)
    if len(ranked) > 1 and len(ranked[0][1]) == len(ranked[1][1]):
        return {
            **base,
            "status": "ambiguous_document_types",
            "hint": {"start": start, "end": end},
            "duplicate_numbers": sorted(duplicate_numbers)[:100],
            "message": "The filename range matched more than one document type equally; no sequence was inferred.",
        }

    document_type, in_range_items = ranked[0]
    numeric_items = sorted(all_numeric.get(document_type, []), key=lambda item: item[0])
    values = [number for _, number in in_range_items]
    counts = Counter(values)
    duplicates = sorted({number for number, count in counts.items() if count > 1} | duplicate_numbers)
    observed = set(values)
    missing = [number for number in range(start, end + 1) if number not in observed]
    outside = sorted({number for _, number in numeric_items if not start <= number <= end})
    order = _order_audit(sorted(in_range_items, key=lambda item: item[0]))
    expected_count = end - start + 1

    return {
        **base,
        "status": "audited",
        "hint": {"start": start, "end": end},
        "document_type": document_type,
        "document_type_label": _TYPE_LABELS.get(document_type, "غير مصنف"),
        "verified_in_range_count": len(values),
        "unique_in_range_count": len(observed),
        "expected_count": expected_count,
        "coverage_percent": round(len(observed) * 100 / expected_count, 2),
        "missing_count": len(missing),
        "missing_ranges": _compress_numbers(missing),
        "duplicate_numbers": duplicates[:100],
        "out_of_range_numbers": outside[:100],
        "source_order": order["direction"],
        "out_of_order": order["out_of_order"],
        "message": "Coverage uses accepted identifiers only. Review items are excluded and may explain apparent gaps.",
    }


_SERIAL_COUNTER_DIGITS = 4


def complete_serial_range(filename, values):
    """Verify a shuffled batch only if every printed serial is unique and present."""
    hint = extract_range_hint(filename)
    if not hint or len(values) < 3 or hint[1] - hint[0] + 1 != len(values):
        return False
    width = max(_SERIAL_COUNTER_DIGITS, len(str(hint[1])))
    if not all(value.isdigit() and len(value) > width for value in values):
        return False
    return (len({value[:-width] for value in values}) == 1
            and {int(value[-width:]) for value in values} == set(range(hint[0], hint[1] + 1)))


def verify_serial_sequence(filename: str | None, reads: Iterable[tuple[bool, str]]) -> set[int]:
    """Return the positions whose serial is confirmed by its neighbours.

    `reads` holds, in source order, one (is_invoice, serial) pair for each
    document of an upload; the serial is empty if it could not be read. A
    position is confirmed only when all of these hold:

    * its serial and that of the nearest read document differ by exactly the
      number of documents, or of invoices, from one to the other;
    * the part before the counter is shared by several invoices of the upload;
    * the value occurs once;
    * the counter lies in the range stated in the filename, if there is one.

    This only confirms or doubts what was read. It never supplies a number.
    """
    reads = list(reads)
    values = [value if value.isdigit() and len(value) > _SERIAL_COUNTER_DIGITS else None
              for _, value in reads]
    invoices_before = [0]
    for is_invoice, _ in reads:
        invoices_before.append(invoices_before[-1] + bool(is_invoice))
    counts = Counter(value for value in values if value)
    prefixes = Counter((len(value), value[:-_SERIAL_COUNTER_DIGITS]) for value in values if value)
    hint = extract_range_hint(filename)
    read = [index for index, value in enumerate(values) if value]
    needed = max(3, len(read) // 5)

    linked: set[int] = set()
    for left, right in zip(read, read[1:]):
        first, second = values[left], values[right]
        distances = {right - left, invoices_before[right] - invoices_before[left]}
        if len(first) == len(second) and abs(int(second) - int(first)) in distances:
            linked.update((left, right))

    confirmed = set()
    for index in linked:
        value = values[index]
        if counts[value] > 1 or prefixes[len(value), value[:-_SERIAL_COUNTER_DIGITS]] < needed:
            continue
        if hint is not None:
            # The filename states the counter without its leading zeroes.
            digits = max(_SERIAL_COUNTER_DIGITS, len(str(hint[1])))
            if not hint[0] <= int(value[-digits:]) <= hint[1]:
                continue
        confirmed.add(index)
    return confirmed
