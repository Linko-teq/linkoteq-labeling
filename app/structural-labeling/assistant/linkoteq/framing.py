"""Individual joists and rafters supported by repeated, visible framing geometry."""

from bisect import bisect_left, bisect_right
from collections import Counter
from dataclasses import dataclass
from itertools import groupby
from math import cos, radians, sin
from statistics import median
import re

import numpy as np

from .geometry import Box, Proposal


def section_joists(gray, zone):
    """Locate individually cross-marked joist cuts between the two section lines."""
    left,top,right,bottom = (round(coord) for coord in zone)
    depth = bottom-top
    left,right = max(0,left-depth), min(gray.shape[1],right+depth)
    first,last = max(0,top-depth), min(gray.shape[0],bottom+depth+1)
    if depth<5 or right-left<5*depth or last<=first:
        return
    ink = gray[first:last,left:right] < 175
    dark_rows = np.flatnonzero(ink.mean(axis=1)>.78)
    middle = (top+bottom)/2-first
    upper,lower = dark_rows[dark_rows<middle], dark_rows[dark_rows>middle]
    if not len(upper) or not len(lower):
        return
    upper,lower = int(upper[-1]),int(lower[0])
    height = lower-upper
    if not depth*.55<height<depth*1.8:
        return
    section = ink[upper+2:lower-1]
    edges=[]
    for visible, runs in groupby(enumerate(section.mean(axis=0)>.70), key=lambda sample:sample[1]):
        if visible:
            columns=[col for col,_ in runs]
            edges.append((columns[0],columns[-1]))
    cuts=[]
    for (x0,x1),(u0,u1) in zip(edges,edges[1:]):
        if .12*height < u0-x1 < .50*height and .20 < section[:,x1+1:u0].mean() < .78:
            cuts.append(Box(left+x0,first+upper,u1-x0+1,height))
    if len(cuts)<4:
        return
    centers = np.array([cut.center[0] for cut in cuts])
    pitch = np.median(np.diff(centers))
    if pitch<=height or (np.abs(np.diff(centers)-pitch)<pitch*.14).sum()<3:
        return
    yield from cuts


@dataclass(frozen=True)
class Run:
    station: float
    start: float
    end: float
    width: float

    @property
    def length(self):
        return self.end - self.start

    def box(self, axis, width):
        if axis == 0:
            return Box(self.start, self.station-width/2, self.length, width)
        return Box(self.station-width/2, self.start, width, self.length)


def common_length(a, b):
    return max(0, min(a.end, b.end) - max(a.start, b.start))


def joist_schedule(groups):
    """Read size-to-role associations from actual schedule rows."""
    roles = [b for text, b in groups if re.fullmatch(r"Joists?", text.strip(), re.I)]
    tags = set()
    for role in roles:
        cells = [(role.x-box.x-box.width, value.upper()) for value, box in groups
                 if re.fullmatch(r"(?=[A-Z0-9.-]*\d)[A-Z0-9.-]+", value, re.I)
                 and abs(box.center[1]-role.center[1]) < role.height*.5
                 and 0 < role.x-box.x-box.width < role.height*10]
        if cells:
            tags.add(min(cells)[1])
    return tags


def joist_quantity_notes(groups, tags, proposals):
    headers = [b for text, b in groups if re.fullmatch(r"(?:COUNT|QTY\.?|QUANTITY)", text, re.I)]
    counts = Counter(p.member for p in proposals)
    for tag, anchor in groups:
        if tag.upper() not in tags:
            continue
        for header in headers:
            if header.y >= anchor.y or header.x <= anchor.x:
                continue
            cells = [int(v) for v, b in groups if v.isdecimal()
                     and abs(b.center[1]-anchor.center[1]) < .55*anchor.height and
                     abs(b.center[0]-header.center[0]) < max(header.width, 5*anchor.height)]
            if len(cells)==1:
                seen = counts[f"{tag.upper()} joist"]
                if seen != cells[0]:
                    yield f"{tag} joists: {seen} traced in the plan, {cells[0]} listed in the schedule. Check the difference."
                break


