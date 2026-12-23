"""Fuse vector edges, raster strokes, and nearby structural callouts."""

from dataclasses import dataclass, field
from contextlib import closing, nullcontext
from hashlib import file_digest
from math import atan2, cos, degrees, hypot, radians, sin
from pathlib import Path
import re

import numpy as np
import pdfplumber
import pypdfium2 as pdfium
from PIL import Image
from pypdf import PdfReader
from pypdf.constants import UserAccessPermissions

from .geometry import Box, Proposal, overlap, suppress_duplicates
from .framing import joist_quantity_notes, joist_schedule, scheduled_joists
from .reference import load_reference, reference_markup


@dataclass
class DrawingPage:
    source: Path
    sha256: str
    number: int
    width: float
    height: float
    rotation: int
    image: Image.Image
    proposals: list[Proposal] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    callouts: list[str] = field(default_factory=list)
    baseline: Path | None = None
    existing: list[tuple[str, Box]] = field(default_factory=list)
    text_bounds: list[Box] = field(default_factory=list)
    ocr_groups: list[tuple[str, Box]] = field(default_factory=list)
    restricted_pdf: bool = False
    reference_anchors: dict = field(default_factory=dict)


@dataclass(frozen=True)
class Line:
    start: tuple[float, float]
    end: tuple[float, float]
    stroke: float
    darkness: float

    @property
    def length(self):
        return hypot(self.end[0] - self.start[0], self.end[1] - self.start[1])

    @property
    def angle(self):
        return degrees(atan2(self.end[1] - self.start[1], self.end[0] - self.start[0])) % 180


@dataclass(frozen=True)
class Callout:
    label: str
    text: str
    box: Box


def display_origin(page, raster_page):
    # pdfminer positions objects in rotated MediaBox coordinates. Offset to the
    # intersection of MediaBox and CropBox actually rendered by PDFium.
    x0, y0, x1, y1 = page.page_obj.mediabox
    a, b, c, d = raster_page.get_bbox()
    dx, dy = {
        0: (a-x0, y1-d),
        90: (b-y0, a-x0),
        180: (x1-c, b-y0),
        270: (y1-d, x1-c),
    }[page.rotation]
    return page.mediabox[0] + dx, page.mediabox[1] + dy


def read_text(page, origin):
    groups = []
    directions = {}
    for word in page.extract_words(x_tolerance=2.5, return_chars=True):
        upright = word["upright"]
        a, b, *_ = word["chars"][0]["matrix"]
        reverse = a < 0 if upright else b > 0
        directions.setdefault((upright, reverse), []).append(word)
    for (upright, reverse), words in directions.items():
        lateral, start, end = ("top", "x0", "x1") if upright else ("x0", "top", "bottom")
        rows = []
        for word in sorted(words, key=lambda w: (w[lateral], w[start])):
            if rows and abs(word[lateral]-rows[-1][0][lateral]) < 3:
                rows[-1].append(word)
            else:
                rows.append([word])
        for row in rows:
            chunks = []
            for word in sorted(row, key=lambda w: w[start]):
                height = word["bottom"] - word["top"]
                if chunks and word[start] - chunks[-1][-1][end] < (min(14, 1.5*height) if upright else 4):
                    chunks[-1].append(word)
                else:
                    chunks.append([word])
            for chunk in chunks:
                x0 = min(w["x0"] for w in chunk) - origin[0]
                y0 = min(w["top"] for w in chunk) - origin[1]
                x1 = max(w["x1"] for w in chunk) - origin[0]
                y1 = max(w["bottom"] for w in chunk) - origin[1]
                if x1 > x0 and y1 > y0:
                    value = " ".join(w["text"] for w in chunk)
                    groups.append((value[::-1] if reverse else value, Box.corners_box(x0, y0, x1, y1)))
    return sorted(groups, key=lambda group: (group[1].y, group[1].x))


def classify(text):
    s = text.upper().replace("×", "X")
    if (len(s) > 72 or s.startswith("(TYP") or re.match(r"^\d+\s*[.)]", s) or
            re.search(r"\b(NOTE[S]?|SCHEDULE|CONNECTIONS?|VERIFY|REFER|TYPICAL DETAILS)\b", s)):
        return None
    if re.search(r"\b(POST|COLUMN|COL\.?)\b", s):
        return "column"
    if re.search(r"\b(HDR|HEADER|BEAM|GIRDER|LEDGER|LVL|PSL|GLULAM|W\d{1,3}X\d+)\b", s):
        return "beam"
    if re.search(r"\b(SHEAR ?WALLS?|WALLS?|SW[- ]?\d+)\b", s):
        return "wall"
    return None


