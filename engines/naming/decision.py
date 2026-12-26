from __future__ import annotations

from dataclasses import dataclass
import math
import re
from typing import Iterable

from .extraction import is_vat_field, looks_like_vat_registration
from .normalization import normalize_number


@dataclass(frozen=True)
class CandidateEvidence:
    value: str
    source: str
    run_key: str
    confidence: float | None = None
    field_key: str = ""


@dataclass(frozen=True)
class NamingDecision:
    accepted: bool
    value: str
    reason: str
    agreement_count: int
    observed_values: tuple[str, ...]


def _dpi_from_run_key(run_key: str) -> int | None:
    parts = run_key.split(":")
    candidate = (
        parts[1]
        if len(parts) > 1 and parts[0].lower() == "tesseract"
        else parts[0]
    )
    return int(candidate) if candidate.isdigit() else None


def _semantic_field_key(field_key: str) -> str:
    """Collapse OCR label aliases that point to the same business field."""
    aliases = {
        "invoice_number": "invoice_identifier",
        "purchase_invoice_number": "invoice_identifier",
        "sales_invoice_number": "invoice_identifier",
        "tax_invoice_number": "invoice_identifier",
        "invoice_serial": "invoice_identifier",
    }
    return aliases.get(field_key or "", field_key or "")


def _full_page_runs(items: list[CandidateEvidence], value: str) -> dict[str, CandidateEvidence]:
    by_run: dict[str, CandidateEvidence] = {}
    for item in items:
        if item.value != value or item.source != "tesseract" or "label_focus" in item.run_key.lower():
            continue
        if _dpi_from_run_key(item.run_key) is None:
            continue
        previous = by_run.get(item.run_key)
        if previous is None or (item.confidence or 0) > (previous.confidence or 0):
            by_run[item.run_key] = item
    return by_run


def _distinct_dpis(run_keys: Iterable[str]) -> set[int]:
    return {dpi for key in run_keys if (dpi := _dpi_from_run_key(key)) is not None}


