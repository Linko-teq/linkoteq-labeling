"""Request-scoped integration boundary for shared drawing intelligence.

The engine composes OCR evidence and reviewed contextual resolvers. It returns
an immutable evidence bundle; it does not create geometry or write Core data.
"""
from dataclasses import dataclass
from typing import Literal, Sequence

from .building_levels import (
    BuildingLevelObservation, BuildingLevelResolution, resolve_building_level,
)
from .column_section_matching import (
    ColumnSectionMatch, ColumnSectionObservation, match_column_sections,
)
from .cross_drawing import CrossDrawingIndex
from .hybrid_ocr import HybridOCRResult


EngineStatus = Literal["evidence-ready", "review-required"]


class SharedEngineError(ValueError):
    pass


def _identity(value: str, label: str) -> None:
    if not isinstance(value, str) or not value.strip() or len(value) > 256:
        raise SharedEngineError(f"{label} must be a stable non-empty identity")


@dataclass(frozen=True)
class SharedEngineScope:
    tenant_id: str
    project_id: str
    source_set_id: str
    project_group_id: str
    purpose: Literal["internal-labeling", "customer-pdf-to-model"]

    def __post_init__(self) -> None:
        for value, label in (
            (self.tenant_id, "tenant id"),
            (self.project_id, "project id"),
            (self.source_set_id, "source set id"),
            (self.project_group_id, "project group id"),
        ):
            _identity(value, label)
        if self.purpose not in ("internal-labeling", "customer-pdf-to-model"):
            raise SharedEngineError("invalid shared-engine purpose")


@dataclass(frozen=True)
class SharedEngineResult:
    scope: SharedEngineScope
    ocr_results: tuple[HybridOCRResult, ...]
    column_section_matches: tuple[ColumnSectionMatch, ...]
    building_levels: tuple[BuildingLevelResolution, ...]
    status: EngineStatus
    reasons: tuple[str, ...]

    @property
    def can_write_core(self) -> bool:
        return False

    @property
    def can_create_geometry(self) -> bool:
        return False


def run_shared_engine(
    *,
    scope: SharedEngineScope,
    ocr_results: Sequence[HybridOCRResult],
    references: CrossDrawingIndex,
    column_groups: Sequence[Sequence[ColumnSectionObservation]] = (),
    level_groups: Sequence[Sequence[BuildingLevelObservation]] = (),
) -> SharedEngineResult:
    """Compose existing evidence gates without upgrading evidence to facts."""
    if not isinstance(scope, SharedEngineScope) or not isinstance(references, CrossDrawingIndex):
        raise SharedEngineError("invalid shared-engine input")
    if (references.source_set_id != scope.source_set_id
            or references.project_group_id != scope.project_group_id):
        raise SharedEngineError("cross-drawing scope isolation violation")
    if isinstance(ocr_results, (str, bytes)):
        raise SharedEngineError("invalid OCR result sequence")
    routed = tuple(ocr_results)
    if not routed or not all(isinstance(item, HybridOCRResult) for item in routed):
        raise SharedEngineError("at least one hybrid OCR result is required")
    request_keys = set()
    for item in routed:
        request = item.native.request
        if (request.tenant_id != scope.tenant_id or request.project_id != scope.project_id
                or request.purpose != scope.purpose):
            raise SharedEngineError("OCR scope isolation violation")
        if request.key in request_keys:
            raise SharedEngineError("duplicate OCR request identity")
        request_keys.add(request.key)

    try:
        matches = tuple(
            match_column_sections(group, references=references) for group in column_groups
        )
        levels = tuple(
            resolve_building_level(group, references=references) for group in level_groups
        )
    except (TypeError, ValueError) as error:
        raise SharedEngineError("invalid contextual evidence group") from error

    reasons = []
    if any(item.coverage == "partial" for item in routed):
        reasons.append("one or more OCR routes have partial coverage")
    if any(item.status == "review-required" for item in matches):
        reasons.append("one or more column/section matches require review")
    if any(item.status == "review-required" for item in levels):
        reasons.append("one or more building-level resolutions require review")
    status: EngineStatus = "review-required" if reasons else "evidence-ready"
    return SharedEngineResult(scope, routed, matches, levels, status, tuple(reasons))