SIZE = r"\d+(?:\.\d+)?\s*[X×]\s*\d+(?:\.\d+)?"
MEMBER_SIZE = r"[A-Z]?" + SIZE
WIDE_FLANGE = re.compile(r"^W\d{1,3}X\d+(?:\.\d+)?\b", re.I)


def size_key(value):
    return re.sub(r"\s+", "", value.upper()).replace("×", "X")


def member_name(callout):
    text = callout.text.upper()
    size = re.search(r"\b" + MEMBER_SIZE + r"\b", text)
    specification = re.sub(r"\s+", "", size[0]).replace("X", "×") + " " if size else ""
    if callout.label == "beam":
        if re.search(r"\b(?:HDR|HEADER)\b", text):
            return specification + "header"
        if "LEDGER" in text:
            return specification + "ledger"
        return specification + "beam" if specification else "Beam"
    if callout.label == "column":
        return specification + "post" if specification else "Column"
    tag = re.search(r"\bSW[- ]?\d+\b", text)
    if tag:
        return tag[0] + " shearwall"
    if re.search(r"\b(CMU|MASONRY|CONCRETE)\s+WALL", text):
        name = "CMU wall" if "CMU" in text else "Masonry wall"
        return "Existing " + name if "(E)" in text or "EXISTING" in text else name
    return "Wall"


def stroke_darkness(color):
    if isinstance(color, (int, float)):
        return 1-color
    if not isinstance(color, (list, tuple)) or not color or not all(isinstance(value, (int, float)) for value in color):
        return .8
    if len(color) == 4:
        return color[3]+(1-color[3])*sum(color[:3])/3
    return 1-sum(color)/len(color)


def vector_geometry(page, origin, area):
    lines = []
    shapes = []
    for item in [*page.lines, *page.rects, *page.curves]:
        if item.get("dash") and item["dash"][0]:
            continue
        darkness = stroke_darkness(item.get("stroking_color"))
        # Straight pieces only. Bezier control points are excluded.
        points = []
        first = previous = None
        for command, *coordinates in item["path"]:
            if command == "m":
                first = previous = coordinates[0]
            elif command == "l" and previous:
                points.append((previous, coordinates[0]))
                previous = coordinates[0]
            elif command == "h" and first and previous:
                points.append((previous, first))
            elif coordinates:
                previous = coordinates[-1]
        path = []
        for a, b in points:
            start = (a[0]-origin[0], a[1]-origin[1])
            end = (b[0]-origin[0], b[1]-origin[1])
            line = Line(start, end, item.get("linewidth") or .25, darkness)
            if (line.length >= 1.3 and darkness >= .42 and
                    area.distance(start) <= 1 and area.distance(end) <= 1):
                path.append(line)
                lines.append(line)
        if len(path) in (3, 4) and all(line.darkness >= .85 for line in path):
            xs, ys = zip(*(point for line in path for point in (line.start, line.end)))
            w, h = max(xs)-min(xs), max(ys)-min(ys)
            if min(w, h) >= 3 and max(w, h) <= 42:
                strength = 1.30 if all(line.stroke >= .9 for line in path) else 1.06
                feature = "outline" if all(line.stroke >= .65 for line in path) else "thin outline"
                shapes.append((strength, Box(min(xs), min(ys), w, h), feature))
    return lines[:8000], shapes


def raster_lines(image, page_width, page_height, area):
    small = image.convert("L")
    small.thumbnail((1700, 1700))
    ink = np.asarray(small) < 145
    sx, sy = page_width / small.width, page_height / small.height
    lines = []
    for horizontal, mask in ((True, ink), (False, ink.T)):
        # Collapse adjacent rows of the same long stroke to a center line.
        runs = {}
        for offset, row in enumerate(mask):
            edges = np.flatnonzero(np.diff(row, prepend=False, append=False))
            for a, b in zip(edges[::2], edges[1::2]):
                if b-a < 12:
                    continue
                runs.setdefault((int(a), int(b)-1), []).append(offset)
        for (a, b), offsets in runs.items():
            groups = np.split(offsets, np.flatnonzero(np.diff(offsets) > 1) + 1)
            for group in groups:
                n = (group[0] + group[-1]) / 2
                start = (a*sx, n*sy) if horizontal else (n*sx, a*sy)
                end = (b*sx, n*sy) if horizontal else (n*sx, b*sy)
                if area.distance(start) <= 1 and area.distance(end) <= 1:
                    lines.append(Line(start, end, min(len(group)*min(sx, sy), 2), .75))
    return sorted(lines, key=lambda line: -line.length)[:950]