def _dominant_cross_dpi_decision(
    support_items: list[CandidateEvidence], selected_value: str,
    minimum_ocr_runs: int, minimum_distinct_dpis: int,
    minimum_confidence: float,
) -> NamingDecision | None:
    """Accept only when one strong identifier clearly dominates weak OCR outliers.

    Requirements: >=3 full-page configurations across >=2 DPIs, strong support
    on >=2 DPIs, a >=12-point median-confidence margin over every weak competitor,
    and no competing strong read. This fixes two faint false readings repeatedly
    vetoing a four-run high-confidence winner without weakening strict conflicts.
    """
    winner_runs = _full_page_runs(support_items, selected_value)
    winner_dpis = _distinct_dpis(winner_runs)
    strong_winner = [
        item for item in winner_runs.values()
        if item.confidence is not None and float(item.confidence) >= minimum_confidence
    ]
    strong_dpis = _distinct_dpis(item.run_key for item in strong_winner)
    required_runs = max(3, minimum_ocr_runs)
    required_dpis = max(2, minimum_distinct_dpis)
    if len(winner_runs) < required_runs or len(winner_dpis) < required_dpis or len(strong_dpis) < required_dpis:
        return None
    winner_conf = sorted(float(item.confidence) for item in winner_runs.values() if item.confidence is not None)
    if not winner_conf:
        return None
    winner_median = winner_conf[len(winner_conf) // 2]

    competitors = {item.value for item in support_items if item.value != selected_value}
    worst_gap = float("inf")
    for other in competitors:
        other_items = [item for item in support_items if item.value == other]
        # A strong competing read always remains a hard conflict.
        if any(item.source == "pdf_text" or (item.confidence is not None and float(item.confidence) >= minimum_confidence) for item in other_items):
            return None
        other_runs = _full_page_runs(support_items, other)
        # A weak value seen in more than two full-page configurations may be a
        # genuine competing number; do not suppress it as a simple OCR outlier.
        if len(other_runs) > 2:
            return None
        other_conf = [float(item.confidence) for item in other_runs.values() if item.confidence is not None]
        if not other_conf:
            return None
        gap = winner_median - max(other_conf)
        worst_gap = min(worst_gap, gap)
    if competitors and worst_gap < 12.0:
        return None
    return NamingDecision(
        True, selected_value, "dominant_cross_dpi_consensus",
        len(winner_runs), tuple(sorted({selected_value, *competitors})),
    )


def _decide_unscored_consensus(
    items: list[CandidateEvidence],
    minimum_ocr_runs: int,
    minimum_distinct_dpis: int,
) -> NamingDecision | None:
    """Conservative fallback for unanimous OCR candidates without word confidence.

    Requires at least three distinct full-page OCR configurations, two DPIs,
    one non-empty field key, and no competing identifier value.
    """
    if not items or not all(
        item.source in {"tesseract", "pdf_text"}
        and (item.source == "pdf_text" or item.confidence is None)
        for item in items
    ):
        return None

    field_keys = {_semantic_field_key(item.field_key) for item in items}
    if len(field_keys) != 1 or not next(iter(field_keys)):
        return None

    values = sorted({item.value for item in items})
    if len(values) > 1:
        return NamingDecision(
            False, "", "conflicting_candidates", 0, tuple(values)
        )

    selected_value = values[0]
    runs: dict[str, CandidateEvidence] = {}

    for item in items:
        run_key = item.run_key or ""

        if "label_focus" in run_key.lower():
            continue

        if _dpi_from_run_key(run_key) is None:
            continue

        # Identical OCR configurations count only once.
        runs.setdefault(run_key, item)

    distinct_dpis = {
        dpi
        for run_key in runs
        if (dpi := _dpi_from_run_key(run_key)) is not None
    }

    required_runs = max(3, minimum_ocr_runs)
    required_dpis = max(2, minimum_distinct_dpis)

    if len(runs) >= required_runs and len(distinct_dpis) >= required_dpis:
        return NamingDecision(
            True,
            selected_value,
            "unscored_unanimous_cross_dpi_consensus",
            len(runs),
            (selected_value,),
        )

    return NamingDecision(
        False,
        "",
        "insufficient_independent_evidence",
        len(runs),
        (selected_value,),
    )


def _decide_medium_consensus(
    support_items: list[CandidateEvidence],
    minimum_ocr_runs: int,
    minimum_distinct_dpis: int,
) -> NamingDecision | None:
    """Approve a unanimous medium-confidence identifier after three full-page runs.

    This tier is deliberately stricter than the usual strong+support rule: all
    supported primary candidates must show one value and one field, and at
    least three distinct Tesseract configurations must span two DPIs. A single
    competing supported value blocks this tier.
    """
    values = {item.value for item in support_items}
    field_keys = {_semantic_field_key(item.field_key) for item in support_items}
    if len(values) != 1 or len(field_keys) != 1 or not next(iter(field_keys), ""):
        return None

    selected_value = next(iter(values))
    runs: dict[str, CandidateEvidence] = {}
    for item in support_items:
        if item.source != "tesseract" or "label_focus" in item.run_key.lower():
            continue
        if _dpi_from_run_key(item.run_key) is None:
            continue
        runs.setdefault(item.run_key, item)

    dpis = {
        dpi
        for run_key in runs
        if (dpi := _dpi_from_run_key(run_key)) is not None
    }
    required_runs = max(3, minimum_ocr_runs)
    required_dpis = max(2, minimum_distinct_dpis)
    if len(runs) >= required_runs and len(dpis) >= required_dpis:
        return NamingDecision(
            True,
            selected_value,
            "three_run_medium_cross_dpi_consensus",
            len(runs),
            (selected_value,),
        )
    return None


def _decide_full_page_number(
    evidence: Iterable[CandidateEvidence],
    minimum_ocr_runs: int = 2,
    minimum_confidence: float = 0.0,
    support_confidence: float | None = None,
    minimum_distinct_dpis: int = 2,
) -> NamingDecision:
    """Approve only a repeated labelled identifier with at least one strong read.

    ``support_confidence`` admits useful medium-quality reads into the evidence
    pool. ``minimum_confidence`` is the stronger threshold: at least one read
    of the selected value must reach it. A competing value still forces review
    when it is strong itself or appears in two independent configurations.
    A single medium-confidence OCR artefact cannot veto two agreeing reads.
    """
    original_items = [item for item in evidence if item.value]
    vat_values = {normalize_number(item.value) for item in original_items if is_vat_field(item.field_key)}
    items = [item for item in original_items
             if not is_vat_field(item.field_key)
             and normalize_number(item.value) not in vat_values
             and not looks_like_vat_registration(item.value)]
    all_values = tuple(sorted({item.value for item in items}))
    if not items:
        return NamingDecision(False, "", "no_labelled_number", 0, ())

    support_threshold = minimum_confidence if support_confidence is None else support_confidence
    support_items = [
        item for item in items
        if item.source == "pdf_text"
        or support_threshold <= 0
        or (item.confidence is not None and item.confidence >= support_threshold)
    ]
    if not support_items:
        consensus = _decide_unscored_consensus(
            items,
            minimum_ocr_runs=minimum_ocr_runs,
            minimum_distinct_dpis=minimum_distinct_dpis,
        )
        if consensus is not None:
            return consensus

        return NamingDecision(
            False, "", "low_confidence_evidence", 0, all_values
        )

    # Matching digits must still belong to one business identifier family.
    # Invoice aliases are normalized together, but journal, return, document,
    # VAT/account and other unrelated fields are never allowed to corroborate
    # one another merely because their numeric values happen to match.
    supported_field_families = {
        _semantic_field_key(item.field_key)
        for item in support_items
        if item.field_key
    }
    if len(supported_field_families) > 1:
        return NamingDecision(False, "", "conflicting_candidates", 0, all_values)

    strong_items = [
        item for item in support_items
        if item.source == "pdf_text"
        or (minimum_confidence <= 0 or (item.confidence is not None and item.confidence >= minimum_confidence))
    ]
    strong_values = {item.value for item in strong_items}
    if len(strong_values) > 1:
        return NamingDecision(False, "", "conflicting_candidates", 0, tuple(sorted(strong_values)))
    if not strong_values:
        medium_consensus = _decide_medium_consensus(
            support_items,
            minimum_ocr_runs=minimum_ocr_runs,
            minimum_distinct_dpis=minimum_distinct_dpis,
        )
        if medium_consensus is not None:
            return medium_consensus
        supported_values = {item.value for item in support_items}
        if len(supported_values) > 1:
            return NamingDecision(
                False, "", "conflicting_candidates", 0,
                tuple(sorted(supported_values)),
            )
        return NamingDecision(False, "", "low_confidence_evidence", 0, all_values)

    selected_value = next(iter(strong_values))

    selected_runs = _full_page_runs(support_items, selected_value)
    selected_dpis = _distinct_dpis(selected_runs)
    pdf_text_agreement = any(
        item.source == "pdf_text" and item.value == selected_value
        for item in support_items
    )

    # A competing value is not ignored when it has strong support or is
    # independently repeated. Only a lone medium-quality outlier is treated
    # as OCR noise.
    for other_value in {item.value for item in support_items if item.value != selected_value}:
        other_items = [item for item in support_items if item.value == other_value]
        other_strong = any(
            item.source == "pdf_text"
            or (minimum_confidence <= 0 or (item.confidence is not None and item.confidence >= minimum_confidence))
            for item in other_items
        )
        if other_strong:
            return NamingDecision(False, "", "conflicting_candidates", 0, tuple(sorted({selected_value, other_value})))

    # A repeated but substantially weaker competitor can be dismissed only
    # under the explicit dominant-consensus tier. No strong conflict is ignored.
    has_repeated_weak_competitor = any(
        len(_full_page_runs(support_items, value)) >= 2
        for value in {item.value for item in support_items if item.value != selected_value}
    )
    if has_repeated_weak_competitor:
        dominant = _dominant_cross_dpi_decision(
            support_items, selected_value, minimum_ocr_runs,
            minimum_distinct_dpis, minimum_confidence,
        )
        if dominant is not None:
            return dominant
        return NamingDecision(False, "", "conflicting_candidates", 0, all_values)

    required_runs = max(1, minimum_ocr_runs)
    required_dpis = max(1, minimum_distinct_dpis)
    if len(selected_runs) >= required_runs and len(selected_dpis) >= required_dpis:
        return NamingDecision(True, selected_value, "strong_read_with_independent_support", len(selected_runs), (selected_value,))
    if pdf_text_agreement and selected_runs:
        return NamingDecision(True, selected_value, "pdf_text_and_ocr_agreement", len(selected_runs) + 1, (selected_value,))

    has_weak_support = minimum_confidence > 0 and any(
        item.source == "tesseract"
        and item.value == selected_value
        and (item.confidence is None or item.confidence < minimum_confidence)
        for item in items
    )
    reason = "low_confidence_evidence" if has_weak_support and len(selected_runs) < required_runs else "insufficient_independent_evidence"
    return NamingDecision(False, "", reason, len(selected_runs), all_values or (selected_value,))


def _decide_legacy_number(
    evidence: Iterable[CandidateEvidence],
    minimum_ocr_runs: int = 2,
    minimum_confidence: float = 0.0,
    support_confidence: float | None = None,
    minimum_distinct_dpis: int = 2,
) -> NamingDecision:
    """Preserve existing rules; allow a stricter, geometry-anchored serial tier.

    The serial focus reads are generated only by recognition._serial_field_attempts
    and must never count as full-page evidence in the existing approval tiers.
    """
    rows = list(evidence)
    focus = [r for r in rows if r.run_key.endswith(":serial_field_focus")]
    ordinary = [r for r in rows if not r.run_key.endswith(":serial_field_focus")]
    base = _decide_full_page_number(ordinary, minimum_ocr_runs, minimum_confidence,
                                    support_confidence, minimum_distinct_dpis)
    if base.accepted or base.reason not in {
        "low_confidence_evidence", "insufficient_independent_evidence"
    } or not focus:
        return base
    # At least one original, scored, exact serial word and two independently
    # rasterized field reads, across two DPIs; no weakened confidence threshold.
    def scored(r, threshold):
        return r.confidence is not None and math.isfinite(r.confidence) and threshold <= r.confidence <= 100
    threshold = minimum_confidence if support_confidence is None else support_confidence
    support_floor = max(50, threshold)
    strong_floor = max(80, minimum_confidence)
    if len(focus) != 2 or any(r.source != "tesseract" or r.field_key != "invoice_serial"
                            or not re.fullmatch(r"tesseract:[0-9]+:7:serial_field_focus",r.run_key)
                            or not scored(r,support_floor) for r in focus):
        return base
    if len({r.value for r in focus}) != 1 or len(_distinct_dpis(r.run_key for r in focus)) != 2:
        return base
    value = focus[0].value
    if not re.fullmatch(r"[0-9]{8,32}",value) or looks_like_vat_registration(value):
        return base
    if not any(scored(r,strong_floor) for r in focus):
        return base
    if any(is_vat_field(r.field_key) and normalize_number(r.value)==value for r in ordinary):
        return base
    valid = [r for r in ordinary if not is_vat_field(r.field_key)
             and not looks_like_vat_registration(r.value)]
    anchors = [r for r in _full_page_runs(valid,value).values()
               if r.field_key=="invoice_serial" and scored(r,strong_floor)]
    if not anchors:
        return base
    # True strong competitors and independently repeated supported competitors
    # cannot be bypassed even if the isolated crop agrees with the anchor.
    rivals = [r for r in valid if r.value != value and
              (r.source=="pdf_text" or scored(r,support_floor))]
    if any(r.source=="pdf_text" or scored(r,strong_floor) for r in rivals):
        return base
    if any(len(_full_page_runs(rivals,v))>=2 for v in {r.value for r in rivals}):
        return base
    if any(r.field_key and _semantic_field_key(r.field_key)!="invoice_identifier"
           for r in valid if r.source=="pdf_text" or scored(r,support_floor)):
        return base
    run_keys={r.run_key for r in (*anchors,*focus)}
    if len(run_keys)<max(3,minimum_ocr_runs) or len(_distinct_dpis(run_keys))<max(2,minimum_distinct_dpis):
        return base
    return NamingDecision(True,value,"verified_serial_field_cross_dpi",len(run_keys),
                          tuple(sorted({value,*[r.value for r in valid]})))


def decide_document_number(
    evidence: Iterable[CandidateEvidence],
    minimum_ocr_runs: int = 2,
    minimum_confidence: float = 0.0,
    support_confidence: float | None = None,
    minimum_distinct_dpis: int = 2,
) -> NamingDecision:
    """P3B: three actual same-field crops from three distinct raster DPIs.

    Each crop is emitted only after the recognition layer has independently
    located the complete label at two actual DPIs. Old naming paths remain
    unchanged. Crops cannot substitute for earlier full-page consensus.
    """
    rows=list(evidence)
    region=[r for r in rows if r.run_key.endswith(":invoice_roi_focus")]
    previous=[r for r in rows if not r.run_key.endswith((":invoice_roi_focus",":invoice_roi_header"))]
    base=_decide_legacy_number(previous,minimum_ocr_runs,minimum_confidence,
                              support_confidence,minimum_distinct_dpis)
    if base.accepted or not region:
        return base
    if base.reason not in {"conflicting_candidates","low_confidence_evidence","insufficient_independent_evidence","no_labelled_number"}:
        return base
    threshold=minimum_confidence if support_confidence is None else support_confidence
    support_floor=max(50,threshold);strong_floor=max(80,minimum_confidence)
    def scored(r,floor):
        try:
            return r.confidence is not None and math.isfinite(float(r.confidence)) and floor<=float(r.confidence)<=100
        except (TypeError,ValueError):
            return False
    if len(region)!=3 or any(r.source!="tesseract" or r.field_key not in {"invoice_serial","invoice_number"} or
                            not re.fullmatch(r"tesseract:[0-9]+:7:invoice_roi_focus",r.run_key) or
                            not scored(r,support_floor) for r in region):
        return base
    if len({r.value for r in region})!=1 or len({r.field_key for r in region})!=1:
        return base
    if len(_distinct_dpis(r.run_key for r in region))!=3 or len(region)<max(3,minimum_ocr_runs):
        return base
    if min(3,len(_distinct_dpis(r.run_key for r in region)))<max(2,minimum_distinct_dpis):
        return base
    if sum(scored(r,strong_floor) for r in region)<2:
        return base
    value=region[0].value
    if not re.fullmatch(r"[0-9]{1,32}",value) or not value.strip("0") or looks_like_vat_registration(value):
        return base
    # Long serials only; short values must come from the exact generic
    # invoice-number field verified independently in the recognition layer.
    if region[0].field_key=="invoice_serial" and len(value)<8:
        return base
    if any(is_vat_field(r.field_key) and normalize_number(r.value)==value for r in previous):
        return base
    valid=[r for r in previous if not is_vat_field(r.field_key) and not looks_like_vat_registration(r.value)]
    rivals=[r for r in valid if r.value!=value and (r.source=="pdf_text" or scored(r,support_floor))]
    if base.reason=="conflicting_candidates":
        # No tie-breaking between complete identifiers, including 2-digit
        # numbers. Rescue only a single weak, truncated full-page reading.
        # The complete value must itself be observed outside the crop.
        if len(value)<8 or not any(r.value==value and scored(r,support_floor)
                                    for r in valid):
            return base
        others=[r for r in valid if r.value!=value]
        if not others or any(
                r.source!="tesseract" or not scored(r,0)
                or _semantic_field_key(r.field_key)!="invoice_identifier"
                or not re.fullmatch(r"tesseract:[1-9][0-9]*:[0-9]+:(balanced|sharp|clean)",r.run_key)
                or not re.fullmatch(r"[0-9]+",r.value)
                or len(r.value)>=len(value)
                or not (value.startswith(r.value) or value.endswith(r.value))
                for r in others):
            return base
        if len(others)!=1:
            return base
    if any(r.source=="pdf_text" or scored(r,strong_floor) for r in rivals):
        return base
    # A supported disagreement from an existing isolated-field read is more
    # meaningful than a lone weak full-page outlier. Do not override it.
    if any(r.run_key.endswith((":serial_field_focus",":label_focus")) for r in rivals):
        return base
    if any(len(_full_page_runs(rivals,v))>=2 for v in {r.value for r in rivals}):
        return base
    if any(r.field_key and _semantic_field_key(r.field_key)!="invoice_identifier"
           for r in valid if r.source=="pdf_text" or scored(r,support_floor)):
        return base
    return NamingDecision(True,value,"verified_invoice_region_cross_dpi",3,tuple(sorted({value,*[r.value for r in valid]})))
