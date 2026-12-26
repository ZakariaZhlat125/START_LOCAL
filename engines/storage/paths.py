from __future__ import annotations

import re
from pathlib import Path

_INVALID = re.compile(r"[^A-Za-z0-9._-]+")


def safe_storage_filename(filename: str, fallback: str = "upload.pdf") -> str:
    """Strip path components and unsafe characters from a stored source filename."""
    name = Path(filename.replace("\\", "/")).name
    suffix = Path(name).suffix.lower()
    stem = Path(name).stem
    stem = _INVALID.sub("_", stem).strip("._-")[:100]
    if not stem:
        stem = Path(fallback).stem
    if suffix != ".pdf":
        suffix = ".pdf"
    return f"{stem}{suffix}"