def pair_edges(lines, page_width, page_height, minimum_gap=2.5, maximum_gap=30):
    groups = {}
    for line in lines:
        if line.length < 5 or line.length > .6*max(page_width, page_height):
            continue
        angle = (round(line.angle/2)*2) % 180
        u, v = cos(radians(angle)), sin(radians(angle))
        along = sorted(u*x + v*y for x, y in (line.start, line.end))
        cx = (line.start[0] + line.end[0])/2
        cy = (line.start[1] + line.end[1])/2
        groups.setdefault(angle, []).append((-v*cx + u*cy, *along, line))
    for angle, group in groups.items():
        u, v = cos(radians(angle)), sin(radians(angle))
        group.sort(key=lambda row: row[0])
        for i, (n, a, b, line) in enumerate(group):
            best = []
            for j in range(i+1, len(group)):
                m, c, d, other = group[j]
                gap = m-n
                if gap > maximum_gap:
                    break
                left, right = max(a, c), min(b, d)
                length = right-left
                alignment = length/max(b-a, d-c)
                if gap < minimum_gap or length < 5 or alignment < .58 or gap > 1.6*length:
                    continue
                if angle not in (0, 90) and (min(line.darkness, other.darkness) < .75 or length < 20):
                    continue
                mid, lateral = (left+right)/2, (n+m)/2
                cx, cy = u*mid-v*lateral, v*mid+u*lateral
                if angle == 90:
                    box = Box(cx-gap/2, cy-length/2, gap, length)
                else:
                    rotation = angle if angle < 90 else angle-180
                    box = Box(cx-length/2, cy-gap/2, length, gap, rotation)
                if box.inside(page_width, page_height):
                    darkness = (line.darkness + other.darkness)/2
                    best.append((alignment*.7 + darkness*.3, box))
            for score, box in sorted(best, key=lambda pair: -pair[0])[:3]:
                yield score, box, "parallel edges"


def bounded_centers(lines):
    axes = [[line for line in lines if min(line.angle, 180-line.angle) < 1],
            [line for line in lines if abs(line.angle-90) < 1]]
    for axis in (0, 1):
        lateral = 1-axis
        perpendicular = axes[lateral]
        for center in axes[axis]:
            if center.stroke < 1 or center.length < 16:
                continue
            low, high = sorted((center.start[axis], center.end[axis]))
            fixed = (center.start[lateral] + center.end[lateral])/2
            bounds = []
            for end in (low, high):
                matches = []
                for cap in perpendicular:
                    if abs(cap.start[axis]-end) > 1.7 or not 3 <= cap.length <= 26:
                        continue
                    a, b = sorted((cap.start[lateral], cap.end[lateral]))
                    if a < fixed-1 and fixed+1 < b:
                        matches.append((a, b))
                if matches:
                    bounds.append(min(matches, key=lambda pair: pair[1]-pair[0]))
            if len(bounds) == 2:
                a = max(bounds[0][0], bounds[1][0])
                b = min(bounds[0][1], bounds[1][1])
                if b-a >= 3:
                    box = Box(low, a, high-low, b-a) if axis == 0 else Box(a, low, b-a, high-low)
                    yield 1.45, box, "capped centerline"


