"""Traceable cross-drawing references without engineering inference.

References connect source pages inside one isolated project group. They do not
create levels, elevations, transforms, geometry, topology, or Core records.
"""
from dataclasses import dataclass
from math import isfinite
from typing import Literal, Sequence


DrawingRelation = Literal[
    "plan-to-section",
    "plan-to-elevation",
    "plan-to-detail",
    "plan-to-schedule",
    "related-plan",
]
ReferenceEvidence = Literal["visible-marker", "visible-title", "human-association"]
ReferenceReviewState = Literal[
    "review-required", "human-confirmed", "human-corrected", "human-rejected",
]


class CrossDrawingReferenceError(ValueError):
    pass


def _identity(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise CrossDrawingReferenceError(f"{label} must be a stable non-empty identity")


@dataclass(frozen=True)
class PageRef:
    source_id: str
    page_id: str

    def __post_init__(self) -> None:
        _identity(self.source_id, "source_id")
        _identity(self.page_id, "page_id")


@dataclass(frozen=True)
class CrossDrawingReference:
    id: str
    source_set_id: str
    project_group_id: str
    origin: PageRef
    target: PageRef
    relation: DrawingRelation
    evidence_type: ReferenceEvidence
    evidence_ids: tuple[str, ...]
    confidence: float
    review_state: ReferenceReviewState = "review-required"

    def __post_init__(self) -> None:
        for value, label in (
            (self.id, "reference id"),
            (self.source_set_id, "source_set_id"),
            (self.project_group_id, "project_group_id"),
        ):
            _identity(value, label)
        if not isinstance(self.origin, PageRef) or not isinstance(self.target, PageRef):
            raise CrossDrawingReferenceError("reference endpoints must be PageRef values")
        if self.origin == self.target:
            raise CrossDrawingReferenceError("cross-drawing reference cannot target itself")
        if self.relation not in (
            "plan-to-section", "plan-to-elevation", "plan-to-detail",
            "plan-to-schedule", "related-plan",
        ):
            raise CrossDrawingReferenceError("unsupported drawing relation")
        if self.evidence_type not in ("visible-marker", "visible-title", "human-association"):
            raise CrossDrawingReferenceError("unsupported reference evidence")
        if (not isinstance(self.evidence_ids, tuple) or not self.evidence_ids
                or len(self.evidence_ids) > 64):
            raise CrossDrawingReferenceError("reference requires bounded traceable evidence")
        for value in self.evidence_ids:
            _identity(value, "evidence id")
        if len(set(self.evidence_ids)) != len(self.evidence_ids):
            raise CrossDrawingReferenceError("duplicate reference evidence ids")
        if type(self.confidence) not in (int, float) or not isfinite(self.confidence) \
                or not 0 <= self.confidence <= 1:
            raise CrossDrawingReferenceError("confidence must be finite and between 0 and 1")
        if self.review_state not in (
            "review-required", "human-confirmed", "human-corrected", "human-rejected",
        ):
            raise CrossDrawingReferenceError("invalid reference review state")
        if self.evidence_type == "human-association" and self.review_state == "review-required":
            raise CrossDrawingReferenceError("human association requires a recorded decision")

    @property
    def usable_for_context(self) -> bool:
        return self.review_state in ("human-confirmed", "human-corrected")


@dataclass(frozen=True)
class CrossDrawingIndex:
    source_set_id: str
    project_group_id: str
    references: tuple[CrossDrawingReference, ...]

    def __post_init__(self) -> None:
        _identity(self.source_set_id, "source_set_id")
        _identity(self.project_group_id, "project_group_id")
        if not isinstance(self.references, tuple):
            raise CrossDrawingReferenceError("references must be immutable")
        ids = []
        for reference in self.references:
            if not isinstance(reference, CrossDrawingReference):
                raise CrossDrawingReferenceError("invalid cross-drawing reference")
            if (reference.source_set_id != self.source_set_id
                    or reference.project_group_id != self.project_group_id):
                raise CrossDrawingReferenceError("cross-project reference isolation violation")
            ids.append(reference.id)
        if len(ids) != len(set(ids)):
            raise CrossDrawingReferenceError("duplicate cross-drawing reference ids")

    def confirmed_for(self, page: PageRef) -> tuple[CrossDrawingReference, ...]:
        if not isinstance(page, PageRef):
            raise CrossDrawingReferenceError("page must be a PageRef")
        return tuple(
            reference for reference in self.references
            if reference.usable_for_context
            and (reference.origin == page or reference.target == page)
        )


def build_cross_drawing_index(
    references: Sequence[CrossDrawingReference], *, source_set_id: str, project_group_id: str,
) -> CrossDrawingIndex:
    if isinstance(references, (str, bytes)):
        raise CrossDrawingReferenceError("invalid reference sequence")
    return CrossDrawingIndex(source_set_id, project_group_id, tuple(references))