def vector_bank(runs, anchor, axis):
    """Seed a bank at its size callout and follow neighboring CAD strokes to each end."""
    across, along = anchor.center[1-axis], anchor.center[axis]
    neighborhood = max(anchor.width, anchor.height)
    near = [r for r in runs if abs(r.station-across) <= 2*neighborhood and
            r.start < along < r.end and r.length >= 3*min(anchor.width, anchor.height)]
    best = None
    for seed in sorted(near, key=lambda r: abs(r.station-across))[:6]:
        aligned = sorted({r.station for r in near if r.width == seed.width and
                          max(abs(r.start-seed.start), abs(r.end-seed.end)) < max(.6, seed.length*.035)})
        gaps = [b-a for a, b in zip(aligned, aligned[1:]) if b-a > seed.width*2]
        if len(gaps) < 3:
            continue
        pitch = median(gaps)
        gaps = [gap for gap in gaps if abs(gap-pitch) <= max(.16, pitch*.09)]
        if len(gaps) < 3:
            continue
        pitch = median(gaps)
        rank = (len(gaps), -abs(seed.station-across))
        if best is None or rank > best[0]:
            best = rank, seed, pitch
    if best is None:
        return []
    _, seed, pitch = best
    stations = [r.station for r in runs]
    bank = [seed]
    for direction in (-1, 1):
        previous = seed
        while True:
            found = None
            for steps in (1, 2, 3):
                target = previous.station + direction*pitch*steps
                tolerance = min(pitch*.22, max(.155, pitch*.075)*steps)
                candidates = runs[bisect_left(stations, target-tolerance):bisect_right(stations, target+tolerance)]
                options = []
                for run in candidates:
                    if run.width != seed.width:
                        continue
                    nearest_end = min(abs(run.start-previous.start), abs(run.end-previous.end))
                    distance = max(abs(run.start-previous.start), abs(run.end-previous.end))
                    if (common_length(run, previous) < .65*min(run.length, previous.length)
                            or nearest_end > max(.6, seed.length*.075)
                            or distance > max(1.5*pitch*steps, seed.length*.22)):
                        continue
                    # An outer wall face can land on the next joist station.
                    # Its second parallel face has nearly identical endpoints.
                    close = runs[bisect_left(stations, run.station-.28*pitch):
                                 bisect_right(stations, run.station+.28*pitch)]
                    if any(run.width < abs(other.station-run.station) and
                           max(abs(other.start-run.start), abs(other.end-run.end)) < max(1.7, pitch*.3)
                           for other in close):
                        continue
                    options.append((abs(run.station-target)/pitch + distance/seed.length, run))
                if options:
                    found = min(options, key=lambda option: option[0])[1]
                    break
            if found is None:
                break
            bank.append(found)
            previous = found
    return [(r, pitch) for r in bank]


def scheduled_joists(lines, plan_groups, tags):
    anchors = [(text.upper(), box) for text, box in plan_groups if text.strip().upper() in tags]
    if not anchors:
        return
    axes = [[], []]
    for line in lines:
        dx, dy = (abs(b-a) for a, b in zip(line.start, line.end))
        axis = int(dy > dx)
        if min(dx, dy) > .035 or max(dx, dy) < 1.3:
            continue
        start, end = sorted((line.start[axis], line.end[axis]))
        station = (line.start[1-axis]+line.end[1-axis])/2
        axes[axis].append(Run(station, start, end, line.stroke))
    for runs in axes:
        runs.sort(key=lambda r: r.station)
    for tag, anchor in anchors:
        banks = [vector_bank(runs, anchor, axis) for axis, runs in enumerate(axes)]
        axis = int(len(banks[1]) > len(banks[0]))
        for run, pitch in banks[axis]:
            width = min(.46*pitch, max(2.2*run.width, pitch*.1))
            yield Proposal("beam", run.box(axis, width), .90,
                           f"{tag} joist schedule row, local size callout and individual CAD stroke",
                           member=f"{tag} joist")