def evidence_boxes(callouts, lines, pairs):
    for callout in callouts:
        anchor = callout.box
        # A leader often starts just outside the text and uses one elbow.
        leaders = []
        named_ledger = "LEDGER" in callout.text.upper()
        size_only = re.fullmatch(SIZE, callout.text, re.I)
        if not named_ledger and (callout.label == "column" or len(callout.text) > 12):
            for line in lines:
                if 6 <= line.length <= 145:
                    for side, point in enumerate((line.start, line.end)):
                        if anchor.distance(point) < 10:
                            leaders.append(((line.end, line.start)[side], 0))
            for point, _ in leaders[:12]:
                for line in lines:
                    if 6 <= line.length <= 145:
                        for side, end in enumerate((line.start, line.end)):
                            if hypot(end[0]-point[0], end[1]-point[1]) < 2.7:
                                leaders.append(((line.end, line.start)[side], 2))
            for point, _ in leaders[:35]:
                for line in lines:
                    if 2 <= line.length < 10 and line.stroke <= .4:
                        for side, end in enumerate((line.start, line.end)):
                            if hypot(end[0]-point[0], end[1]-point[1]) < 2.7:
                                leaders.append(((line.end, line.start)[side], 0))
        scored = []
        for alignment, box, feature in pairs:
            short, long = sorted((box.width, box.height))
            aspect = long/short
            if callout.label == "column":
                if long > 45 or aspect > 3.6:
                    continue
            elif long < 18 or aspect < 2.8:
                continue
            # Dimension-only timber tags and ledgers are printed along the member.
            # Require a continuous bounded stroke for these otherwise ambiguous notes.
            if (size_only or named_ledger) and callout.label == "beam":
                vertical = anchor.height > anchor.width
                if feature != "capped centerline" or (box.height > box.width) != vertical:
                    continue
            distance = box.distance(anchor.center)
            if len(callout.text) <= 7 and not leaders:
                # Short tags are typically above or inside their member.
                distance = min(distance, box.distance((anchor.center[0], anchor.y+anchor.height)))
            leader = min((box.distance(point)+cost for point, cost in leaders), default=500)
            if (named_ledger or size_only) and callout.label == "beam" and distance > 26:
                continue
            if leader < 12:
                proximity = .35 * (1-leader/24)
            elif distance < 72:
                proximity = .26 * (1-distance/82)
            else:
                continue
            if distance < 1 and callout.label == "column" and leader >= 12:
                continue
            if feature == "capped centerline" and callout.label != "beam":
                continue
            score = .34 + .22*alignment + proximity
            if feature == "capped centerline" and leader < 12:
                # A nearby cap is stronger evidence than a full wall whose edge crosses the leader.
                score += .025
            if re.fullmatch(r"SW[- ]?\d+", callout.text, re.I):
                score += .025
            scored.append((score, box, feature))
        if scored:
            score, box, feature = max(scored, key=lambda item: item[0] +
                                      min(max(item[1].width, item[1].height), 150)/5000)
            yield Proposal(callout.label, box, round(min(score, .94), 2),
                           f"{callout.text} / {feature}", member=member_name(callout))


def check_visible_strokes(proposals, result):
    ink = np.asarray(result.image.convert("L")) < 160
    sx, sy = result.image.width/result.width, result.image.height/result.height
    for proposal in proposals:
        box = proposal.box
        points = np.array(box.corners())
        start = np.concatenate([points, [(points[0]+points[3])/2]])
        end = np.concatenate([np.roll(points, -1, axis=0), [(points[1]+points[2])/2]])
        pixels = start[:, None, :] + (end-start)[:, None, :] * np.linspace(.08, .92, 18)[None, :, None]
        x, y = np.round(pixels * [sx, sy]).astype(int).transpose(2, 0, 1)
        visible = np.zeros(x.shape, dtype=bool)
        for dx in (-1, 0, 1):
            for dy in (-1, 0, 1):
                visible |= ink[np.clip(y+dy, 0, ink.shape[0]-1), np.clip(x+dx, 0, ink.shape[1]-1)]
        if max(visible.mean(axis=1)) < .5:
            proposal.score = min(proposal.score, .65)
            proposal.evidence += " / weak raster alignment"


def outlined_supports(groups, shapes, beams, legend):
    numbered_studs = any(re.search(r"\bBUILT[- ]UP STUDS\b", text, re.I) for text in legend)
    outlines = [box for _, box, feature in shapes if feature == "outline" and not box.rotation and
                3 <= min(box.width, box.height) <= max(box.width, box.height) <= 24 and
                max(box.width, box.height) <= 2.4*min(box.width, box.height)]
    for value, anchor in groups:
        sizes = re.fullmatch(r"([5-9]|\d{2})\s*[X×]\s*\1", value, re.I)
        is_stud = numbered_studs and re.fullmatch(r"\([2-9]\d?\)", value)
        if not sizes and not is_stud:
            continue
        near = [box for box in outlines if box.distance(anchor.center) < 13]
        if sizes:
            near = [box for box in near if .7 < box.width/box.height < 1.4]
        if near:
            box = min(near, key=lambda b: b.distance(anchor.center))
            name = f"{sizes[1]}×{sizes[1]} post" if sizes else f"Built-up stud {value}"
            evidence = "Square size tag and post outline" if sizes else "Built-up stud count and support outline"
            yield Proposal("column", box, .88 if is_stud else .84, evidence, member=name)
    for beam in beams:
        if "header" not in beam.member or "capped centerline" not in beam.evidence or beam.box.rotation:
            continue
        body = beam.box
        axis = int(body.height > body.width)
        major_start, major_end = (body.y, body.y+body.height) if axis else (body.x, body.x+body.width)
        middle = body.center[1-axis]
        for edge, sign in ((major_start, -1), (major_end, 1)):
            point = (middle, edge) if axis else (edge, middle)
            for box in outlines:
                along = box.center[axis]
                if (box.distance(point) <= 1.5 and sign*(along-edge) > 1.5 and
                        abs(box.center[1-axis]-middle) <= 2.5):
                    yield Proposal("column", box, .76, "Compact outline at a header bearing",
                                   member="Header support")


