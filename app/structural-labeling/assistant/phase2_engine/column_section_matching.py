"""Conservative column/section correlation across reviewed drawing references.

Exact reviewed location keys and confirmed cross-drawing links may correlate
evidence. A match never creates a column member, vertical extent, or Core data.
"""
from dataclasses import dataclass
from math import isfinite
from typing import Literal, Sequence

from .cross_drawing import CrossDrawingIndex, PageRef


MatchStatus = Literal["auto-accepted", "review-required"]
LocationReviewState = Literal["review-required", "human-confirmed", "human-corrected"]


class ColumnSectionMatchError(ValueError):
    pass


def _identity(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise ColumnSectionMatchError(f"{label} must be a stable non-empty identity")


@dataclass(frozen=True)
class ColumnSectionObservation:
    id: str
    page: PageRef
    column_evidence_id: str
    location_key: str
    location_review_state: LocationReviewState
    section_core_id: str | None
    section_candidate_ids: tuple[str, ...]
    confidence: float
    provenance_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _identity(self.id, "observation id")
        if not isinstance(self.page, PageRef):
            raise ColumnSectionMatchError("observation page must be a PageRef")
        _identity(self.column_evidence_id, "column evidence id")
        _identity(self.location_key, "location key")
        if self.location_review_state not in (
            "review-required", "human-confirmed", "human-corrected",
        ):
            raise ColumnSectionMatchError("invalid location review state")
        if self.section_core_id is not None:
            _identity(self.section_core_id, "section Core id")
        for values, label in (
            (self.section_candidate_ids, "section candidate ids"),
            (self.provenance_ids, "provenance ids"),
        ):
            if not isinstance(values, tuple) or not values or len(values) > 64:
                raise ColumnSectionMatchError(f"{label} must be bounded and non-empty")
            for value in values:
                _identity(value, label)
            if len(values) != len(set(values)):
                raise ColumnSectionMatchError(f"duplicate {label}")
        if type(self.confidence) not in (int, float) or not isfinite(self.confidence) \
                or not 0 <= self.confidence <= 1:
            raise ColumnSectionMatchError("confidence must be finite and between 0 and 1")


@dataclass(frozen=True)
class ColumnSectionMatch:
    observation_ids: tuple[str, ...]
    location_key: str | None
    section_core_id: str | None
    status: MatchStatus
    reasons: tuple[str, ...]

    @property
    def can_create_vertical_member(self) -> bool:
        return False


def _confirmed_pages(index: CrossDrawingIndex, start: PageRef) -> set[PageRef]:
    reached, pending = {start}, [start]
    while pending:
        page = pending.pop()
        for reference in index.confirmed_for(page):
            other = reference.target if reference.origin == page else reference.origin
            if other not in reached:
                reached.add(other)
                pending.append(other)
    return reached


def match_column_sections(
    observations: Sequence[ColumnSectionObservation],
    *,
    references: CrossDrawingIndex,
    min_confidence: float = .90,
) -> ColumnSectionMatch:
    """Correlate reviewed observations without inferring geometry or continuity."""
    if isinstance(observations, (str, bytes)) or not isinstance(references, CrossDrawingIndex):
        raise ColumnSectionMatchError("invalid column/section matching input")
    rows = tuple(observations)
    if len(rows) < 2 or not all(isinstance(row, ColumnSectionObservation) for row in rows):
        raise ColumnSectionMatchError("matching requires at least two observations")
    if type(min_confidence) not in (int, float) or not 0 <= min_confidence <= 1:
        raise ColumnSectionMatchError("invalid confidence threshold")
    ids = tuple(sorted(row.id for row in rows))
    if len(ids) != len(set(ids)):
        raise ColumnSectionMatchError("duplicate observation ids")

    reasons = []
    pages = {row.page for row in rows}
    if len(pages) < 2:
        reasons.append("observations do not span distinct drawing pages")
    elif not pages.issubset(_confirmed_pages(references, rows[0].page)):
        reasons.append("drawing pages lack confirmed cross-drawing connectivity")

    location_keys = {row.location_key for row in rows}
    location_key = next(iter(location_keys)) if len(location_keys) == 1 else None
    if location_key is None:
        reasons.append("conflicting reviewed location keys")
    if any(row.location_review_state == "review-required" for row in rows):
        reasons.append("location association requires human review")

    if any(row.confidence < min_confidence for row in rows):
        reasons.append("column/section evidence is below the confidence threshold")
    section_ids = {row.section_core_id for row in rows if row.section_core_id is not None}
    missing_section = any(row.section_core_id is None for row in rows)
    section_core_id = next(iter(section_ids)) if len(section_ids) == 1 and not missing_section else None
    if missing_section:
        reasons.append("one or more observations lack a resolved section reference")
    elif len(section_ids) != 1:
        reasons.append("conflicting section references")

    status: MatchStatus = "review-required" if reasons else "auto-accepted"
    return ColumnSectionMatch(ids, location_key, section_core_id, status, tuple(reasons))