def raster_runs(oriented, scale):
    """Trace continuous ink along rows and group antialiased pixels of the same stroke."""
    import cv2

    def kernel(along, across):
        return np.ones((max(1, round(across*scale)), max(1, round(along*scale))), np.uint8)
    background = cv2.morphologyEx(oriented, cv2.MORPH_CLOSE, kernel(1, 13))
    ink = ((cv2.subtract(background, oriented) >= 16) & (oriented < 244)).astype(np.uint8)
    ink = cv2.morphologyEx(ink, cv2.MORPH_CLOSE, kernel(5, 1))
    ink = cv2.morphologyEx(ink, cv2.MORPH_OPEN, kernel(24, 1))
    active, finished = [], []
    join = max(2, round(3*scale))
    for row, pixels in enumerate(ink):
        remaining = []
        for cluster in active:
            if row-cluster[-1][0] <= join and row-cluster[0][0] <= 2*join:
                remaining.append(cluster)
            else:
                finished.append(cluster)
        active = remaining
        edges = np.flatnonzero(np.diff(pixels, prepend=np.uint8(0), append=np.uint8(0)))
        for start, end in edges.reshape(-1, 2):
            start, end = int(start), int(end)
            options = []
            for cluster in active:
                _, a, b = cluster[-1]
                coverage = min(end, b)-max(a, start)
                if coverage >= .58*min(b-a, end-start):
                    options.append((coverage/max(end-start, b-a), cluster))
            if options:
                max(options, key=lambda item: item[0])[1].append((row, start, end))
            else:
                active.append([(row, start, end)])
    finished.extend(active)
    runs = []
    for cluster in finished:
        major = max(b-a for _, a, b in cluster)
        rows = [(pos, a, b) for pos, a, b in cluster if b-a >= .54*major]
        across = [pos for pos, _, _ in rows]
        station = (min(across)+max(across))/2
        start, end = min(a for _, a, _ in rows), max(b for _, _, b in rows)
        width = max(across)-min(across)+1
        if width <= 6*scale:
            runs.append(Run(station, start, end, width))
    return sorted(runs, key=lambda run: run.station)


def raster_pitches(runs, extent, scale):
    """Measure frequent neighbor distances across individual cross sections of the plan."""
    votes = Counter()
    for cut in np.arange(10*scale, extent, 18*scale):
        centers = [r.station for r in runs if r.start <= cut < r.end and r.length > 26*scale]
        gaps = np.diff(centers)
        votes.update(round(float(gap)/scale) for gap in gaps if 12*scale <= gap <= 84*scale)
    if not votes:
        return []
    peaks = []
    for p in sorted(votes, key=lambda x: -sum(votes[x+k] for k in (-1, 0, 1))):
        nearby = [(p+k, votes[p+k]) for k in (-1, 0, 1)]
        total = sum(n for _, n in nearby)
        if total < max(7, .055*max(votes.values())) or any(abs(p-q/scale) <= 3 for q in peaks):
            continue
        peaks.append(scale*sum(k*n for k, n in nearby)/total)
    return peaks[:6]


def raster_bank(runs, pitches, scale):
    """Require a chain of observed parallel members with a shared span and pitch."""
    stations = [r.station for r in runs]
    for r in runs:
        best = None
        for pitch in pitches:
            if r.length < max(28*scale, .83*pitch):
                continue
            tol = min(2.3*scale, pitch*.10)
            neighbors = []
            for direction in (-1, 1):
                last = r
                for step in range(1, 5):
                    target = r.station + direction*step*pitch
                    close = runs[bisect_left(stations, target-tol):bisect_right(stations, target+tol)]
                    options = [n for n in close if common_length(r, n) >=
                               max(7*scale, .58*min(n.length, r.length)) and
                               min(abs(last.start-n.start), abs(last.end-n.end)) <= max(13*scale, pitch*1.24)]
                    if not options:
                        break
                    last = max(options, key=lambda n: common_length(r, n))
                    neighbors.append(last)
            if len(neighbors) < 3:
                continue
            # A grid extending beyond the bay would share only a short part of its span.
            coverage = max(common_length(r, n) for n in neighbors)/r.length
            if coverage < .58:
                continue
            rank = len(neighbors), coverage
            if best is None or rank > best[0]:
                best = rank, pitch
        if best is not None:
            yield r, best[1], best[0][0]