def axis_strokes(lines, axis):
    lateral = 1-axis
    for line in lines:
        if abs(line.start[lateral]-line.end[lateral]) < .2:
            start, end = sorted((line.start[axis], line.end[axis]))
            yield (line.start[lateral]+line.end[lateral])/2, start, end


def covered_fraction(strokes, low, high):
    reached, coverage = low, 0
    for start, end in sorted(strokes):
        start, end = max(start, reached), min(end, high)
        if end > start:
            coverage += end-start
            reached = end
    return coverage/(high-low)


def hatch_wall_candidates(lines, legend):
    legend_match = re.search(r"\b(CMU|CONCRETE|MASONRY) +WALL", "\n".join(legend), re.I)
    if not legend_match:
        return
    material = legend_match[1].upper()
    name = "CMU wall" if material == "CMU" else "Masonry wall"
    if any(re.search(r"\bEXISTING\s+" + material + r"\s+WALL", text, re.I) for text in legend):
        name = "Existing " + name
    hatch = [line for line in lines if
             (35 < line.angle < 55 or 125 < line.angle < 145) and
             6 < line.length < 38 and .42 <= line.darkness < .83]
    axes = [list(axis_strokes(lines, axis)) for axis in (0, 1)]
    for axis in (0, 1):
        lateral = 1-axis
        groups = {}
        for line in hatch:
            a, b = sorted((line.start[lateral], line.end[lateral]))
            start, end = sorted((line.start[axis], line.end[axis]))
            if 5 <= b-a <= 26:
                groups.setdefault((round(2*a), round(2*b)), set()).add((start, end, a, b))
        for marks in groups.values():
            if len(marks) < 7:
                continue
            outer = float(np.median([mark[2] for mark in marks]))
            inner = float(np.median([mark[3] for mark in marks]))
            thickness = inner-outer
            sides = [[(a, b) for site, a, b in axes[axis] if abs(site-edge) < 1]
                     for edge in (outer, inner)]
            runs = []
            for mark in sorted(marks):
                if runs:
                    previous = runs[-1][-1][1]
                    gap = mark[0]-previous
                    if gap <= thickness*2.7 or (gap <= thickness*11 and
                                                  all(covered_fraction(side, previous, mark[0]) > .65 for side in sides)):
                        runs[-1].append(mark)
                        continue
                runs.append([mark])
            for run in runs:
                start = run[0][0]
                end = max(mark[1] for mark in run)
                if len(run) < 7 or end-start < max(40, 3.5*thickness):
                    continue
                spacing = np.diff(sorted({round(mark[0], 2) for mark in run}))
                if not len(spacing) or not 1.8 < np.median(spacing) < 10:
                    continue
                support = min(covered_fraction(side, start, end) for side in sides)
                if support < .71:
                    continue
                crossbars = [site for site, a, b in axes[lateral] if a < outer+1 and b > inner-1]
                # Extend the ends where the wall outline meets a perpendicular return.
                start = max((site for site in crossbars if start-1.15*thickness <= site < start), default=start)
                end = min((site for site in crossbars if end < site <= end+1.15*thickness), default=end)
                box = (Box(start, outer, end-start, thickness) if axis == 0 else
                       Box(outer, start, thickness, end-start))
                yield Proposal("wall", box, round(.70+.19*support, 2),
                               "Masonry wall legend / repeated hatch with continuous edges", member=name)


def join_wall_returns(walls):
    horizontals = [wall for wall in walls if wall.box.width > wall.box.height]
    verticals = [wall for wall in walls if wall.box.height > wall.box.width]
    for horizontal in horizontals:
        for vertical in verticals:
            h, v = horizontal.box, vertical.box
            left, right = h.x, h.x+h.width
            top, bottom = v.y, v.y+v.height
            # Both wall ends must be close to the junction. Keep separate rectangles
            # with a shared edge where perpendicular masonry runs meet.
            tolerance = 1.9*max(h.height, v.width)
            hx = min((left, right), key=lambda x: abs(x-v.center[0]))
            vy = min((top, bottom), key=lambda y: abs(y-h.center[1]))
            if abs(hx-v.center[0]) > tolerance or abs(vy-h.center[1]) > tolerance:
                continue
            h0, h1 = (v.x, right) if hx == left else (left, v.x+v.width)
            v0, v1 = (h.y+h.height, bottom) if vy == top else (top, h.y)
            if h1 > h0 and v1 > v0:
                horizontal.box = Box(h0, h.y, h1-h0, h.height)
                vertical.box = Box(v.x, v0, v.width, v1-v0)


