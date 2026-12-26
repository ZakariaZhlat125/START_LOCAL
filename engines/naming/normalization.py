from __future__ import annotations

import re
import unicodedata

_ARABIC_DIGITS = str.maketrans("٠١٢٣٤٥٦٧٨٩۰۱۲۳۴۵۶۷۸۹", "01234567890123456789")
_ARABIC_LETTERS = str.maketrans({"أ": "ا", "إ": "ا", "آ": "ا", "ٱ": "ا", "ى": "ي", "ة": "ه", "ـ": ""})
_DIACRITICS = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED]")


def normalize_arabic_text(value: str | None) -> str:
    """Normalize Arabic text and Arabic/Persian digits for matching, not display."""
    text = unicodedata.normalize("NFKC", value or "")
    text = text.translate(_ARABIC_DIGITS).translate(_ARABIC_LETTERS)
    text = _DIACRITICS.sub("", text)
    text = text.replace("：", ":").replace("﹕", ":")
    return text


def normalize_number(value: str | None) -> str:
    text = normalize_arabic_text(value).upper().strip()
    text = re.sub(r"\s+", "", text)
    text = text.replace("/", "-").replace("\\", "-")
    text = text.strip(" .,:;#-_")
    return text


def safe_document_number(value: str | None) -> str:
    """Return a filename-safe display token; never invent a replacement number."""
    value = normalize_number(value)
    value = re.sub(r"[^A-Z0-9._\-\u0600-\u06FF]", "", value)
    return value[:80]
