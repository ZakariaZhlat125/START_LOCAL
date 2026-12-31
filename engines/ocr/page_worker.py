"""Database-free page recognition and atomic, versioned source-page cache."""
from __future__ import annotations
import hashlib
import json
import logging
import os
import tempfile
import time
from pathlib import Path
import pymupdf as fitz
from django.conf import settings
from engines.ocr import native
from engines.ocr.fast_serial import FastRead, read_invoice_serial
from engines.ocr.recognition import RecognitionBundle, recognize_first_page, recognize_invoice_header
from engines.ocr.tesseract import OCRAttempt, recognize_image
from engines.pdf.errors import ProcessingError
from engines.pdf.renderer import render_page_image

logger = logging.getLogger(__name__)

def _cache_dir(kind: str) -> Path:
    path = Path(settings.PRIVATE_MEDIA_ROOT) / "cache" / kind
    path.mkdir(parents=True, exist_ok=True)
    return path


def _cache_path(kind: str, payload: dict) -> Path:
    key = hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()
    return _cache_dir(kind) / f"{key}.json"


def _safe_cache_path(kind: str, payload: dict) -> Path | None:
    try:
        return _cache_path(kind, payload)
    except OSError:
        logger.warning("SmartArchive %s cache is unavailable; continuing without cache.", kind, exc_info=True)
        return None


def _read_cache(path: Path, ttl_days: int | None = None) -> dict | None:
    try:
        if ttl_days and time.time() - path.stat().st_mtime > ttl_days * 86400:
            path.unlink(missing_ok=True)
            return None
        with path.open("r", encoding="utf-8") as stream:
            value = json.load(stream)
        return value if isinstance(value, dict) else None
    except (OSError, ValueError, TypeError):
        return None


def _write_cache(path: Path, value: dict) -> None:
    temp_path = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", prefix=f"{path.stem}_", suffix=".tmp",
            dir=path.parent, delete=False,
        ) as stream:
            json.dump(value, stream, ensure_ascii=False, separators=(",", ":"))
            temp_path = Path(stream.name)
        os.replace(temp_path, path)
    except (OSError, TypeError, ValueError):
        logger.warning("Could not write SmartArchive cache %s", path, exc_info=True)
        if temp_path:
            try:
                temp_path.unlink(missing_ok=True)
            except OSError:
                logger.debug("Could not remove temporary cache file %s", temp_path, exc_info=True)


def _ocr_cache_identity(source_hash: str, page_index: int) -> dict:
    return {
        "kind": "ocr-page",
        "naming_policy_revision": "invoice-header-1",
        "version": getattr(settings, "OCR_CACHE_VERSION", 1),
        "source_sha256": source_hash,
        "page_index": page_index,
        "languages": settings.OCR_LANGUAGES,
        "tesseract_cmd": getattr(settings, "TESSERACT_CMD", ""),
        "dpi_steps": list(settings.OCR_DPI_STEPS),
        "psm_modes": list(settings.OCR_PSM_MODES),
        "max_pixels": settings.OCR_MAX_PIXELS,
        "timeout": settings.OCR_TIMEOUT_SECONDS,
        "minimum_runs": settings.OCR_AUTO_APPROVAL_MIN_RUNS,
        "minimum_confidence": settings.OCR_MIN_WORD_CONFIDENCE,
        "support_confidence": getattr(settings, "OCR_MIN_SUPPORT_CONFIDENCE", 50),
        "label_focus": getattr(settings, "OCR_LABEL_FOCUS_ENABLED", True),
    }


def _serialize_recognition(bundle, combined_text: str) -> dict:
    return {
        "combined_text": combined_text,
        "bundle": {
            "pdf_text": bundle.pdf_text,
            "page_number": bundle.page_number,
            "attempts": [
                {
                    "dpi": item.dpi, "psm": item.psm, "text": item.text,
                    "average_confidence": item.average_confidence,
                    "elapsed_ms": item.elapsed_ms, "error": item.error,
                    "line_confidences": list(item.line_confidences),
                    "line_boxes": [list(box) for box in item.line_boxes],
                    "line_word_confidences": [
                        [[word, score] for word, score in line]
                        for line in item.line_word_confidences
                    ],
                    "profile": item.profile,
                }
                for item in bundle.attempts
            ],
            "candidates": list(bundle.candidates),
            "document_type": bundle.document_type,
            "type_confidence": bundle.type_confidence,
            "stopped_early": bundle.stopped_early,
            "stop_reason": bundle.stop_reason,
            "label_focus_attempted": bundle.label_focus_attempted,
            "label_focus_confirmed": bundle.label_focus_confirmed,
        },
    }


def _deserialize_recognition(data: dict):
    raw = data["bundle"]
    attempts = tuple(OCRAttempt(
        dpi=int(item.get("dpi", 0)), psm=int(item.get("psm", 0)),
        text=str(item.get("text", "")), average_confidence=item.get("average_confidence"),
        elapsed_ms=int(item.get("elapsed_ms", 0)), error=str(item.get("error", "")),
        line_confidences=tuple(float(x) for x in item.get("line_confidences", [])),
        line_boxes=tuple(tuple(int(v) for v in box) for box in item.get("line_boxes", [])),
        profile=str(item.get("profile", "balanced")),
        line_word_confidences=tuple(
            tuple(
                (str(word), float(score) if score is not None else None)
                for word, score in line
            )
            for line in item.get("line_word_confidences", [])
        ),
    ) for item in raw.get("attempts", []))
    bundle = RecognitionBundle(
        pdf_text=str(raw.get("pdf_text", "")), attempts=attempts,
        page_number=int(raw.get("page_number", 1)),
        candidates=tuple(raw.get("candidates", [])),
        document_type=str(raw.get("document_type", "unknown")),
        type_confidence=float(raw.get("type_confidence", 0) or 0),
        stopped_early=bool(raw.get("stopped_early", False)),
        stop_reason=str(raw.get("stop_reason", "")),
        label_focus_attempted=bool(raw.get("label_focus_attempted", False)),
        label_focus_confirmed=bool(raw.get("label_focus_confirmed", False)),
    )
    return bundle, str(data.get("combined_text", ""))


