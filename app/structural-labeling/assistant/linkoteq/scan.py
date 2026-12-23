"""Detect members and repeated bearing symbols in rendered plan images."""

from collections import Counter
from math import atan2, ceil, cos, degrees, hypot, radians, sin
import re
from subprocess import TimeoutExpired

import cv2
import numpy as np

from .geometry import Box, Proposal, overlap, suppress_duplicates
from .framing import module_framing, raster_framing, ridge_candidates, roof_diagonals, split_at_ridges
from .scan_ocr import read_scan_text, ridge_words, rotate_view
from .reference import trace_box


STEEL = re.compile(r"\bW\d{1,3}\s*[X×]\s*\d{1,3}(?:\.\d+)?\b", re.I)
BEAM_WORD = re.compile(r"\b(?:BEAM|GIRDER|HEADER|HDR|LEDGER|LVL|GLULAM)\b", re.I)
SUPPORT_WORD = re.compile(r"\b(?:POST|COLUMN|PIER|COL)\b|\bC[1-9]\d?\b", re.I)
WALL_WORD = re.compile(r"\b(?:FOUNDATION|BEARING|CRIPPLE|SHEAR|CMU|CONCRETE)\s*WALL\b|\bSW[- ]?\d+\b", re.I)


def line_angles(lines):
    delta = lines[:, 2:] - lines[:, :2]
    return np.degrees(np.arctan2(delta[:, 1], delta[:, 0])) % 180


def detected_lines(gray, area):
    """Collect pixel segments with a measured centerline and local contrast."""
    detector = cv2.createLineSegmentDetector(cv2.LSD_REFINE_STD)
    segments = detector.detect(gray)[0]
    if segments is None:
        return np.empty((0, 6), dtype=float)
    lines = segments[:, 0, :]
    delta = lines[:, 2:]-lines[:, :2]
    lengths = np.linalg.norm(delta, axis=1)
    midpoint = (lines[:, 2:]+lines[:, :2])/2
    keep = ((lengths >= 17) & (lengths <= .83*max(gray.shape)) &
            (area.x <= midpoint[:, 0]) & (midpoint[:, 0] <= area.x+area.width) &
            (area.y <= midpoint[:, 1]) & (midpoint[:, 1] <= area.y+area.height))
    lines, delta, lengths = lines[keep], delta[keep], lengths[keep]
    perpendicular = np.stack((-delta[:, 1], delta[:, 0]), axis=1)/lengths[:, None]
    samples = lines[:, None, :2] + delta[:, None, :]*np.linspace(.08, .92, 20)[None, :, None]
    offsets = np.arange(-3, 4)
    grid = np.rint(samples[:, :, None, :] + perpendicular[:, None, None, :]*offsets[None, None, :, None])
    x, y = grid.astype(np.int32).transpose(3, 0, 1, 2)
    tone = np.median(gray[np.clip(y, 0, gray.shape[0]-1), np.clip(x, 0, gray.shape[1]-1)], axis=1)
    center_index = np.argmin(tone, axis=1)
    shift = perpendicular*offsets[center_index, None]
    strength = (255-tone[np.arange(len(lines)), center_index])/255
    thickness = (tone < np.minimum(240, tone.min(axis=1)+38)[:, None]).sum(axis=1)
    return np.column_stack((lines[:, :2]+shift, lines[:, 2:]+shift, thickness, strength))


def framing_angle(lines, plan_size):
    lengths = np.linalg.norm(lines[:, 2:4]-lines[:, :2], axis=1)
    keep = lengths > plan_size*.025
    if not keep.any():
        return 0
    directions = line_angles(lines[:, :4])[keep] % 90
    hist = np.bincount(np.rint(directions).astype(int) % 90, weights=lengths[keep], minlength=90)
    peak = int(np.argmax(hist + .45*np.roll(hist, 1) + .45*np.roll(hist, -1)))
    if min(peak, 90-peak) <= 2:
        return 0
    close = (directions-peak+45) % 90-45
    near = np.abs(close) < 1.5
    angle = peak+float(np.average(close[near], weights=lengths[keep][near]))
    return (angle+45) % 90-45


def axis_bands(gray, length, thresholds, gap, short_range):
    """Detect narrow strips that survive a line-shaped opening in the deskewed view."""
    for cutoff in thresholds:
        ink = (gray < cutoff).astype(np.uint8)
        for axis, oriented in enumerate((ink, ink.T.copy())):
            if gap > 1:
                oriented = cv2.morphologyEx(oriented, cv2.MORPH_CLOSE, np.ones((1, gap), np.uint8))
            strokes = cv2.morphologyEx(oriented, cv2.MORPH_OPEN, np.ones((1, length), np.uint8))
            _, _, components, _ = cv2.connectedComponentsWithStats(strokes)
            for start, lateral, span, thickness, area in components[1:]:
                if (short_range[0] <= thickness <= short_range[1] and span >= 3.8*thickness
                        and area >= .60*span*thickness):
                    box = (Box(start, lateral, span, thickness) if axis == 0 else
                           Box(lateral, start, thickness, span))
                    yield box


