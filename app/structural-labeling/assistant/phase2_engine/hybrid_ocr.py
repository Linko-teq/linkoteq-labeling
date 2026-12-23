"""Conservative routing across native PDF text and raster OCR evidence.

The router preserves each backend's immutable OCRResult and observation IDs.
It never merges duplicate-looking text, upgrades partial evidence to observed
facts, or shares cache entries between purposes, tenants, or projects.
"""
from dataclasses import dataclass
from typing import Callable, Literal

from .shared_ocr import OCRRequest, OCRResult, OCRSpan, RequestLocalOCR


RasterPresence = Literal["present", "absent", "unknown"]
RouteReason = Literal[
    "native-only",
    "native-empty",
    "native-partial",
    "visible-raster",
    "raster-visibility-unknown",
]


@dataclass(frozen=True)
class RoutedOCRSpan:
    channel: Literal["native", "raster"]
    observation_id: str
    span: OCRSpan


@dataclass(frozen=True)
class HybridOCRResult:
    native: OCRResult
    raster: OCRResult | None
    route_reason: RouteReason
    raster_required: bool

    def __post_init__(self):
        if not isinstance(self.native, OCRResult):
            raise ValueError("invalid native OCR result")
        if self.raster is not None:
            if not isinstance(self.raster, OCRResult):
                raise ValueError("invalid raster OCR result")
            _validate_same_scope(self.native.request, self.raster.request)
        if self.raster_required != (self.route_reason != "native-only"):
            raise ValueError("inconsistent hybrid OCR route")

    @property
    def coverage(self) -> Literal["complete", "partial"]:
        if self.raster_required and self.raster is None:
            return "partial"
        results = (self.native,) if self.raster is None else (self.native, self.raster)
        return "complete" if all(result.coverage == "complete" for result in results) else "partial"

    @property
    def evidence(self) -> tuple[RoutedOCRSpan, ...]:
        routed = [
            RoutedOCRSpan("native", self.native.observation_id(index), span)
            for index, span in enumerate(self.native.spans)
        ]
        if self.raster is not None:
            routed.extend(
                RoutedOCRSpan("raster", self.raster.observation_id(index), span)
                for index, span in enumerate(self.raster.spans)
            )
        return tuple(routed)


def _validate_same_scope(native: OCRRequest, raster: OCRRequest) -> None:
    fields = (
        "tenant_id", "project_id", "purpose", "source_id", "source_sha256",
        "page_index", "policy_version",
    )
    if any(getattr(native, field) != getattr(raster, field) for field in fields):
        raise ValueError("hybrid OCR request scope mismatch")


class HybridOCRRouter:
    """Run native text first and invoke raster OCR only when evidence requires it.

    A complete non-empty native result is sufficient only when the caller's
    independently validated page probe reports no visible raster. Empty or
    partial native evidence never proves that the page contains no text.
    """

    def __init__(self, native: RequestLocalOCR, raster: RequestLocalOCR | None = None):
        if not isinstance(native, RequestLocalOCR):
            raise ValueError("invalid native OCR runner")
        if raster is not None and not isinstance(raster, RequestLocalOCR):
            raise ValueError("invalid raster OCR runner")
        self._native = native
        self._raster = raster

    def run(
        self,
        native_request: OCRRequest,
        *,
        authorize: Callable[[OCRRequest], bool],
        raster_presence: Callable[[OCRRequest], RasterPresence],
        raster_request: OCRRequest | None = None,
    ) -> HybridOCRResult:
        native = self._native.run(native_request, authorize=authorize)
        presence = raster_presence(native_request)
        if presence not in ("present", "absent", "unknown"):
            raise ValueError("invalid raster presence result")

        if presence == "present":
            reason: RouteReason = "visible-raster"
        elif presence == "unknown":
            reason = "raster-visibility-unknown"
        elif native.coverage == "partial":
            reason = "native-partial"
        elif not native.spans:
            reason = "native-empty"
        else:
            return HybridOCRResult(native, None, "native-only", False)

        if self._raster is None or raster_request is None:
            return HybridOCRResult(native, None, reason, True)
        _validate_same_scope(native_request, raster_request)
        raster = self._raster.run(raster_request, authorize=authorize)
        return HybridOCRResult(native, raster, reason, True)