def raster_framing(gray, bounds, member, scale):
    """Use only strokes within this plan view or bearing bay, in full image coordinates."""
    left, top = max(0, round(bounds.x)), max(0, round(bounds.y))
    right = min(gray.shape[1], round(bounds.x+bounds.width))
    bottom = min(gray.shape[0], round(bounds.y+bounds.height))
    view = gray[top:bottom, left:right]
    if min(view.shape, default=0) < 12:
        return
    candidates = []
    matches = []
    for axis, oriented in enumerate((view, view.T)):
        runs = raster_runs(np.ascontiguousarray(oriented), scale)
        pitches = raster_pitches(runs, oriented.shape[1], scale)
        candidates.append(runs)
        for run, pitch, neighbors in raster_bank(runs, pitches, scale):
            matches.append((axis, run, pitch, neighbors))
    if not matches:
        return
    strength = Counter()
    for _, run, pitch, neighbors in matches:
        strength[round(pitch/scale)] += run.length*neighbors
    dominant = max(strength, key=strength.get)*scale
    # A small porch can use a different framing spacing with too few strokes to
    # make the sheet-wide histogram. Seek it locally and still require drawn neighbors.
    for axis, runs in enumerate(candidates):
        options = [dominant*r for r in (.75, 1.5)
                   if not any(a == axis and abs(p-dominant*r) <= 1.2*scale for a, _, p, _ in matches)]
        if options:
            matches.extend((axis, run, pitch, n) for run, pitch, n in raster_bank(runs, options, scale))
    kept = [[], []]
    for axis, run, pitch, neighbors in sorted(matches, key=lambda hit: (-hit[1].length, -hit[3])):
        # Short parallel strokes also occur in stair symbols and rows of text.
        # A different spacing needs an independently established framing bank.
        if (abs(pitch/dominant-1) > .065 and
                (not any(abs(pitch/dominant-ratio) < .04 for ratio in (.75, 1.2, 1.5, 2))
                 or run.length < 1.72*pitch)):
            continue
        if any(abs(other.station-run.station) < .15*pitch and
               common_length(run, other) >= .72*run.length for other in kept[axis]):
            continue
        kept[axis].append(run)
        width = min(.22*pitch, max(3*scale, run.width))
        local = run.box(axis, width)
        box = Box(local.x+left, local.y+top, local.width, local.height)
        score = .81 if neighbors >= 5 else .72
        yield Proposal("beam", box, score, f"Individual framing stroke with {neighbors} parallel "
                       f"neighbors at a measured {pitch:.1f} px spacing in the rendered view", member=member)


def hip_limits(hips, ordinates, left, right):
    limits = []
    for outside, side in ((left, -1), (right, 1)):
        x = np.full(len(ordinates), float(outside))
        for box in hips:
            cx, cy = box.center
            angle = radians(box.rotation)
            if (cx-(left+right)/2)*side <= 0 or abs(sin(angle)) < .4:
                continue
            low, high = sorted((cy-.5*box.width*sin(angle), cy+.5*box.width*sin(angle)))
            use = (ordinates >= low-7) & (ordinates <= high+7)
            line = cx + (ordinates-cy)*cos(angle)/sin(angle)
            x[use] = np.maximum(x[use], line[use]) if side < 0 else np.minimum(x[use], line[use])
        limits.append(x)
    return limits


def paired_stations(oriented, spans, scale):
    """Score both drawn edges over the available length; reject one-line dimension strings."""
    hits = []
    inner, outer = max(2, round(2*scale)), max(4, round(5*scale))
    for k, (start, end) in enumerate(spans):
        start, end = max(0, int(np.ceil(start))), min(oriented.shape[1], int(end))
        if end-start < max(10, 13*scale) or k < outer or k+outer >= len(oriented):
            continue
        strip = oriented[k-outer:k+outer+1, start:end]
        a = strip[outer-inner:outer].min(axis=0)
        b = strip[outer+1:outer+inner+1].min(axis=0)
        both = np.maximum(a, b).astype(np.int16)
        outside = np.maximum(strip[0], strip[-1]).astype(np.int16)
        visible = (both < 215) & (outside-both > 28)
        coverage = visible.mean()
        if coverage >= .50:
            # Ignore isolated pixels at the ends, including text and grid intersections.
            window = max(3, round(5*scale))
            support = np.flatnonzero(np.convolve(visible.astype(int), np.ones(window), "valid") >= window-1)
            if len(support):
                hits.append((k, start+support[0], start+support[-1]+window,
                             float(coverage), float(np.maximum(0,outside-both).mean())))
    # Neighboring responses to the same pair of edges describe one member.
    peaks = []
    for hit in hits:
        if not peaks or hit[0]-peaks[-1][-1][0] > inner:
            peaks.append([])
        peaks[-1].append(hit)
    return [max(group, key=lambda hit: (hit[3],hit[4]))[:4] for group in peaks]