def _cached_recognition(cache_path):
    if cache_path is None:
        return None
    cached = _read_cache(cache_path, getattr(settings, "OCR_CACHE_TTL_DAYS", 90))
    if cached:
        try:
            bundle, combined_text = _deserialize_recognition(cached)
            return bundle, combined_text, True
        except (KeyError, TypeError, ValueError):
            try:
                cache_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not remove invalid OCR cache %s", cache_path, exc_info=True)
    return None


def read_cached_page(source_hash: str, page_index: int):
    """Fast parent-side lookup: a fully cached job need not spawn OCR children."""
    if not bool(getattr(settings, "OCR_CACHE_ENABLED", True)):
        return None
    return _cached_recognition(_safe_cache_path("ocr", _ocr_cache_identity(source_hash, page_index)))


def _recognize_page_from_source(source_path: str, page_index: int, source_hash: str, ready=None):
    """Read one source page, reusing a versioned exact-source OCR result when safe."""
    cache_enabled = bool(getattr(settings, "OCR_CACHE_ENABLED", True))
    cache_path = _safe_cache_path("ocr", _ocr_cache_identity(source_hash, page_index)) if cache_enabled else None
    cached = _cached_recognition(cache_path)
    if cached is not None:
        return cached

    with fitz.open(source_path) as worker_source:
        if worker_source.needs_pass:
            raise ProcessingError("Password-protected PDFs are not supported yet.")
        page = worker_source.load_page(page_index)
        bundle, combined_text = recognize_first_page(page, ready)
    # Do not cache an all-attempt operational failure: a temporary Tesseract
    # outage/timeout must be retried rather than frozen as a negative result.
    all_attempts_failed = bool(bundle.attempts) and not bundle.pdf_text and all(item.error for item in bundle.attempts)
    if cache_path is not None and not all_attempts_failed:
        _write_cache(cache_path, _serialize_recognition(bundle, combined_text))
    return bundle, combined_text, False


# Only OCR-related values are transmitted; no database credentials or Django apps.
_WORKER_DEFAULTS = {
    "OCR_CACHE_ENABLED": True, "OCR_CACHE_VERSION": 1, "OCR_CACHE_TTL_DAYS": 90,
    "OCR_MIN_SUPPORT_CONFIDENCE": 50, "OCR_LABEL_FOCUS_ENABLED": True,
    "TESSERACT_CMD": "",
}
_REQUIRED = ("PRIVATE_MEDIA_ROOT", "OCR_LANGUAGES", "OCR_DPI_STEPS", "OCR_PSM_MODES",
             "OCR_MAX_PIXELS", "OCR_TIMEOUT_SECONDS", "OCR_AUTO_APPROVAL_MIN_RUNS",
             "OCR_MIN_WORD_CONFIDENCE")

def settings_snapshot():
    from copy import deepcopy
    values = {key: deepcopy(getattr(settings, key)) for key in _REQUIRED}
    values.update({key: deepcopy(getattr(settings, key, default))
                   for key, default in _WORKER_DEFAULTS.items()})
    return values

def initialize_worker(values, use_library=False):
    # Spawned processes must not initialize the ORM, Celery, or shared log files.
    if not settings.configured:
        settings.configure(**values)
    else:
        for key, value in values.items():
            if getattr(settings, key, None) != value:
                raise RuntimeError(f"Worker setting differs from parent: {key}")
    # One thread per worker: the pool already uses the processor's cores, and
    # Tesseract's own threads would only compete with it.
    os.environ.setdefault("OMP_THREAD_LIMIT", "1")
    if use_library:
        native.enable(settings.TESSERACT_CMD)

def read_serial_task(source_path, page_index):
    """Fast serial proposal for one page; any problem means "not read"."""
    try:
        with fitz.open(source_path) as source:
            return read_invoice_serial(source.load_page(page_index))
    except Exception:
        logger.warning("FAST_SERIAL_FAILED page=%s", page_index + 1, exc_info=True)
        return FastRead()


def read_pass_task(source_path, page_index, dpi, psm, profile):
    """One full-page reading of a page whose readings are shared between workers."""
    with fitz.open(source_path) as source:
        image = render_page_image(source.load_page(page_index), dpi=dpi, max_pixels=settings.OCR_MAX_PIXELS)
    return recognize_image(image, dpi=dpi, psm=psm, profile=profile)


def recognize_task(source_path, page_index, source_hash, header_only=False, ready=None):
    if header_only:
        cached = read_cached_page(source_hash, page_index)
        if cached is not None:
            return cached
        with fitz.open(source_path) as source:
            page = source.load_page(page_index)
            result = recognize_invoice_header(page)
            if result is None:
                from engines.ocr.recognition import _append_candidates
                text = page.get_text("text") or ""
                candidates = []
                _append_candidates(candidates, text, "pdf_text", "pdf_text", 100.0)
                return RecognitionBundle(text, (), tuple(candidates)), text, False
            bundle, text = result
            return bundle, text, False
    return _recognize_page_from_source(source_path, page_index, source_hash, ready)
