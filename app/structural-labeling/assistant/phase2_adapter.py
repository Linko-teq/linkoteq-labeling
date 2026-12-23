"""Adapter from the existing free labeling worker to the pinned Phase 2 engine."""
from __future__ import annotations

from hashlib import sha256
import json

from phase2_engine.cross_drawing import CrossDrawingIndex
from phase2_engine.hybrid_ocr import HybridOCRResult
from phase2_engine.shared_engine import SharedEngineScope, run_shared_engine
from phase2_engine.shared_ocr import OCRRequest, OCRResult, OCRSpan


ENGINE_COMMIT = "f110ae071a6008150ecc7ea16574294eeb27d948"
CONFIG_SHA256 = sha256(b"linkoteq-phase2-labeling-adapter-v1").hexdigest()


def _hash_json(value: object) -> str:
    return sha256(json.dumps(value, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def evaluate_phase2(page, *, transform: dict, project_group_id: str, source_id: str,
                    page_index: int) -> dict[str, object]:
    if not project_group_id or not source_id:
        raise ValueError("phase2_scope_required")
    spans = tuple(
        OCRSpan(text, (box.x, box.y, box.width, box.height, box.rotation))
        for text, box in page.ocr_groups
        if text and box.inside(page.width, page.height)
    )
    coverage = "complete" if spans else "partial"
    request = OCRRequest(
        "linkoteq-structural-labeling",
        project_group_id,
        "internal-labeling",
        source_id,
        page.sha256,
        page_index,
        "whole-page",
        sha256(page.image.tobytes()).hexdigest(),
        _hash_json(transform),
        "native-pdf-text-v1",
        CONFIG_SHA256,
        "phase2-shared-engine-v1",
    )
    native = OCRResult(request, spans, coverage)
    if spans:
        hybrid = HybridOCRResult(native, None, "native-only", False)
    else:
        hybrid = HybridOCRResult(native, None, "native-partial", True)
    references = CrossDrawingIndex(source_id, project_group_id, ())
    result = run_shared_engine(
        scope=SharedEngineScope(
            request.tenant_id,
            request.project_id,
            source_id,
            project_group_id,
            request.purpose,
        ),
        ocr_results=(hybrid,),
        references=references,
    )
    return {
        "status": result.status,
        "ocr_route": hybrid.route_reason,
        "ocr_coverage": hybrid.coverage,
        "evidence_count": len(hybrid.evidence),
        "engine_commit": ENGINE_COMMIT,
    }
