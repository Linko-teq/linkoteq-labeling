"""Offline common OCR boundary for independent Studio and customer consumers.

Callers must authorize every request before invocation. This module does not
provide authentication, persistent storage, PDF parsing, or a production cache.
The backend must return source-page coordinates using an independently verified
transform. A request is scoped to one immutable region and one backend version.
"""
from dataclasses import dataclass
from hashlib import sha256
import json
from math import isfinite
from collections import OrderedDict
from typing import Callable, Literal


Purpose = Literal["internal-labeling", "customer-pdf-to-model"]


def _text(value, limit=256):
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise ValueError("invalid OCR identity or text")


def _sha(value):
    if not isinstance(value, str) or len(value) != 64 or any(c not in "0123456789abcdef" for c in value):
        raise ValueError("invalid SHA-256")


@dataclass(frozen=True)
class OCRRequest:
    tenant_id: str
    project_id: str
    purpose: Purpose
    source_id: str
    source_sha256: str
    page_index: int
    region_id: str
    region_input_sha256: str
    transform_sha256: str
    backend_version: str
    config_sha256: str
    policy_version: str

    def __post_init__(self):
        for value in (self.tenant_id, self.project_id, self.source_id, self.region_id,
                      self.backend_version, self.policy_version):
            _text(value)
        if self.purpose not in ("internal-labeling", "customer-pdf-to-model"):
            raise ValueError("invalid OCR purpose")
        if type(self.page_index) is not int or not 0 <= self.page_index < 200:
            raise ValueError("invalid page index")
        for value in (self.source_sha256, self.region_input_sha256,
                      self.transform_sha256, self.config_sha256):
            _sha(value)

    @property
    def key(self):
        return sha256(json.dumps(["ocr-evidence/v1", *vars(self).values()],
                                 ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


@dataclass(frozen=True)
class OCRSpan:
    raw_text: str
    # Oriented box in displayed source-page PDF points, not model coordinates.
    box: tuple[float, float, float, float, float]

    def __post_init__(self):
        _text(self.raw_text, 4096)
        if not isinstance(self.box, tuple) or len(self.box) != 5 or not all(
            type(v) in (float, int) and isfinite(v) for v in self.box
        ):
            raise ValueError("invalid OCR geometry")
        x, y, w, h, angle = self.box
        if x < 0 or y < 0 or min(w, h) <= 0 or abs(angle) > 360:
            raise ValueError("invalid OCR box")


@dataclass(frozen=True)
class OCRResult:
    request: OCRRequest
    spans: tuple[OCRSpan, ...]
    coverage: Literal["complete", "partial"]

    def __post_init__(self):
        if not isinstance(self.request, OCRRequest) or self.coverage not in ("complete", "partial"):
            raise ValueError("invalid OCR result")
        if not isinstance(self.spans, tuple) or len(self.spans) > 10000 or not all(
            isinstance(span, OCRSpan) for span in self.spans
        ):
            raise ValueError("invalid OCR spans")

    def observation_id(self, index: int):
        if type(index) is not int or not 0 <= index < len(self.spans):
            raise IndexError(index)
        span = self.spans[index]
        return sha256(json.dumps([self.request.key, index, span.raw_text, span.box],
                                 ensure_ascii=True, separators=(",", ":")).encode()).hexdigest()


class RequestLocalOCR:
    """Bounded, request-local reuse only. Do not share instances across users.

    Complete empty results differ from partial results and backend exceptions.
    Partial results are returned but not cached. No automatic external fallback.
    """
    def __init__(self, backend: Callable[[OCRRequest], OCRResult], *, max_entries=8):
        if type(max_entries) is not int or not 1 <= max_entries <= 32:
            raise ValueError("invalid OCR cache capacity")
        self._backend = backend
        self._max_entries = max_entries
        self._cache = OrderedDict()

    def run(self, request: OCRRequest, *, authorize: Callable[[OCRRequest], bool]):
        if not isinstance(request, OCRRequest) or authorize(request) is not True:
            raise PermissionError("OCR request not authorized")
        key = request.key
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        result = self._backend(request)
        if not isinstance(result, OCRResult) or result.request != request:
            raise ValueError("OCR result identity mismatch")
        if result.coverage == "complete":
            self._cache[key] = result
            if len(self._cache) > self._max_entries:
                self._cache.popitem(last=False)
        return result

    def clear(self):
        self._cache.clear()
