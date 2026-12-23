"""Resolve reviewed level evidence without inventing building geometry.

Only explicit visible annotations or recorded human decisions may be grouped.
The result is contextual evidence, never a Core level or member extent.
"""
from dataclasses import dataclass
from math import isfinite
from typing import Literal, Sequence

from .cross_drawing import CrossDrawingIndex, PageRef


LevelEvidenceType = Literal[
    "visible-level-marker", "visible-elevation-text", "visible-vertical-dimension",
    "human-confirmed-context",
]
LevelReviewState = Literal["review-required", "human-confirmed", "human-corrected"]
LevelResolutionStatus = Literal["evidence-resolved", "review-required"]


class BuildingLevelError(ValueError):
    pass


def _identity(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise BuildingLevelError(f"{label} must be a stable non-empty identity")


def _measurement(value: float | None, label: str, *, allow_negative: bool = False) -> None:
    if value is not None and (
        type(value) not in (int, float) or not isfinite(value)
        or (not allow_negative and value < 0)
    ):
        qualifier = "finite" if allow_negative else "finite non-negative"
        raise BuildingLevelError(f"{label} must be a {qualifier} measurement")


@dataclass(frozen=True)
class BuildingLevelObservation:
    id: str
    page: PageRef
    level_key: str
    display_name: str
    evidence_type: LevelEvidenceType
    review_state: LevelReviewState
    elevation: float | None
    height_above_previous: float | None
    unit: str | None
    confidence: float
    provenance_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        _identity(self.id, "observation id")
        if not isinstance(self.page, PageRef):
            raise BuildingLevelError("observation page must be a PageRef")
        _identity(self.level_key, "level key")
        _identity(self.display_name, "display name")
        if self.evidence_type not in (
            "visible-level-marker", "visible-elevation-text",
            "visible-vertical-dimension", "human-confirmed-context",
        ):
            raise BuildingLevelError("unsupported level evidence type")
        if self.review_state not in (
            "review-required", "human-confirmed", "human-corrected",
        ):
            raise BuildingLevelError("invalid level review state")
        _measurement(self.elevation, "elevation", allow_negative=True)
        _measurement(self.height_above_previous, "height")
        if self.unit is not None:
            _identity(self.unit, "measurement unit")
        if (self.elevation is not None or self.height_above_previous is not None) \
                and self.unit is None:
            raise BuildingLevelError("measured level evidence requires an explicit unit")
        if type(self.confidence) not in (int, float) or not isfinite(self.confidence) \
                or not 0 <= self.confidence <= 1:
            raise BuildingLevelError("confidence must be finite and between 0 and 1")
        if not isinstance(self.provenance_ids, tuple) or not self.provenance_ids \
                or len(self.provenance_ids) > 64:
            raise BuildingLevelError("level evidence requires bounded provenance")
        for value in self.provenance_ids:
            _identity(value, "provenance id")
        if len(self.provenance_ids) != len(set(self.provenance_ids)):
            raise BuildingLevelError("duplicate provenance ids")


@dataclass(frozen=True)
class BuildingLevelResolution:
    observation_ids: tuple[str, ...]
    level_key: str | None
    display_name: str | None
    elevation: float | None
    height_above_previous: float | None
    unit: str | None
    status: LevelResolutionStatus
    reasons: tuple[str, ...]

    @property
    def can_write_core(self) -> bool:
        return False

    @property
    def can_create_vertical_extent(self) -> bool:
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


def _unanimous(values: Sequence[object | None]) -> object | None:
    present = {value for value in values if value is not None}
    return next(iter(present)) if len(present) == 1 else None


def resolve_building_level(
    observations: Sequence[BuildingLevelObservation], *,
    references: CrossDrawingIndex, min_confidence: float = .90,
) -> BuildingLevelResolution:
    """Group explicit reviewed evidence; never infer a missing level or height."""
    if isinstance(observations, (str, bytes)) or not isinstance(references, CrossDrawingIndex):
        raise BuildingLevelError("invalid building-level input")
    rows = tuple(observations)
    if not rows or not all(isinstance(row, BuildingLevelObservation) for row in rows):
        raise BuildingLevelError("at least one building-level observation is required")
    if type(min_confidence) not in (int, float) or not 0 <= min_confidence <= 1:
        raise BuildingLevelError("invalid confidence threshold")
    ids = tuple(sorted(row.id for row in rows))
    if len(ids) != len(set(ids)):
        raise BuildingLevelError("duplicate observation ids")

    reasons = []
    pages = {row.page for row in rows}
    if len(pages) > 1 and not pages.issubset(_confirmed_pages(references, rows[0].page)):
        reasons.append("drawing pages lack confirmed cross-drawing connectivity")
    if any(row.review_state == "review-required" for row in rows):
        reasons.append("level association requires human review")
    if any(row.confidence < min_confidence for row in rows):
        reasons.append("level evidence is below the confidence threshold")

    keys = {row.level_key for row in rows}
    level_key = next(iter(keys)) if len(keys) == 1 else None
    if level_key is None:
        reasons.append("conflicting reviewed level keys")
    names = {row.display_name for row in rows}
    display_name = next(iter(names)) if len(names) == 1 else None
    if display_name is None:
        reasons.append("conflicting reviewed level names")

    units = {row.unit for row in rows if row.unit is not None}
    unit = next(iter(units)) if len(units) == 1 else None
    if len(units) > 1:
        reasons.append("conflicting measurement units")
    elevation = _unanimous([row.elevation for row in rows])
    heights = [row.height_above_previous for row in rows]
    height = _unanimous(heights)
    if len({row.elevation for row in rows if row.elevation is not None}) > 1:
        reasons.append("conflicting visible elevations")
    if len({value for value in heights if value is not None}) > 1:
        reasons.append("conflicting visible level heights")

    status: LevelResolutionStatus = "review-required" if reasons else "evidence-resolved"
    return BuildingLevelResolution(
        ids, level_key, display_name, elevation, height, unit, status, tuple(reasons),
    )