def trim_wall_openings(proposals):
    beams = [item.box for item in proposals if item.label == "beam" and "capped centerline" in item.evidence]
    for proposal in proposals:
        wall = proposal.box
        if proposal.label != "wall" or wall.rotation or "parallel edges" not in proposal.evidence:
            continue
        for beam in beams:
            if (wall.width < 3*wall.height or beam.width < 2*beam.height or
                    not wall.x < beam.x or abs(wall.y-beam.y) > 1.5 or abs(wall.height-beam.height) > 2 or
                    abs(wall.x+wall.width-beam.x-beam.width) > 6):
                continue
            proposal.box = Box(wall.x, wall.y, beam.x-wall.x, wall.height)
            proposal.score = min(proposal.score, .83 if "shearwall" in proposal.member else .80)
            proposal.evidence += " / opening excluded"
            break


def schedule_beam_tags(groups):
    tags = set()
    for value, box in groups:
        if not re.fullmatch(r"(?:[A-Z]{1,3}\d+[A-Z]\d+|\d+[A-Z]{1,3}\d*)", value, re.I):
            continue
        if any(re.match(r"^(?:BEAM|GIRDER)\b", usage, re.I) and
               abs(box.center[1]-role.center[1]) < box.height*.5 and
               0 < role.x-box.x-box.width < box.height*7 for usage, role in groups):
            tags.add(value.upper())
    return tags


def leader_tips(anchor, lines):
    for line in lines:
        if not 3 <= line.length <= min(64, 16*anchor.height):
            continue
        for start, elbow in ((line.start, line.end), (line.end, line.start)):
            if anchor.distance(start) > 1.35 or anchor.distance(elbow) < 1.6:
                continue
            yield elbow, 0
            for leg in lines:
                if not 2.5 <= leg.length <= 9*anchor.height:
                    continue
                for point, tip in ((leg.start, leg.end), (leg.end, leg.start)):
                    if hypot(point[0]-elbow[0], point[1]-elbow[1]) < .28 and anchor.distance(tip) > 2:
                        yield tip, 1


def footing_columns(callouts, groups, lines, shapes):
    footings = [box for value, box in groups if re.search(r"\bFT[- ]?\d+\b", value, re.I)]
    compact = [box for _, box, _ in shapes if
               3 <= min(box.width, box.height) <= max(box.width, box.height) <= 7]
    for callout in callouts:
        if not any(box.distance(callout.box.center) < 22 for box in footings):
            continue
        tips = [(cost, point) for point, cost in leader_tips(callout.box, lines)]
        if not tips:
            continue
        _, point = min(tips, key=lambda tip: (tip[0], -callout.box.distance(tip[1])))
        x, y = point
        near = [box for box in compact if box.distance(point) < .3 and
                hypot(box.center[0]-x, box.center[1]-y) < 1.5]
        name = WIDE_FLANGE.match(callout.text)[0]
        if near:
            outline = min(near, key=lambda box: box.width*box.height)
        else:
            # Small steel sections can render as only a few pixels on a full plan.
            size = max(1.5, callout.box.height*.65)
            outline = Box(x-size/2, y-size/2, size, size)
        yield Proposal("column", outline, .88 if near else .78,
                       f"{name} at a scheduled footing / leader endpoint", member=f"{name} column")