def displayed_box(box, inverse, angle):
    x, y = inverse @ np.array([*box.center, 1])
    return Box(float(x)-box.width/2, float(y)-box.height/2, box.width, box.height, angle + box.rotation)


def band_segments(bands, inverse, gray):
    lines = []
    for box in bands:
        x, y = box.center
        horizontal = box.width >= box.height
        ends = [(box.x, y), (box.x+box.width, y)] if horizontal else [(x, box.y), (x, box.y+box.height)]
        a, b = (inverse @ np.array([*point, 1]) for point in ends)
        tone = np.median(gray[int(box.y):ceil(box.y+box.height), int(box.x):ceil(box.x+box.width)])
        lines.append([*a, *b, min(box.width, box.height), (255-tone)/255])
    return np.asarray(lines, dtype=float).reshape(-1, 6)


def line_box(line, minimum=5):
    dx, dy = line[2:4]-line[:2]
    length = hypot(dx, dy)
    thickness = max(minimum, float(line[4])+2)
    x, y = (line[:2]+line[2:4])/2
    angle = (degrees(atan2(dy, dx))+90) % 180-90
    if abs(angle) > 89.6:
        return Box(x-thickness/2, y-length/2, thickness, length)
    if abs(angle) < .4:
        angle = 0
    return Box(x-length/2, y-thickness/2, length, thickness, angle)


def merge_along(target, lines, gap=8):
    direction = target[2:4]-target[:2]
    length = np.linalg.norm(direction)
    axis = direction/length
    normal = np.array([-axis[1], axis[0]])
    start = lines[:, :2]-target[:2]
    end = lines[:, 2:4]-target[:2]
    tol = min(4.5, 1.8 + target[4]*.3)
    close = (np.maximum(np.abs(start @ normal), np.abs(end @ normal)) <= tol) & (lines[:, 5] >= target[5]*.65)
    spans = zip(np.minimum(start[close] @ axis, end[close] @ axis),
                np.maximum(start[close] @ axis, end[close] @ axis))
    merged = []
    for a, b in sorted([*spans, (0, length)]):
        if merged and a <= merged[-1][1]+gap:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    a, b = next((a, b) for a, b in merged if a <= 0 and b >= length)
    return np.array([*(target[:2]+a*axis), *(target[:2]+b*axis), *target[4:]])


def member_match(anchor, lines, *, wall=False, steel=False):
    if not len(lines):
        return None
    angle = radians(anchor.rotation)
    axis = np.array([cos(angle), sin(angle)])
    normal = np.array([-axis[1], axis[0]])
    delta = lines[:, 2:4]-lines[:, :2]
    lengths = np.linalg.norm(delta, axis=1)
    center = np.asarray(anchor.center)
    a = (lines[:, :2]-center) @ axis
    b = (lines[:, 2:4]-center) @ axis
    low, high = np.minimum(a, b), np.maximum(a, b)
    lateral = np.abs(((lines[:, :2]+lines[:, 2:4])/2-center) @ normal)
    height = max(anchor.height, 5)
    along_offset = np.maximum.reduce([low, -high, np.zeros(len(lines))])
    ratio = np.clip((np.minimum(high, anchor.width/2)-np.maximum(low, -anchor.width/2))/anchor.width, 0, 1)
    minimum_length = max(52 if steel else 37, .39*anchor.width)
    candidates = ((np.abs(delta @ axis) >= .992*lengths) &
                  (lateral >= .61*height) & (lateral <= 3.2*height) &
                  (ratio >= .22) & (lengths >= minimum_length) &
                  (lines[:, 5] >= (.5 if steel else .23)))
    if wall:
        candidates &= lines[:, 4] >= 4
    if not candidates.any():
        return None
    cost = (lateral/height + 1.55*(1-ratio) + along_offset/height - .72*lines[:, 5]
            - .26*np.minimum(2, lengths/anchor.width))
    index = np.argmin(np.where(candidates, cost, np.inf))
    return merge_along(lines[index], lines)


def in_area(box, area, padding=0):
    return all(area.x-padding <= x <= area.x+area.width+padding and
               area.y-padding <= y <= area.y+area.height+padding for x, y in box.corners())


def scan_callouts(groups):
    for text, box in groups:
        text = text.upper().replace("×", "X")
        if (len(text) > 68 or re.match(r"^\s*(?:\d+\s*[.)]|NOTE\b)", text) or
                re.search(r"\b(?:INDICATES|CONNECTIONS?|REFER|DESIGN|TYPICAL DETAILS|SCHEDULE)\b", text)):
            continue
        if SUPPORT_WORD.search(text):
            yield "column", text, box
        elif WALL_WORD.search(text):
            yield "wall", text, box
        elif (STEEL.search(text) or BEAM_WORD.search(text)) and not re.search(r"\b(?:JOISTS|NAILS|BOLTS)\b", text):
            yield "beam", text, box


def scan_member_name(label, value, steel):
    if steel:
        return steel[0]
    kind = re.search(r"\b(TRANSFER BEAM|DROPPED BEAM|CRIPPLE WALL|SHEAR WALL|LEDGER|HEADER|HDR|LVL)\b", value)
    if not kind:
        return label.title()
    return {"LVL": "LVL beam", "HDR": "Header"}.get(kind[0], kind[0].capitalize())


