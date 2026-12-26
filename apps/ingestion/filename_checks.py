from __future__ import annotations

import re
import unicodedata
from collections import Counter, defaultdict

from engines.naming.normalization import normalize_arabic_text


def normalize_upload_filename(value: str | None) -> str:
    """Return a stable, user-scoped comparison key for an uploaded filename.

    Normalize Unicode compatibility forms, Windows/POSIX path separators,
    repeated whitespace and letter case. The original display name is never
    changed by this helper.
    """
    text = str(value or "").replace("\\", "/").rsplit("/", 1)[-1]
    text = unicodedata.normalize("NFKC", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text.casefold()[:255]


def normalize_search_upload_filename(value: str | None) -> str:
    """Arabic/digit-normalized, token-friendly filename key for library search."""
    text = str(value or "").replace("\\", "/").rsplit("/", 1)[-1]
    text = normalize_arabic_text(text).casefold()
    for separator in ("_", "-", ".", "/", "\\"):
        text = text.replace(separator, " ")
    return " ".join(text.split())[:512]


def find_duplicate_upload_names(owner, filenames: list[str] | tuple[str, ...]) -> list[dict]:
    """Find names already archived by this owner and names repeated in a batch."""
    from .models import Upload

    display_names: dict[str, str] = {}
    counts: Counter[str] = Counter()
    for name in filenames:
        normalized = normalize_upload_filename(name)
        if not normalized:
            continue
        counts[normalized] += 1
        display_names.setdefault(normalized, str(name).replace("\\", "/").rsplit("/", 1)[-1][:255])

    if not counts:
        return []

    existing: dict[str, list[str]] = defaultdict(list)
    existing_counts: Counter[str] = Counter()
    rows = Upload.objects.filter(
        owner=owner,
        deleted_at__isnull=True,
        normalized_filename__in=list(counts.keys()),
    ).values_list("normalized_filename", "original_filename")
    for normalized, original in rows:
        existing_counts[normalized] += 1
        if original not in existing[normalized]:
            existing[normalized].append(original)

    duplicates = []
    for normalized, count in counts.items():
        previous = existing.get(normalized, [])
        previous_count = existing_counts[normalized]
        if count > 1 or previous_count:
            duplicates.append({
                "name": display_names[normalized],
                "previously_uploaded": bool(previous_count),
                "previous_upload_count": previous_count,
                "previous_names": previous[:3],
                "selected_count": count,
                "_normalized_name": normalized,
            })
    return duplicates


def public_duplicate_report(duplicates: list[dict]) -> list[dict]:
    """Remove internal comparison keys before returning JSON or rendering."""
    return [{key: value for key, value in item.items() if not key.startswith("_")} for item in duplicates]