def tagged_steel_spans(callouts, lines, tags):
    axes = [list(axis_strokes(lines, axis)) for axis in (0, 1)]
    for callout in callouts:
        anchor = callout.box
        tag = callout.text.split()[0].upper()
        is_girder = tag in tags and not WIDE_FLANGE.match(tag)
        candidates = []
        if is_girder:
            axis = int(anchor.height > anchor.width)
            for lateral, left, right in axes[axis]:
                if (left <= anchor.center[axis] <= right and right-left > 4*max(anchor.height, anchor.width)
                        and abs(lateral-anchor.center[1-axis]) <= min(anchor.height, anchor.width)*2):
                    candidates.append((abs(lateral-anchor.center[1-axis]), axis, lateral, left, right))
        else:
            for point, cost in leader_tips(anchor, lines):
                for axis in (0, 1):
                    x, y = point[axis], point[1-axis]
                    for lateral, left, right in axes[axis]:
                        span = right-left
                        if (left+span*.12 <= x <= right-span*.12 and abs(lateral-y) < .34 and
                                3.2*anchor.height < span < 13*anchor.height):
                            candidates.append((abs(lateral-y)+cost*.1 +
                                               abs(x-(left+right)/2)/span, axis, lateral, left, right))
        if candidates:
            _, axis, lateral, left, right = min(candidates)
            thickness = max(1.4, min(anchor.height, anchor.width)*.55)
            box = (Box(left, lateral-thickness/2, right-left, thickness) if axis == 0 else
                   Box(lateral-thickness/2, left, thickness, right-left))
            kind = "girder" if is_girder else "beam"
            yield Proposal("beam", box, .88 if is_girder else .85,
                           f"{tag} / {'framing schedule and adjacent span' if is_girder else 'leader endpoint on steel span'}",
                           member=f"{tag} {kind}")


def strip_footing_walls(lines, groups, width, height):
    tags = [box for value, box in groups if re.fullmatch(r"FT[1-9]\d?", value, re.I)]
    wall_edges = []
    for _, box, _ in pair_edges(lines, width, height, minimum_gap=.85, maximum_gap=2.6):
        short, long = sorted((box.width, box.height))
        if long >= 14 and long >= 11*short:
            wall_edges.append(box)
    if not wall_edges:
        return
    # Draw only the narrow wall body inside each continuous footing outline.
    candidates = []
    for box in wall_edges:
        short = min(box.width, box.height)
        if not any(short*.50 <= box.distance(tag.center) <= 2.8*tag.height for tag in tags):
            continue
        width = box.width + (.5 if box.width == short else 0)
        height = box.height + (.5 if box.height == short else 0)
        cx, cy = box.center
        candidates.append(Box(cx-width/2, cy-height/2, width, height, box.rotation))
    used = []
    for box in sorted(candidates, key=lambda box: -box.width*box.height):
        if any(overlap(box, other)[0] > .49*box.width*box.height for other in used):
            continue
        used.append(box)
        yield Proposal("wall", box, .75, "Strip footing tag and narrow continuous wall edges", member="Foundation wall")


def pdf_copy_restricted(reader):
    permissions = reader.user_access_permissions
    required = UserAccessPermissions.MODIFY | UserAccessPermissions.EXTRACT
    return reader.is_encrypted and (permissions is None or permissions & required != required)


def image_drawing(page):
    if page is None:
        return True
    # A full-page scan may have a title or a few searchable stamps.
    return (len(page.chars) < 60 and len(page.edges) < 80 and
            any(image["width"]*image["height"] > .50*page.width*page.height for image in page.images))


