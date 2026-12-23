"""Boxes in displayed PDF points, measured right and down from the crop origin."""

from dataclasses import dataclass, field
from math import cos, hypot, isfinite, radians, sin
from uuid import uuid4

import numpy as np

LABELS = ("beam", "wall", "column")
COLORS = {"beam": "#cc2427", "wall": "#128442", "column": "#224fc7"}


@dataclass(frozen=True)
class Box:
    x: float
    y: float
    width: float
    height: float
    rotation: float = 0.0

    def __post_init__(self):
        if not all(isfinite(value) for value in vars(self).values()):
            raise ValueError("Box coordinates must be finite.")
        if min(self.width, self.height) <= 0 or abs(self.rotation) > 360:
            raise ValueError("Invalid box size or rotation.")

    @classmethod
    def corners_box(cls, x0, y0, x1, y1):
        return cls(min(x0, x1), min(y0, y1), abs(x1 - x0), abs(y1 - y0))

    @property
    def center(self):
        return self.x + self.width / 2, self.y + self.height / 2

    def corners(self):
        c, s = cos(radians(self.rotation)), sin(radians(self.rotation))
        cx, cy = self.center
        w, h = self.width / 2, self.height / 2
        return [(cx + c*x - s*y, cy + s*x + c*y) for x, y in
                [(-w, -h), (w, -h), (w, h), (-w, h)]]

    def inside(self, width, height):
        return all(-1e-6 <= x <= width + 1e-6 and -1e-6 <= y <= height + 1e-6
                   for x, y in self.corners())

    def distance(self, point):
        c, s = cos(radians(self.rotation)), sin(radians(self.rotation))
        cx, cy = self.center
        x, y = point[0] - cx, point[1] - cy
        return hypot(max(0, abs(c*x + s*y) - self.width/2),
                     max(0, abs(c*y - s*x) - self.height/2))

    def scale(self, factor):
        return Box(self.x*factor, self.y*factor, self.width*factor,
                   self.height*factor, self.rotation)


def cross(a, b):
    return a[0]*b[1] - a[1]*b[0]


def overlap(a: Box, b: Box):
    """Oriented intersection area and IoU via convex polygon clipping."""
    if a.rotation == b.rotation == 0:
        w = min(a.x+a.width, b.x+b.width)-max(a.x, b.x)
        h = min(a.y+a.height, b.y+b.height)-max(a.y, b.y)
        if w <= 0 or h <= 0:
            return 0.0, 0.0
        area = w*h
        return area, area/(a.width*a.height + b.width*b.height - area)
    if a.distance(b.center) > hypot(b.width, b.height) / 2:
        return 0.0, 0.0
    polygon = [np.array(point) for point in a.corners()]
    clip = [np.array(point) for point in b.corners()]
    for start, end in zip(clip, clip[1:] + clip[:1]):
        edge = end - start
        output = []
        for p, q in zip(polygon, polygon[1:] + polygon[:1]):
            left, right = cross(edge, p-start), cross(edge, q-start)
            if (left >= 0) != (right >= 0):
                output.append(p + (q-p)*left/(left-right))
            if right >= 0:
                output.append(q)
        polygon = output
    area = abs(sum(cross(p, q) for p, q in zip(polygon, polygon[1:] + polygon[:1]))) / 2
    size_a, size_b = a.width*a.height, b.width*b.height
    area = min(area, size_a, size_b)
    return area, area / (size_a + size_b - area)


def duplicate(a: Box, b: Box):
    area, iou = overlap(a, b)
    size_a, size_b = a.width*a.height, b.width*b.height
    return iou >= .50 or (
        area >= .85 * min(size_a, size_b) and min(size_a, size_b) >= .55 * max(size_a, size_b)
    )


@dataclass
class Proposal:
    label: str
    box: Box
    score: float
    evidence: str
    id: str = field(default_factory=lambda: str(uuid4()))
    status: str = "pending"
    member: str = ""
    reference_id: str = ""

    @property
    def repeated_framing(self):
        return self.label == "beam" and (self.member.lower().endswith(" joist") or
            self.member in {"Roof rafter", "Common rafter", "Jack rafter"})


def suppress_duplicates(proposals):
    kept = []
    for proposal in sorted(proposals, key=lambda item: -item.score):
        if not any(item.label == proposal.label and duplicate(item.box, proposal.box) for item in kept):
            kept.append(proposal)
    return kept
