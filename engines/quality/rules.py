from __future__ import annotations

from collections import defaultdict
from datetime import date, datetime
import re
from typing import Iterable

from engines.naming.normalization import normalize_arabic_text, normalize_number


def parse_document_date(value: str | None) -> date | None:
    """Parse supported numeric dates without guessing ambiguous formats."""
    text = normalize_arabic_text(value or "").strip()
    if not text:
        return None
    text = re.sub(r"\s+", "", text)
    formats = (
        "%d/%m/%Y", "%d-%m-%Y", "%Y-%m-%d", "%Y/%m/%d",
        "%d/%m/%y", "%d-%m-%y",
    )
    for fmt in formats:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def validate_page_range(start_page: int, end_page: int, total_pages: int) -> tuple[bool, str]:
    if start_page < 1:
        return False, "source_start_before_first_page"
    if end_page < start_page:
        return False, "source_page_range_reversed"
    if total_pages > 0 and end_page > total_pages:
        return False, "source_end_after_last_page"
    if total_pages <= 0:
        return False, "source_page_total_unavailable"
    return True, ""


def find_overlapping_ranges(items: Iterable[object]) -> dict[int, list[int]]:
    """Return source-page overlaps by item id; touching boundaries are not overlaps."""
    ordered = sorted(items, key=lambda item: (item.start_page, item.end_page, item.pk))
    overlaps: dict[int, set[int]] = defaultdict(set)
    active: list[object] = []
    for item in ordered:
        active = [other for other in active if other.end_page >= item.start_page]
        for other in active:
            if other.pk != item.pk and other.start_page <= item.end_page:
                overlaps[item.pk].add(other.pk)
                overlaps[other.pk].add(item.pk)
        active.append(item)
    return {key: sorted(value) for key, value in overlaps.items()}


def is_saudi_vat_number(value: str | None) -> bool:
    digits = re.sub(r"\D", "", normalize_number(value or ""))
    return len(digits) == 15 and digits.startswith("3") and digits.endswith("3")


def duplicate_identifier_map(items: Iterable[object]) -> dict[tuple[str, str], list[int]]:
    groups: dict[tuple[str, str], list[int]] = defaultdict(list)
    for item in items:
        number = normalize_number(getattr(item, "document_number", ""))
        kind = getattr(item, "document_type", "unknown")
        if number:
            groups[(kind, number)].append(item.pk)
    return {key: ids for key, ids in groups.items() if len(ids) > 1}