def scan_supports(gray, inverse, angle, area, texts, residential):
    kernel = np.ones((4, 4), np.uint8)
    hits = []
    for limit in ((200, 217) if residential else (112, 168, 205)):
        marks = cv2.morphologyEx((gray < limit).astype(np.uint8), cv2.MORPH_OPEN, kernel)
        _, _, components, _ = cv2.connectedComponentsWithStats(marks)
        for x, y, width, height, pixels in components[1:]:
            if not (7 <= min(width, height) <= max(width, height) <= 26 and
                    max(width, height) <= 1.48*min(width, height) and pixels >= .65*width*height):
                continue
            box = displayed_box(Box(x, y, width, height), inverse, angle)
            if in_area(box, area) and not any(text_box.distance(box.center) < 1 for _, text_box in texts):
                hits.append(box)
    return hits


def repeat_supports(hits, anchors, residential):
    sizes = Counter(round(max(box.width, box.height)) for box in hits if min(box.width, box.height) > 8)
    mode = sizes.most_common(1)[0][0] if sizes else 0
    repeated = sum(n for size, n in sizes.items() if abs(size-mode) <= 2) >= 4
    for box in hits:
        near = min((label.distance(box.center) for label in anchors), default=1000)
        if near < 22:
            yield Proposal("column", box, .81, "Scanned post or column callout and compact support outline",
                           member="Post or column")
        elif residential and repeated and abs(max(box.width, box.height)-mode) <= 2.5:
            yield Proposal("column", box, .72, "Repeated square post symbol on the framing plan", member="Post")


def steel_span(line, anchor, rails, page_width):
    length = np.linalg.norm(line[2:4]-line[:2])
    if length < page_width*.15 or not len(rails):
        return line
    axis = (line[2:4]-line[:2])/length
    normal = np.array([-axis[1], axis[0]])
    starts, ends = rails[:, :2]-line[:2], rails[:, 2:4]-line[:2]
    a, b = starts @ normal, ends @ normal
    crosses = ((a*b < 0) & (abs(b-a) >= page_width*.13))
    if not crosses.any():
        return line
    intersections = (starts[crosses] + ((-a[crosses]/(b[crosses]-a[crosses]))[:, None] *
                                       (ends[crosses]-starts[crosses]))) @ axis
    along = (np.asarray(anchor.center)-line[:2]) @ axis
    previous = intersections[(intersections < along-18) & (intersections > -13)]
    following = intersections[(intersections > along+18) & (intersections < length+13)]
    start = max(0, previous.max()) if len(previous) else 0
    end = min(length, following.min()) if len(following) else length
    if end-start < .025*page_width:
        return line
    return np.array([*(line[:2]+start*axis), *(line[:2]+end*axis), *line[4:]])


def repeated_steel_tags(text, tagged):
    for name, anchor in text:
        if not re.fullmatch(r"D[. ]*O[.]?", name.upper()):
            continue
        angle = radians(anchor.rotation)
        normal = np.array([-sin(angle), cos(angle)])
        matches = []
        for value, box in tagged:
            if abs((box.rotation-anchor.rotation+90)%180-90) > 5:
                continue
            delta = np.array(box.center)-anchor.center
            if abs(delta @ normal) <= 1.7*max(anchor.height, box.height):
                matches.append((np.linalg.norm(delta), value))
        if matches:
            _, value = min(matches)
            yield value, anchor