def module_framing(gray, tracks, hips):
    """Bound each observed rafter by its bearing walls and the actual diagonal hip."""
    scale = gray.shape[1]/3500
    left = round(median([b.x for b in tracks]))
    right = round(median([b.x+b.width for b in tracks]))
    # The repeated wall tracks terminate at the inside faces of the perimeter.
    all_peaks = []
    for first, second in zip(tracks, tracks[1:]):
        y0, y1 = int(first.y+first.height), int(second.y)
        ys = np.arange(y0, y1)
        hip_left, hip_right = hip_limits(hips, ys, left, right)
        view = gray[y0:y1, left:right]
        cuts = []
        for x in range(left, right):
            inside = np.flatnonzero((x >= hip_left+2*scale) & (x <= hip_right-2*scale))
            cuts.append((inside[0], inside[-1]+1) if len(inside) else (0, 0))
        tracks_v = paired_stations(view.T, cuts, scale)
        all_peaks.append((1, left, y0, tracks_v))
        if len(hips) >= 2:
            # Keep both wings separate even when their jacks share the same station.
            for spans in (zip(np.zeros(len(ys)), hip_left-left-2*scale),
                          zip(hip_right-left+2*scale, np.full(len(ys), right-left))):
                all_peaks.append((0, left, y0, paired_stations(view, spans, scale)))
    gaps = [d for axis, _, _, peaks in all_peaks if axis == 1
            for d in np.diff([hit[0] for hit in peaks]) if 11*scale <= d <= 82*scale]
    if len(gaps) < 4:
        return
    pitch = median(gaps)
    for axis, ox, oy, peaks in all_peaks:
        # Missing jacks at the narrow end of a hip may leave only one visible
        # station in the bay. The other bays supply the station reference.
        ref = [p[0]+(rx if axis else ry) for a, rx, ry, hits in all_peaks if a==axis for p in hits]
        for k, start, end, coverage in peaks:
            station = k+(ox if axis else oy)
            aligned = {round((s-station)/pitch) for s in ref
                       if abs(s-station) > pitch*.7 and
                       abs((s-station)/pitch-round((s-station)/pitch)) <= .085}
            if len(aligned) < 2:
                continue
            local = Run(k, start, end, 4*scale).box(axis, 4.5*scale)
            box = Box(local.x+ox, local.y+oy, local.width, local.height)
            yield Proposal("beam", box, .87 if coverage >= .82 else .76,
                           "Rafter callout, two visible parallel edges and matching stations. "
                           "Span ends at a bearing track or hip.", member="Common rafter" if axis else "Jack rafter")


def roof_diagonals(gray, rafters, scale):
    """Locate a hip or valley where two perpendicular banks of rafters terminate."""
    import cv2
    endpoints = []
    for item in rafters:
        b = item.box
        axis = int(b.height > b.width)
        if abs(b.rotation) > .1:
            continue
        ends = ((b.x, b.center[1]), (b.x+b.width, b.center[1])) if not axis else (
            (b.center[0], b.y), (b.center[0], b.y+b.height))
        endpoints.extend((x, y, axis) for x, y in ends)
    if len(endpoints) < 16:
        return
    points = np.array(endpoints)
    xy, family = points[:, :2], points[:, 2]
    mask = np.zeros(gray.shape, np.uint8)
    for x, y in xy:
        cv2.circle(mask, (round(x), round(y)), max(2, round(3*scale)), 255, -1)
    hints = cv2.HoughLinesP(mask, 1, np.pi/360, max(12, round(19*scale)),
                            minLineLength=round(84*scale), maxLineGap=round(94*scale))
    if hints is None:
        return
    candidates = []
    for hint in hints[:, 0].astype(float):
        origin, delta = hint[:2], hint[2:]-hint[:2]
        axis = delta/np.linalg.norm(delta)
        if min(abs(axis)) < .245:
            continue
        normal = np.array([-axis[1], axis[0]])
        distance = abs((xy-origin) @ normal)
        projected = (xy-origin) @ axis
        order = np.flatnonzero(distance < 5*scale)
        order = order[np.argsort(projected[order])]
        for ids in np.split(order, np.flatnonzero(np.diff(projected[order]) > 90*scale)+1):
            if len(ids) < 6 or min(np.bincount(family[ids].astype(int), minlength=2)) < 2:
                continue
            center = xy[ids].mean(axis=0)
            _, _, directions = np.linalg.svd(xy[ids]-center, full_matrices=False)
            unit = directions[0]
            lateral = np.array([-unit[1], unit[0]])
            offsets = (xy[ids]-center) @ unit
            lo, hi = min(offsets), max(offsets)
            if hi-lo < 98*scale:
                continue
            # The coincident endpoints nominate a line. Require actual continuous
            # ink along that line, including between the rafter stations.
            best = None
            along = np.linspace(lo, hi, max(45, round((hi-lo)/3)))
            for shift in np.arange(-4, 4.5, .5)*scale:
                samples = center+shift*lateral+along[:, None]*unit
                def values(offset):
                    grid = np.rint(samples+offset*lateral).astype(int)
                    return gray[np.clip(grid[:,1], 0, gray.shape[0]-1),
                                np.clip(grid[:,0], 0, gray.shape[1]-1)].astype(float)
                middle = np.minimum(values(-.5), values(.5))
                outside = np.maximum(values(-4*scale), values(4*scale))
                strength = np.mean((middle < 243) & (outside-middle > 13))
                if best is None or strength > best[0]:
                    best = strength, shift
            if best[0] < .61:
                continue
            center = center+best[1]*lateral+(lo+hi)/2*unit
            angle = float((np.degrees(np.arctan2(unit[1], unit[0]))+90) % 180-90)
            thickness = 5*scale
            box = Box(center[0]-(hi-lo)/2, center[1]-thickness/2, hi-lo, thickness, angle)
            candidates.append((len(ids), best[0], box))
    chosen = []
    for _, _, box in sorted(candidates, key=lambda c: (-c[2].width, -c[1])):
        ends = box.corners()
        midpoints = [((ends[i][0]+ends[j][0])/2, (ends[i][1]+ends[j][1])/2) for i,j in [(0,3),(1,2)]]
        if any(abs((other.rotation-box.rotation+90)%180-90)<4 and
               max(other.distance(p) for p in midpoints)<18*scale for other in chosen):
            continue
        chosen.append(box)
        yield Proposal("beam", box, .74, "Continuous sloped stroke at the ends of two perpendicular rafter banks. "
                       "Verify the junction and both endpoints.", member="Hip or valley member")