def detect_vector(result, page, origin):
    width, height = result.width, result.height
    groups = read_text(page, origin)
    result.ocr_groups = list(groups)
    result.text_bounds = [box for _, box in groups if box.inside(width, height)]
    headings = [box.y for value, box in groups if
                re.search(r"\bLEGEND\b|\b(?:PLAN|FOUNDATION|FRAMING)\s+(?:NOTES|SCHEDULE)\b", value, re.I)
                and height*.45 < box.y < height*.91]
    limit = min(headings)-10 if headings else height*.975
    area = Box(width*.018, height*.015, width*.955, limit-height*.015)
    legend_groups = [(value, box) for value, box in groups if headings and box.y >= min(headings)]
    legend = [value for value, _ in legend_groups
              if re.search(r"\b(LEGEND|SHEAR|WALL|POST|BEAM|STUD)\w*\b", value, re.I)]
    if headings:
        result.notes.append("Legend, schedule and notes areas excluded from geometric matching.")
    beam_sizes = {size_key(match[1]) for value in legend
                  for match in re.finditer(r"\b(" + SIZE + r")\s+(?:BEAMS?|GIRDERS?)\b", value, re.I)}
    plan_groups = [(value, box) for value, box in groups if area.distance(box.center) == 0]
    footing_plan = any(re.fullmatch(r"FOUNDATION (?:PLAN|SCHEDULE)", value.strip(), re.I) for value, _ in groups)
    steel_tags = schedule_beam_tags(legend_groups)
    steel_context = any(re.fullmatch(r".*FRAMING SCHEDULE", value.strip(), re.I) for value, _ in legend_groups)
    specialized = []
    callouts = []
    for value, box in plan_groups:
        if ((footing_plan and WIDE_FLANGE.match(value)) or
                (steel_context and not footing_plan and
                 (value.partition(" ")[0].upper() in steel_tags or WIDE_FLANGE.match(value)))):
            specialized.append(Callout("column" if footing_plan else "beam", value, box))
            continue
        label = "beam" if size_key(value) in beam_sizes else classify(value)
        if label:
            callouts.append(Callout(label, value, box))
    result.callouts = [c.text for c in [*callouts, *specialized]]
    lines, shapes = vector_geometry(page, origin, area)
    pairs = [*(shape for shape in shapes if shape[2] == "outline"),
             *bounded_centers(lines), *pair_edges(lines, width, height)]
    proposals = []
    if footing_plan:
        proposals.extend(footing_columns(specialized, plan_groups, lines, shapes))
        proposals.extend(strip_footing_walls(lines, plan_groups, width, height))
    elif specialized:
        proposals.extend(tagged_steel_spans(specialized, lines, steel_tags))
    missing = []
    for callout in callouts:
        matches = list(evidence_boxes([callout], lines, pairs))
        if matches:
            proposals.extend(matches)
        else:
            missing.append(callout)
    if missing:
        image_lines = raster_lines(result.image, width, height, area)
        raster_pairs = list(pair_edges(image_lines, width, height))
        for item in evidence_boxes(missing, lines, raster_pairs):
            item.score = round(min(item.score, .68), 2)
            item.evidence += " / raster strokes"
            proposals.append(item)
    proposals.extend(outlined_supports(plan_groups, shapes,
                                       [p for p in proposals if p.label == "beam"], legend))
    masonry = list(hatch_wall_candidates(lines, legend))
    join_wall_returns(masonry)
    proposals.extend(masonry)
    trim_wall_openings(proposals)
    check_visible_strokes(proposals, result)
    joist_tags = joist_schedule(legend_groups)
    if joist_tags and not footing_plan:
        joists = suppress_duplicates(scheduled_joists(lines, plan_groups, joist_tags))
        proposals.extend(joists)
        result.notes.extend(joist_quantity_notes(legend_groups, joist_tags, joists))
    if missing:
        result.notes.append("Some callouts had no matching geometry. Check the sheet for missed members.")
    return proposals, area, legend


def analyze(path, pages=(), vision_model=None):
    path = Path(path).resolve()
    with path.open("rb") as handle:
        digest = file_digest(handle, "sha256").hexdigest()
        handle.seek(0)
        restricted = pdf_copy_restricted(PdfReader(handle))
    extraction = nullcontext() if restricted else pdfplumber.open(path)
    with extraction as vector, pdfium.PdfDocument(path) as raster:
        if pages and any(number < 1 or number > len(raster) for number in pages):
            raise ValueError(f"{path.name} has {len(raster)} pages.")
        for number in pages or range(1, len(raster)+1):
            page = vector.pages[number-1] if vector is not None else None
            scanned = image_drawing(page)
            with closing(raster[number-1]) as rendered:
                width, height = rendered.get_size()
                rotation = rendered.get_rotation()
                scale = min(5 if scanned else 3, (3500 if scanned else 2900)/max(width, height))
                with closing(rendered.render(scale=scale)) as bitmap:
                    image = bitmap.to_pil().convert("RGB")
                origin = display_origin(page, rendered) if not scanned else None
            result = DrawingPage(path, digest, number, width, height, rotation, image, restricted_pdf=restricted)
            area = Box(0, 0, width, height)
            legend = []
            proposals = []
            registered = load_reference(result)
            if restricted:
                result.notes.append("Source PDF restricts copying or changes. Review is available, and PDF export requires an authorized editable source.")
            if not scanned:
                proposals, area, legend = detect_vector(result, page, origin)
            if scanned or not proposals:
                try:
                    from .scan import detect_scan
                except ModuleNotFoundError as error:
                    if error.name != "cv2":
                        raise
                    result.notes.append("Install the project requirements to enable OpenCV scan detection.")
                else:
                    proposals.extend(detect_scan(result, registered=registered))
            if registered:
                proposals = reference_markup(result, registered, proposals)
            if vision_model:
                from .vision import infer
                try:
                    proposals.extend(infer(result, area, legend, vision_model))
                except (OSError, ValueError, KeyError, TypeError) as error:
                    result.notes.append(f"Local vision unavailable. {error}")
            result.proposals = suppress_duplicates([item for item in proposals if item.box.inside(width, height)])
            if not result.proposals:
                result.notes.append("No members could be matched confidently. Add boxes during review or use local vision for a second pass.")
            yield result
