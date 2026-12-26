from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable


@dataclass(frozen=True)
class OCRSignal:
    value: str
    source: str
    run_key: str


def should_stop_ocr_early(signals: Iterable[OCRSignal], minimum_ocr_runs: int = 2) -> tuple[bool, str]:
    """Decide whether additional OCR profiles can add value.

    * A conflict between contextual numbers is terminal: more votes must never
      erase that conflict, so stop and send the document to human review.
    * A single value independently read by the required number of OCR runs is
      sufficiently corroborated for the decision engine; extra DPI passes would
      add latency without changing the conservative evidence rule.
    * No/one-read results continue to the high-resolution fallback.
    """
    items = [item for item in signals if item.value]
    values = {item.value for item in items}
    if len(values) > 1:
        return True, "conflict"
    runs = {item.run_key for item in items if item.source == "tesseract"}
    if len(values) == 1 and len(runs) >= minimum_ocr_runs:
        return True, "corroborated"
    return False, "more_evidence_needed"