def steel_columns(gray, bands, inverse, angle, area):
    axes = [[box for box in bands if box.width >= gray.shape[1]*.115],
            [box for box in bands if box.height >= gray.shape[0]*.12]]
    filled = cv2.morphologyEx((gray < 198).astype(np.uint8), cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    compact = cv2.morphologyEx(filled, cv2.MORPH_OPEN, np.ones((8, 8), np.uint8))
    _, _, components, _ = cv2.connectedComponentsWithStats(compact)
    candidates = []
    for x, y, width, height, pixels in components[1:]:
        if not (10 <= min(width, height) <= max(width, height) <= 22 and pixels >= .73*width*height):
            continue
        box = Box(x-1, y-1, width, height)
        if not all(any(rail.distance(box.center) < 3 for rail in axis) for axis in axes):
            continue
        candidates.append(box)
    centers = np.array([box.center for box in candidates]).reshape(-1, 2)
    supports = []
    for box in candidates:
        peers = (np.abs(centers-box.center) < 4).sum(axis=0)
        actual = displayed_box(box, inverse, angle)
        if max(peers) >= 4 and in_area(actual, area):
            supports.append(box)
            yield Proposal("column", actual, .83, "HSS column callout and repeated compact girder intersections",
                           member="HSS column")
    for axis in (0, 1):
        long_bands = axes[axis]
        for band in long_bands:
            stations = sorted(box.center[axis] for box in supports if band.distance(box.center) <= 3)
            if len(stations) != 2 or stations[-1]-stations[0] < 8*max(11, band.height if axis == 0 else band.width):
                continue
            start, end = stations
            middle = band.center[1-axis]
            box = (Box(start, middle-3, end-start, 6) if axis == 0 else
                   Box(middle-3, start, 6, end-start))
            yield Proposal("beam", displayed_box(box, inverse, angle), .78,
                           "Continuous steel framing stroke between two HSS columns", member="Steel girder")


def module_wall_tracks(gray, note, area):
    width = gray.shape[1]
    bands = [box for box in axis_bands(gray, round(width*.14), (171,), 5, (1, 18))
             if box.width >= width*.165 and box.x+box.width <= note.x+5 and
             box.x+box.width >= note.x-width*.09 and in_area(box, area)]
    groups = []
    for box in sorted(bands, key=lambda item: -item.width):
        for group in groups:
            if abs(box.x-group[0].x) < 7 and abs(box.width-group[0].width) < 9:
                group.append(box)
                break
        else:
            groups.append([box])
    tracks = []
    for group in groups:
        bundles = []
        for box in sorted(group, key=lambda item: item.y):
            if bundles and box.y-bundles[-1][-1].y < 10:
                bundles[-1].append(box)
            else:
                bundles.append([box])
        runs = [Box.corners_box(min(box.x for box in row), row[0].y,
                                max(box.x+box.width for box in row),
                                max(box.y+box.height for box in row)) for row in bundles if len(row) >= 2]
        if len(runs) >= 5:
            tracks.append(runs)
    if not tracks:
        return []
    runs = max(tracks, key=lambda track: (len(track), np.median([box.width for box in track])))
    # Repeated internal tracks match the typical cripple-wall detail.
    return runs


def hip_rafters(gray, walls):
    if len(walls) < 4:
        return
    x = max(0, int(min(box.x for box in walls))-13)
    end_x = min(gray.shape[1], ceil(max(box.x+box.width for box in walls))+13)
    spacing = float(np.median(np.diff([box.center[1] for box in walls])))
    y = max(0, int(walls[0].y-spacing*.95))
    end_y = min(gray.shape[0], ceil(walls[-1].y+walls[-1].height+spacing*.95))
    ink = cv2.morphologyEx((gray[y:end_y, x:end_x] < 195).astype(np.uint8)*255, cv2.MORPH_OPEN,
                           np.ones((5, 5), np.uint8))
    evidence = cv2.HoughLinesP(ink, 1, np.pi/360, 36, minLineLength=80, maxLineGap=24)
    if evidence is None:
        return
    lines = evidence[:, 0, :].astype(float) + [x, y, x, y]
    delta = np.abs(lines[:, 2:4]-lines[:, :2])
    lines = lines[(delta[:, 0] >= spacing*.35) & (delta[:, 1] >= spacing*1.4)]
    used = []
    for line in sorted(lines, key=lambda points: -np.linalg.norm(points[2:4]-points[:2])):
        line = extend_hip(gray, line, (x, y, end_x, end_y), spacing)
        box = line_box(np.array([*line, 10, .85]))
        widened = Box(box.x, box.y-3, box.width, box.height+6, box.rotation)
        if any(overlap(widened, other)[0] > box.width*box.height*.47 for other in used):
            continue
        used.append(box)
        yield Proposal("beam", box, .72, "Doubled hip rafter callout and heavy diagonal framing stroke",
                       member="Doubled hip rafter")


def extend_hip(gray, line, bounds, spacing):
    left, top, right, bottom = bounds
    points = line.reshape(2, 2).copy()
    outer = np.argmax(abs(points[:, 1]-(top+bottom)/2))
    start, inner = points[outer], points[1-outer]
    edge = top+3 if start[1] < inner[1] else bottom-4
    gap = abs(start[1]-edge)
    if not 13 <= gap <= spacing*.79:
        return line
    end = start+(edge-start[1])*(start-inner)/(start[1]-inner[1])
    if not left <= end[0] <= right:
        return line
    samples = start+np.linspace(.1, .93, 18)[:, None]*(end-start)
    offsets = np.array([-15, -14, -13, -4, -2, 0, 2, 4, 13, 14, 15])
    cols = np.clip(np.rint(samples[:, :1]+offsets).astype(int), 0, gray.shape[1]-1)
    pixels = gray[np.rint(samples[:, 1]).astype(int)[:, None], cols]
    center = np.median(pixels[:, 3:8], axis=1)
    outside = np.median(pixels[:, [0, 1, 2, 8, 9, 10]], axis=1)
    if np.mean((center < 205) & (outside-center > 24)) >= .60:
        points[outer] = end
    return points.ravel()


def module_roof(gray, area, text, registered_hips=()):
    captions = [box for value, box in text if re.search(r"\bROOF FRAMING PLAN\b", value, re.I)
                and abs(box.rotation) < 4]
    if not captions:
        return []
    bottom = min(captions, key=lambda box: box.y).y-12
    if bottom < area.y+area.height*.35:
        return []
    notes = [box for value, box in text if "CRIPPLE WALL" in value.upper() and box.x > gray.shape[1]*.58
             and abs(box.rotation) < 4 and box.y < bottom]
    if not notes:
        return []
    area = Box(area.x, area.y, area.width, bottom-area.y)
    tracks = module_wall_tracks(gray, notes[0], area)
    if len(tracks) < 5:
        return []
    walls = tracks[1:-1]
    proposals = [Proposal("wall", box, .78, "Typical cripple-wall callout and repeated framing tracks",
                          member="Cripple wall") for box in walls]
    if sum("HIP RAFTER" in value.upper() and box.y < bottom for value, box in text) >= 2:
        proposals.extend(hip_rafters(gray, walls))
    if any(re.search(r"\bRAFTERS?\b", value, re.I) and box.y < bottom for value, box in text):
        hips = registered_hips or [item.box for item in proposals if item.member == "Doubled hip rafter"]
        proposals.extend(module_framing(gray, tracks, hips))
    return proposals


def foundation_strips(gray, bands, inverse, angle, area):
    walls = []
    for box in bands:
        if min(box.width, box.height) < 6 or max(box.width, box.height) < 130:
            continue
        x0, y0 = int(box.x), int(box.y)
        patch = gray[y0:ceil(box.y+box.height), x0:ceil(box.x+box.width)]
        if .20 < np.mean((patch > 56) & (patch < 220)) and in_area(displayed_box(box, inverse, angle), area, 8):
            walls.append(box)
    if not walls:
        return
    core = suppress_duplicates([Proposal("wall", box, .86, "Continuous shaded foundation wall",
                                        member="Foundation wall") for box in walls])
    for item in core:
        item.box = displayed_box(item.box, inverse, angle)
        yield item
    thickness = int(np.median([min(box.width, box.height) for box in walls]))
    kernel = np.ones((max(10, thickness+5),)*2, np.uint8)
    ink = cv2.morphologyEx((gray < 219).astype(np.uint8), cv2.MORPH_OPEN, kernel)
    _, _, components, _ = cv2.connectedComponentsWithStats(ink)
    for x, y, width, height, pixels in components[1:]:
        if (min(width, height) >= thickness+4 and max(width, height) <= thickness*3.5 and
                pixels >= .60*width*height):
            box = displayed_box(Box(x, y, width, height), inverse, angle)
            if any(item.box.distance(box.center) <= thickness*1.2 for item in core):
                yield Proposal("column", box, .79, "Widened pier symbol on a shaded foundation wall", member="Pier")


def post_spans(supports, lines, scale):
    if len(supports) < 3:
        return
    points = np.array([item.box.center for item in supports])
    for axis in (0, 1):
        along, across = points[:, axis], points[:, 1-axis]
        for lateral in sorted(set(np.rint(across).astype(int))):
            matches = np.abs(across-lateral) <= 3.0
            positions = np.sort(along[matches])
            if len(positions) < 3 or positions[-1]-positions[0] < 90*scale:
                continue
            start, end = positions[0], positions[-1]
            parallel = (np.abs(lines[:, axis+2]-lines[:, axis]) >= 27*scale) & (
                np.abs(lines[:, 1-axis+2]-lines[:, 1-axis]) < 3)
            nearby = lines[parallel & (np.abs((lines[:, 1-axis]+lines[:, 1-axis+2])/2-lateral) <= 8)]
            if not len(nearby):
                continue
            spans = [(min(row[axis], row[axis+2]), max(row[axis], row[axis+2])) for row in nearby]
            covered = np.zeros(50, dtype=bool)
            sampling = np.linspace(start, end, 50)
            for a, b in spans:
                covered |= (sampling >= a-3) & (sampling <= b+3)
            if covered.mean() < .57:
                continue
            breadth = 7.5*scale
            box = (Box(start, lateral-breadth/2, end-start, breadth) if axis == 0 else
                   Box(lateral-breadth/2, start, breadth, end-start))
            yield Proposal("beam", box, .65, "Framing stroke aligned with three or more post symbols",
                           member="Beam at post line")


def angle_ocr_views(angle):
    if abs(angle) >= 7:
        return (angle, angle+90, angle+180, angle-90)
    return (45, -45, 90, -90)


def printed_text_stroke(box, texts):
    axis = 0 if box.width >= box.height else 1
    direction = radians(box.rotation + 90*axis)
    cx, cy = box.center
    length = max(box.width, box.height)
    ux, uy = cos(direction), sin(direction)
    covered = np.zeros(15, dtype=bool)
    along = np.linspace(-.47, .47, len(covered))*length
    for tag in texts:
        if (abs((tag.rotation-degrees(direction)+90) % 180-90) > 12
                or box.distance(tag.center) > tag.width*.54+tag.height):
            continue
        covered |= [tag.distance((cx+d*ux, cy+d*uy)) <= 1 for d in along]
        if covered.mean() >= .58:
            return True
    return False


def note_panels(text, width, height):
    panels = []
    for value, heading in text:
        if (abs(heading.rotation)>3 or heading.x < width*.62 or heading.y > height*.30 or
                not re.search(r"\b(?:FRAMING|ROOFING|GENERAL)\s+NOTES\b", value, re.I)):
            continue
        rows = [b for _, b in text if abs(b.rotation) < 3 and b.x > heading.x-.11*width
                and b.x < heading.x+.12*width and heading.y <= b.y < heading.y+.25*height]
        group = [heading]
        end = heading.y+heading.height
        for b in sorted(rows, key=lambda item: item.y):
            if b.y > end+2.1*heading.height:
                break
            group.append(b)
            end = max(end, b.y+b.height)
        if len(group) >= 5:
            panels.append(Box.corners_box(min(b.x for b in group)-10, heading.y-5,
                                          max(b.x+b.width for b in group)+8, end+6))
    return panels


def leader_tip(gray, anchor, lines, scale):
    """Follow the shoulder and sloping leg from a remote member note to its arrow."""
    if abs(anchor.rotation) > 9:
        return None
    points = lines[:, :4].reshape(-1, 2, 2)
    delta = points[:, 1]-points[:, 0]
    legs = points[(abs(delta[:, 1]) > 15*scale) & (abs(delta[:, 0]) > 6*scale)]
    shoulders = points[(abs(delta[:, 1]) <= 2.2*scale) & (abs(delta[:, 0]) >= 8*scale) &
                       (abs(delta[:, 0]) <= 4*anchor.height)]
    options = []
    for shoulder in shoulders:
        ordered = sorted(shoulder, key=lambda p: anchor.distance(p))
        near, elbow = ordered
        if (anchor.distance(near) > 1.6*anchor.height or
                abs(elbow[1]-anchor.center[1]) > .68*anchor.height):
            continue
        for leg in legs:
            a, b = sorted(leg, key=lambda p: np.linalg.norm(p-elbow))
            if np.linalg.norm(a-elbow) > 4*scale or anchor.distance(b) <= anchor.distance(a):
                continue
            length = np.linalg.norm(b-a)
            vec = (b-a)/length
            normal = np.array([-vec[1], vec[0]])
            samples = a+np.arange(0, round(length+195*scale))[:, None]*vec
            pixels = np.rint(samples[:, None]+np.arange(-2, 3)[None, :, None]*scale*normal).astype(int)
            ink = gray[np.clip(pixels[:,:,1], 0, gray.shape[0]-1),
                       np.clip(pixels[:,:,0], 0, gray.shape[1]-1)].min(axis=1) < 234
            blanks = np.convolve((~ink).astype(float), np.ones(max(4, round(7*scale))), 'valid')
            stop = np.flatnonzero((blanks >= max(4, round(7*scale))) & (np.arange(len(blanks)) > length*.8))
            if len(stop):
                last = max(0, stop[0]-1)
                tones = gray[np.clip(pixels[:,:,1], 0, gray.shape[0]-1),
                             np.clip(pixels[:,:,0], 0, gray.shape[1]-1)]
                dark = ((tones < 112).sum(axis=1) >= 2).astype(int)
                arrow = np.flatnonzero((np.convolve(dark, np.ones(3), "same") >= 3) &
                                       (np.arange(len(dark)) > length*.8) & (np.arange(len(dark)) <= last))
                if len(arrow):
                    last = min(last, arrow[-1]+round(5*scale))
                tip = samples[last]
                options.append((anchor.distance(near)+np.linalg.norm(a-elbow)-length*.025, tip))
    return min(options, key=lambda item:item[0])[1] if options else None


def leader_bearing(gray, tip, secondary, scale):
    """Locate a support where three or more neighboring joists end at the arrow tip."""
    options = []
    for axis in (0, 1):
        for end in (0, 1):
            stations = []
            for item in secondary:
                box = item.box
                if int(box.height > box.width) == axis or abs(box.rotation) > 1:
                    continue
                limits = (box.x, box.x+box.width) if axis == 1 else (box.y, box.y+box.height)
                lateral = limits[end]
                if abs(lateral-tip[1-axis]) < 12*scale:
                    stations.append((box.center[axis], lateral))
            if len(stations) < 3:
                continue
            stations.sort()
            for group in np.split(np.array(stations), np.flatnonzero(np.diff([s for s,_ in stations]) > 52*scale)+1):
                if len(group) < 3:
                    continue
                pitch = np.median(np.diff(group[:,0]))
                if pitch < 9*scale or not group[0,0]-pitch*.45 <= tip[axis] <= group[-1,0]+pitch*.45:
                    continue
                lateral = float(np.median(group[:,1]))
                start, stop = group[0,0]-pitch/2, group[-1,0]+pitch/2
                # Require a visible perpendicular bearing line at the inferred ends.
                image = gray if axis==0 else gray.T
                y = round(lateral)
                strip = image[max(0,y-4):y+5, max(0,round(start)):round(stop)]
                if not strip.size or (strip < 220).mean(axis=1).max() < .65:
                    continue
                w = 5*scale
                box = Box(start,lateral-w/2,stop-start,w) if axis==0 else Box(lateral-w/2,start,w,stop-start)
                options.append((box.distance(tip), stop-start, box))
    return min(options, key=lambda entry: (round(entry[0]/(4*scale)),entry[1]))[2] if options else None


def named_ridges(gray, framing, posts, scale, known_ridge):
    candidates = ridge_candidates(gray, framing, scale)
    found = []
    for axis, run, location, offset, label_width, value in ridge_words(gray, candidates, scale, known_ridge):
        lo, hi = run.start, run.end
        bearings = [p.box.center[axis] for p in posts
                    if abs(p.box.center[1-axis]-run.station) <= 8*scale]
        before = [s for s in bearings if lo-45*scale <= s <= lo+34*scale and s < location-label_width*.4]
        after = [s for s in bearings if hi-34*scale <= s <= hi+45*scale and s > location+label_width*.4]
        if before:
            lo = min(before,key=lambda p:abs(p-lo))
        if after:
            hi = min(after,key=lambda p:abs(p-hi))
        if hi-lo < 45*scale:
            continue
        box = (Box(lo,run.station-2.5*scale,hi-lo,5*scale) if axis==0 else
               Box(run.station-2.5*scale,lo,5*scale,hi-lo))
        found.append((offset, location, axis, run.station,
                      Proposal("beam", box, .84, f"{value} lettering beside a continuous line crossing "
                               "a bank of rafters. Verify bearing endpoints.", member="Roof ridge")))
    used = []
    for offset, location, axis, station, item in sorted(found, key=lambda v:
            3*v[0]-max(v[4].box.width, v[4].box.height)):
        if any(a==axis and abs(s-station)<19*scale and box.distance(item.box.center)<10*scale
               for a,s,box in used):
            continue
        used.append((axis, station, item.box))
        yield item


def identify_post_line_ridges(proposals, text, scale):
    for value, anchor in text:
        if not re.search(r"\bRIDGE (?:BEAM|BOARD)\b", value, re.I):
            continue
        for item in proposals:
            if item.member != "Beam at post line":
                continue
            box = item.box
            axis = int(box.height>box.width)
            if (abs((anchor.rotation-90*axis+90)%180-90)<10 and
                    box.distance(anchor.center)<max(20*scale,1.45*anchor.height) and
                    abs(box.center[axis]-anchor.center[axis])<max(box.width,box.height)*.47):
                item.member = "Ridge beam" if "BEAM" in value.upper() else "Ridge board"
                item.evidence += f" / {value}"
                item.score = .85


def detect_scan(result, *, allow_ocr=True, registered=None):
    gray = np.asarray(result.image.convert("L"))
    height, width = gray.shape
    area = Box(width*.047, height*.052, width*.875, height*.84)
    text = []
    if allow_ocr:
        try:
            text = read_scan_text(gray, (0,))
        except (OSError, TimeoutExpired, ValueError) as error:
            result.notes.append(f"Local OCR was unavailable. {error}")
    context = f"{result.source.stem} {' '.join(value for value, _ in text)}".upper()
    notes = [box.x for value, box in text if box.x >= .70*width
             and re.search(r"\b(?:FRAMING|ROOFING|GENERAL)\s+NOTES\b", value, re.I) and box.y < height*.32]
    if notes:
        area = Box(area.x, area.y, min(notes)-area.x-5, area.height)
    raw = detected_lines(gray, area)
    angle = framing_angle(raw, width)
    if allow_ocr and text:
        left, top = int(area.x), int(area.y)
        body = gray[top:ceil(area.y+area.height), left:ceil(area.x+area.width)]
        try:
            text.extend(read_scan_text(body, angle_ocr_views(angle), (left, top)))
        except (OSError, TimeoutExpired, ValueError):
            result.notes.append("Angled callouts could not be read. Check angled members during review.")
    page_text = text
    seen = set()
    body_text = []
    for value, box in text:
        key = (value.casefold(), round(box.center[0]/5), round(box.center[1]/5))
        if in_area(box, area) and key not in seen:
            seen.add(key)
            body_text.append((value, box))
    text = body_text
    callouts = list(scan_callouts(text))
    result.callouts = list(dict.fromkeys(value for _, value, _ in callouts))
    sx, sy = result.width/width, result.height/height
    result.text_bounds = [text_box for _, box in text
                          if (text_box := display_pdf_box(box, sx, sy)).inside(result.width, result.height)]
    deskewed, inverse = rotate_view(gray, angle)
    residential = abs(angle) < 3 and (
        "INDICATES POST" in context or len([line for line in raw if .15 <= line[5] <= .46 and line[4] <= 5]) > 100
    )
    hips = []
    if registered and registered.get("scope")=="hip assemblies":
        hips = [display_pdf_box(box,1/sx,1/sy) for e in registered["members"] if e["id"].startswith("R")
                for segment in e["segments"]
                if (box:=trace_box(segment,e["width"])) is not None]
    modules = module_roof(gray, area, page_text, hips) if not angle else []
    if modules:
        result.notes.append("Traced repeated rafters and wall tracks in the factory roof plan view.")
        return [Proposal(item.label, display_pdf_box(item.box, sx, sy), item.score, item.evidence, member=item.member)
                for item in modules]
    column_tags = [box for label, _, box in callouts if label == "column"]
    columns = scan_supports(deskewed, inverse, angle, area, text, residential)
    proposals = list(repeat_supports(columns, column_tags, residential))
    if "FOUNDATION" in result.source.stem.upper() or "FOUNDATION PLAN" in context:
        fills = list(axis_bands(deskewed, max(110, width//29), (210,), 3, (6, 35)))
        proposals.extend(foundation_strips(deskewed, fills, inverse, angle, area))
    bands = list(axis_bands(deskewed, 32, (168, 224), 5, (1, 27)))
    lines = np.vstack((raw, band_segments(bands, inverse, deskewed)))
    tagged = [(value, box) for label, value, box in callouts if label == "beam" and STEEL.search(value)]
    steel_bands = list(axis_bands(deskewed, max(100, width//29), (180,), 7, (2, 18))) if len(tagged) >= 4 else []
    rails = band_segments(steel_bands, inverse, deskewed)
    if any(re.search(r"\bHSS\b.*\bCOLUMN\b", value, re.I) for _, value, _ in callouts) and steel_bands:
        proposals.extend(steel_columns(deskewed, steel_bands, inverse, angle, area))
    repeated = [("beam", value, box) for value, box in repeated_steel_tags(text, tagged)]
    remote = []
    for index, (label, value, anchor) in enumerate([*callouts, *repeated]):
        if label == "column":
            continue
        if residential and re.search(r"\b(?:LEDGER|DROPPED BEAM)\b", value):
            tip = leader_tip(gray, anchor, raw, width/3500)
            if tip is not None:
                remote.append((value, tip))
                continue
            if re.search(r"\b(?:PROVIDE|ATTACHED TO|BOLTS)\b", value):
                continue
        steel = STEEL.search(value)
        matched = member_match(anchor, lines, wall=label == "wall", steel=bool(steel))
        if matched is not None:
            if steel:
                matched = steel_span(matched, anchor, rails, width)
            candidate = line_box(matched, 7 if label == "wall" else 5)
            if (residential and re.search(r"\b(?:HDR|HEADER)\b", value) and "CONT" not in value and
                    max(candidate.width, candidate.height) > min(.19*width, max(150, 5.25*anchor.width))):
                continue
            name = scan_member_name(label, value, steel)
            is_repeat = index >= len(callouts)
            score = .77 if is_repeat else (.84 if steel else .77)
            evidence = f"D.O. repeating {value}" if is_repeat else value
            proposals.append(Proposal(label, candidate, score, f"{evidence} / local OCR and aligned strokes", member=name))
    if residential:
        support_items = suppress_duplicates([item for item in proposals if item.label == "column"])
        proposals.extend(post_spans(support_items, lines, width/3400))
    floor = re.search(r"\bFLOOR[\s_-]+FRAMING[\s_-]+PLAN\b", context)
    roof = re.search(r"\bROOF[\s_-]+FRAMING[\s_-]+PLAN\b", context)
    member = ("Floor joist" if floor and re.search(r"\bJOISTS?\b", context) else
              "Roof rafter" if roof and re.search(r"\bRAFTERS?\b", context) else None)
    if member:
        forward = cv2.invertAffineTransform(inverse)
        corners = np.array([forward @ np.array([x, y, 1.]) for x, y in area.corners()])
        low, high = corners.min(axis=0), corners.max(axis=0)
        view = Box.corners_box(*low, *high)
        framing = []
        text_boxes = [b for _, b in text]
        panels = note_panels(page_text, width, height)
        for item in raster_framing(deskewed, view, member, width/3500):
            item.box = displayed_box(item.box, inverse, angle)
            if (not any(panel.distance(item.box.center)==0 for panel in panels)
                    and not printed_text_stroke(item.box, text_boxes)):
                framing.append(item)
        if member == "Roof rafter" and abs(angle) < .1 and not registered:
            identify_post_line_ridges(proposals, text, width/3500)
            proposals.extend(roof_diagonals(gray, framing, width/3500))
            if allow_ocr:
                try:
                    known = any(re.search(r"\bRIDGE\s+(?:BEAM|BOARD)\b", v, re.I) for v,_ in page_text)
                    ridges = list(named_ridges(gray, framing, [p for p in proposals if p.label=="column"],
                                               width/3500, known))
                    proposals.extend(ridges)
                    bearings = [p for p in proposals if p.member in {"Roof ridge", "Ridge beam", "Ridge board"}]
                    framing = list(split_at_ridges(framing, bearings, width/3500))
                except (OSError, TimeoutExpired, ValueError):
                    result.notes.append("Ridge callouts could not be verified. Check spans through roof ridges.")
        for value, tip in remote:
            bearing = leader_bearing(gray, tip, framing, width/3500)
            if bearing:
                name = "Ledger" if "LEDGER" in value else "Dropped beam"
                proposals.append(Proposal("beam", bearing, .84, f"{value} / leader tip and bearing at joist ends",
                                          member=name))
        proposals.extend(framing)
    result.notes.append("Image-based labels use local OCR and visible plan geometry. Review placement and missing members.")
    return [Proposal(item.label, display_pdf_box(item.box, sx, sy), item.score, item.evidence, member=item.member)
            for item in proposals if in_area(item.box, area, 8)]


def display_pdf_box(box, sx, sy):
    return Box(float(box.x*sx), float(box.y*sy), float(box.width*sx), float(box.height*sy), float(box.rotation))