def ridge_candidates(gray, rafters, scale):
    """Candidate axial ridge lines must cross a bank of rafters, or lie between two banks."""
    if not rafters:
        return []
    rows = [[], []]
    for item in rafters:
        b = item.box
        axis = int(b.height > b.width)
        along, cross = (b.y, b.x) if axis else (b.x, b.y)
        rows[axis].append(Run(cross+min(b.width,b.height)/2, along, along+max(b.width,b.height), 1))
    left = max(0, int(min(p.box.x for p in rafters))-6)
    top = max(0, int(min(p.box.y for p in rafters))-6)
    right = int(max(p.box.x+p.box.width for p in rafters))+6
    bottom = int(max(p.box.y+p.box.height for p in rafters))+6
    view = gray[top:bottom, left:right]
    out = []
    for axis, oriented in enumerate((view, view.T)):
        lateral, along = (top, left) if not axis else (left, top)
        for run in raster_runs(np.ascontiguousarray(oriented), scale):
            if run.length < 95*scale:
                continue
            station = run.station+lateral
            crossed = sorted({r.station for r in rows[1-axis] if
                              r.start+8*scale < station < r.end-8*scale
                              and run.start+along <= r.station <= run.end+along})
            for bank in np.split(crossed, np.flatnonzero(np.diff(crossed)>78*scale)+1):
                if len(bank)<4 or bank[-1]-bank[0]<85*scale:
                    continue
                pitch = np.median(np.diff(bank))
                lo = max(run.start+along, bank[0]-.92*pitch)
                hi = min(run.end+along, bank[-1]+.92*pitch)
                out.append((axis, Run(station, lo, hi, max(4*scale,run.width))))
    chosen = []
    for axis, run in sorted(out, key=lambda v:-v[1].length):
        if not any(a==axis and abs(other.station-run.station)<4*scale and
                   common_length(other,run)>.8*run.length for a,other in chosen):
            chosen.append((axis,run))
    return chosen


def split_at_ridges(rafters, ridges, scale):
    for item in rafters:
        b = item.box
        axis = int(b.height>b.width)
        start = b.y if axis else b.x
        end = start+max(b.width,b.height)
        cuts = []
        for ridge in ridges:
            r = ridge.box
            if (r.height>r.width)==axis:
                continue
            span = (r.y,r.y+r.height) if not axis else (r.x,r.x+r.width)
            cut = r.center[axis]
            if (span[0]-scale <= b.center[1-axis] <= span[1]+scale and
                    start+13*scale < cut < end-13*scale and all(abs(cut-p)>6*scale for p in cuts)):
                cuts.append(cut)
        if not cuts:
            yield item
            continue
        limits = [start, *sorted(cuts), end]
        for lo, hi in zip(limits, limits[1:]):
            box = Box(b.x, lo, b.width, hi-lo) if axis else Box(lo,b.y,hi-lo,b.height)
            yield Proposal("beam", box, item.score, item.evidence+" / terminates at labeled ridge", member=item.member)
