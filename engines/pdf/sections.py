from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, replace


@dataclass(frozen=True)
class PageSection:
    start_index: int  # zero-based, inclusive
    end_index: int    # zero-based, inclusive
    symbol_index: int | None = None
    review_reason: str = ""

    @property
    def page_count(self) -> int:
        return self.end_index - self.start_index + 1


def build_sections(total_pages: int, separator_page_indexes: list[int]) -> list[PageSection]:
    """Split the source around separator pages; separator pages are excluded.

    The first and last sections are preserved when non-empty. Duplicate or
    out-of-range separator indexes are ignored safely.
    """
    if total_pages < 0:
        raise ValueError("total_pages cannot be negative")
    separators = sorted({index for index in separator_page_indexes if 0 <= index < total_pages})
    sections: list[PageSection] = []
    cursor = 0
    for marker in separators:
        if cursor < marker:
            sections.append(PageSection(cursor, marker - 1))
        cursor = marker + 1
    if cursor < total_pages:
        sections.append(PageSection(cursor, total_pages - 1))
    return sections


def build_invoice_sections(total_pages, symbols_by_page):
    """Keep receipts independent and account for unmarked runs between them."""
    if set(symbols_by_page) != set(range(total_pages)):
        raise ValueError("Incomplete barcode page map")
    sections = []
    dividers = []
    sheet_counts = Counter(hit["value"] for hits in symbols_by_page.values()
                           for hit in hits if hit.get("sheet_candidate"))

    def append_unmarked(start, end, closed):
        if start > end:
            return
        if dividers and sections and sections[-1].end_index == start - 1:
            previous = sections[-1]
            codes = symbols_by_page[previous.start_index]
            if len(codes) == 1 and codes[0].get("header_qr"):
                sections[-1] = replace(previous, end_index=end)
                return
        reason = "" if closed else "unconfirmed_invoice_boundary"
        sections.append(PageSection(start, end, review_reason=reason))

    start = 0
    for index in range(total_pages):
        hits = symbols_by_page[index]
        if not hits:
            continue
        divider = len(hits) == 1 and (hits[0]["divider"] or (
            hits[0].get("sheet_candidate") and sheet_counts[hits[0]["value"]] >= 2
        ))
        append_unmarked(start, index - 1, divider)
        if divider:
            dividers.append(index)
        else:
            reason = "multiple_barcodes_on_page" if len(hits) > 1 else ""
            for position in range(len(hits)):
                review = reason or ("unreadable_qr" if hits[position].get("unreadable") else "")
                sections.append(PageSection(index, index, position, review))
        start = index + 1
    append_unmarked(start, total_pages - 1, False)
    return sections, dividers
