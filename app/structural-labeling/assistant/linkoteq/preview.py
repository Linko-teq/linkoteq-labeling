"""Render a legible, color-coded review overlay on the original PDF page."""

from contextlib import closing
from dataclasses import asdict
from hashlib import file_digest
from io import BytesIO
from math import ceil, floor, hypot
from pathlib import Path
from tempfile import NamedTemporaryFile

import numpy as np
import pypdfium2 as pdfium
from pypdf import PdfReader, PdfWriter
from pypdf.generic import RectangleObject
from reportlab.lib.colors import HexColor
from reportlab.lib.utils import ImageReader
from reportlab.pdfbase.pdfmetrics import stringWidth
from reportlab.pdfgen.canvas import Canvas

from .analyze import pdf_copy_restricted
from .geometry import Box, COLORS, LABELS, Proposal, duplicate
from .regionkit import json_bytes


INK = "#192a35"
MASONRY = "#3b9d64"
SHEARWALL = "#09713f"


def style_key(item):
    if item.repeated_framing:
        return "joist"
    if item.label != "wall":
        return item.label
    if "shearwall" in item.member.lower():
        return "shearwall"
    if "CMU" in item.member or "masonry" in item.member.lower():
        return "masonry"
    return "wall"


def box_style(key):
    if key == "joist":
        return "#cc5937", .18, .85
    if key == "masonry":
        return MASONRY, .25, .85
    if key == "shearwall":
        return SHEARWALL, .46, 1.35
    return COLORS[key], {"beam": .29, "column": .43, "wall": .33}[key], 1.45


def boundary(boxes):
    points = [point for box in boxes for point in box.corners()]
    xs, ys = zip(*points)
    return Box.corners_box(min(xs), min(ys), max(xs), max(ys))


def intersects(a, b, padding=0):
    return (a.x < b.x+b.width+padding and a.x+a.width+padding > b.x and
            a.y < b.y+b.height+padding and a.y+a.height+padding > b.y)


def fits(frame, page, margin):
    return (frame.x >= margin and frame.y >= margin and
            frame.x+frame.width <= page.width-margin and frame.y+frame.height <= page.height-margin)


def ink_density(page):
    image = page.image.convert("L")
    image.thumbnail((1700, 1700))
    ink = (np.asarray(image) < 185).astype(np.int32)
    integral = np.pad(ink, ((1, 0), (1, 0))).cumsum(axis=0, dtype=np.int32).cumsum(axis=1, dtype=np.int32)
    sx, sy = image.width/page.width, image.height/page.height

    def density(box):
        x0, y0 = max(0, floor(box.x*sx)), max(0, floor(box.y*sy))
        x1, y1 = min(image.width, ceil((box.x+box.width)*sx)), min(image.height, ceil((box.y+box.height)*sy))
        pixels = integral[y1,x1]-integral[y0,x1]-integral[y1,x0]+integral[y0,x0]
        return float(pixels)/max(1, (x1-x0)*(y1-y0))

    return density


def legend_entries(proposals):
    masonry = [item for item in proposals if style_key(item) == "masonry"]
    descriptions = {
        "beam": "Beams, headers and ledgers",
        "joist": "Joists and rafters (Beam)",
        "column": "Columns, posts and studs",
        "masonry": "Existing masonry walls" if all(item.member.startswith("Existing ") for item in masonry)
                   else "Masonry walls",
        "shearwall": "Shearwalls",
        "wall": "Wall segments" if any(p.label=="wall" and p.reference_id for p in proposals) else "Walls",
    }
    return [(key, title, count) for key, title in descriptions.items()
            if (count := sum(style_key(item) == key for item in proposals))]


def place_legend(page, plan, occupied, density, entries, font):
    heading = 1.12*font
    w = max(stringWidth(text, "Helvetica", font) for _, text, _ in entries) + 5.45*font
    h = (3.8+1.48*len(entries))*font
    nearby = [(plan.x+font + i*w/5, plan.y+font + j*h/5) for j in range(6) for i in range(5)]
    across_page = [(x, y) for y in np.linspace(font, max(font, page.height-h-font), 14)
                  for x in np.linspace(font, max(font, page.width-w-font), 16)]
    for positions in (nearby, across_page):
        options = []
        for x, y in positions:
            frame = Box(float(x), float(y), w, h)
            if (fits(frame, page, .5*font) and not any(intersects(frame, box, .45*font) for box in occupied)
                    and not any(intersects(frame, box, .16*font) for box in page.text_bounds)):
                area_ink = density(frame)
                distance = plan.distance(frame.center) + .25*abs(frame.y-plan.y)
                options.append((area_ink*page.width*1.6+distance, area_ink, frame))
        if options:
            _, area_ink, frame = min(options, key=lambda option: option[0])
            if area_ink <= .008 or positions is across_page and area_ink <= .026:
                return frame, heading
    return None, heading


def label_text(item, named_masonry):
    name = item.member
    key = style_key(item)
    if item.reference_id:
        return item.reference_id
    if key == "joist":
        return ""
    if key == "masonry" and item is not named_masonry:
        return ""
    if not name or name in {"Beam", "Column", "Wall", "Header support"} or name.startswith("Built-up stud"):
        return ""
    if key == "shearwall":
        return name.split()[0].upper()
    return name.upper().replace("HEADER", "HDR")


def leader_points(frame, box):
    x, y = frame.center
    bx = min(max(x, box.x), box.x+box.width)
    by = min(max(y, box.y), box.y+box.height)
    start_x = min(max(bx, frame.x), frame.x+frame.width)
    start_y = min(max(by, frame.y), frame.y+frame.height)
    return (start_x, start_y), (bx, by)


def place_labels(page, proposals, boxes, occupied, density, font):
    masonry = [item for item in proposals if style_key(item) == "masonry"]
    named_masonry = min(masonry, key=lambda item: (item.box.y, -item.box.width), default=None)
    # Place the identifiers of small bearing points before labeling longer members.
    ordered = sorted(zip(proposals, boxes), key=lambda pair: (pair[0].label != "column", pair[1].y, pair[1].x))
    labeled = set()
    for item, box in ordered:
        if item.reference_id in page.reference_anchors:
            continue
        if item.reference_id and item.reference_id in labeled:
            continue
        title = label_text(item, named_masonry)
        if not title:
            continue
        w = stringWidth(title, "Helvetica-Bold", font) + .54*font
        h = 1.23*font
        preferred = max(4, .53*font)
        choices = []
        for gap in (preferred, 1.08*font, 1.85*font, 2.68*font, 3.65*font):
            for fraction in (.5, .22, .78):
                x, y = box.x+fraction*box.width, box.y+fraction*box.height
                positions = [(x-w*a, box.y-h-gap) for a in (.5, .05, .95, -.22, 1.22)]
                if item is not named_masonry:
                    positions += [(x-w*a, box.y+box.height+gap) for a in (.5, .05, .95, -.22, 1.22)]
                    positions += [(xx, y-h*a) for xx in (box.x-w-gap, box.x+box.width+gap)
                                  for a in (.5, -.3, 1.3, -1.25, 2.25)]
                for x0, y0 in positions:
                    frame = Box(x0, y0, w, h)
                    if (not fits(frame, page, .28*font)
                            or any(intersects(frame, other, .22*font) for other in occupied)
                            or any(intersects(frame, other, .08*font) for other in page.text_bounds)):
                        continue
                    darkness = density(frame)
                    if darkness <= .027:
                        dx = max(box.x-x0-w, x0-box.x-box.width, 0)
                        dy = max(box.y-y0-h, y0-box.y-box.height, 0)
                        cost = hypot(dx, dy) + 12*darkness*font + abs(fraction-.5)*font
                        cost += .10 * hypot(frame.center[0]-x, frame.center[1]-y)
                        (sx, sy), (ex, ey) = leader_points(frame, box)
                        leader_area = Box(min(sx, ex)-.25, min(sy, ey)-.25, abs(ex-sx)+.5, abs(ey-sy)+.5)
                        clear_leader = not any(intersects(leader_area, other) for other in page.text_bounds)
                        choices.append((cost + (0 if clear_leader else 2*font), frame, clear_leader))
        if not choices:
            continue
        _, position, clear_leader = min(choices, key=lambda choice: choice[0])
        occupied.append(position)
        if item.reference_id:
            labeled.add(item.reference_id)
        yield item, box, title, position, clear_leader


def draw_text(canvas, height, x, baseline, text, font, size, color):
    canvas.setFont(font, size)
    canvas.setFillColor(HexColor(color))
    canvas.drawString(x, height-baseline, text)


def draw_legend(canvas, height, frame, heading, font, entries, caption):
    canvas.setStrokeColor(HexColor("#a6b4af"))
    canvas.setFillColor(HexColor("#ffffff"))
    canvas.setLineWidth(.8)
    canvas.roundRect(frame.x, height-frame.y-frame.height, frame.width, frame.height,
                     .28*font, stroke=1, fill=1)
    x = frame.x+.82*font
    draw_text(canvas, height, x, frame.y+1.32*font, "STRUCTURAL LABELS", "Helvetica-Bold", heading, INK)
    draw_text(canvas, height, x, frame.y+2.52*font, caption,
              "Helvetica", .84*font, "#455c65")
    for index, (key, title, count) in enumerate(entries):
        y = frame.y+(4.13+1.48*index)*font
        color, alpha, _ = box_style(key)
        canvas.saveState()
        canvas.setStrokeColor(HexColor(color))
        canvas.setFillColor(HexColor(color))
        canvas.setFillAlpha(alpha)
        canvas.rect(x, height-y-.05*font, 1.2*font, .78*font, stroke=1, fill=1)
        canvas.restoreState()
        draw_text(canvas, height, x+1.74*font, y, title, "Helvetica", font, INK)
        canvas.setFont("Helvetica-Bold", font)
        canvas.setFillColor(HexColor(color))
        canvas.drawRightString(frame.x+frame.width-.84*font, height-y, str(count))


def draw_box(canvas, item, height, scale):
    color, alpha, width = box_style(style_key(item))
    corners = item.box.corners()
    canvas.saveState()
    canvas.setStrokeColor(HexColor(color))
    canvas.setFillColor(HexColor(color))
    canvas.setFillAlpha(alpha)
    canvas.setStrokeAlpha(.78 if style_key(item) == "masonry" else .96)
    stroke = max(.48, width*scale)
    if style_key(item) == "joist":
        stroke = min(stroke, .32*min(item.box.width, item.box.height))
    canvas.setLineWidth(stroke)
    path = canvas.beginPath()
    x, y = corners[0]
    path.moveTo(x, height-y)
    for x, y in corners[1:]:
        path.lineTo(x, height-y)
    path.close()
    canvas.drawPath(path, stroke=1, fill=1)
    canvas.restoreState()


def draw_member(canvas, height, item, box, text, frame, font, clear_leader):
    color = box_style(style_key(item))[0]
    canvas.saveState()
    if clear_leader:
        (sx, sy), (ex, ey) = leader_points(frame, box)
        canvas.setLineWidth(max(.48, font*.052))
        canvas.setStrokeAlpha(.62)
        canvas.setStrokeColor(HexColor(color))
        canvas.line(sx, height-sy, ex, height-ey)
    canvas.setFillColor(HexColor("#ffffff"))
    canvas.setFillAlpha(.94)
    canvas.roundRect(frame.x, height-frame.y-frame.height, frame.width, frame.height, .13*font, stroke=0, fill=1)
    canvas.restoreState()
    draw_text(canvas, height, frame.x+.27*font, frame.y+.94*font, text, "Helvetica-Bold", font, color)


def reference_labels(page, proposals, legend, density, font, anchors=None):
    """Prefer the reference's tag locations and make room for tags from the other view."""
    occupied = [legend] if legend else []
    for key, (x,y) in (page.reference_anchors if anchors is None else anchors).items():
        items = [p for p in proposals if p.reference_id==key]
        if not items:
            continue
        item = min(items,key=lambda p:p.box.distance((x,y)))
        w,h = stringWidth(key,"Helvetica-Bold",font)+font*.63,1.22*font
        choices = []
        for dx,dy in [(0,0),(-1,0),(1,0),(0,-1),(0,1),(-1,-1),(1,-1),(-1,1),(1,1),
                      (-2,0),(2,0),(0,-2),(0,2),(-2,-1),(2,1),(-1,-2),(1,2)]:
            frame = Box(x-w/2+dx*w*.75, y-h/2+dy*h*1.23, w, h)
            if not fits(frame,page,.2*font):
                continue
            conflict = sum(intersects(frame,other,.14*font) for other in occupied)
            cost = 100*conflict + .45*abs(dx)+.42*abs(dy)+2*density(frame)
            choices.append((cost,frame))
        if not choices:
            continue
        frame = min(choices,key=lambda pair:pair[0])[1]
        # Attach to the nearest point on the oriented member, including sloping valleys.
        corners = np.asarray(item.box.corners())
        def closest(a,b):
            v=b-a
            return a+np.clip((np.asarray(frame.center)-a)@v/(v@v),0,1)*v
        tip = min((closest(a,b) for a,b in zip(corners,np.roll(corners,-1,axis=0))),
                  key=lambda point:hypot(point[0]-frame.center[0],point[1]-frame.center[1]))
        target=Box(tip[0]-.05,tip[1]-.05,.1,.1)
        occupied.append(frame)
        yield item,target,key,frame


def overlay(page, proposals, caption=None):
    buffer = BytesIO()
    canvas = Canvas(buffer, pagesize=(page.width, page.height), pageCompression=1)
    if not proposals:
        canvas.showPage()
        canvas.save()
        return buffer.getvalue(), None
    boxes = [boundary([item.box]) for item in proposals]
    plan = boundary(boxes)
    font = min(19, max(5, min(page.width/138, page.height/90)))
    density = ink_density(page)
    occupied = boxes.copy()
    entries = legend_entries(proposals)
    legend, heading = place_legend(page, plan, occupied, density, entries, font*.9)
    if legend:
        occupied.append(legend)
    layers = {"joist": 0, "masonry": 1, "wall": 1, "shearwall": 1, "beam": 2, "column": 3}
    for item in sorted(proposals, key=lambda item: layers[style_key(item)]):
        draw_box(canvas, item, page.height, font/19)
    if legend:
        draw_legend(canvas, page.height, legend, heading, font*.9, entries,
                    caption or f"{len(proposals)} proposals for review")
    for item,target,key,frame in reference_labels(page,proposals,legend,density,font*.76):
        draw_member(canvas,page.height,item,target,key,frame,font*.76,True)
        occupied.append(frame)
    for item, box, title, position, clear_leader in place_labels(page, proposals, boxes, occupied, density, font):
        draw_member(canvas, page.height, item, box, title, position, font, clear_leader)
    canvas.showPage()
    canvas.save()
    visible = boundary(occupied)
    padding = max(2*font, .11*max(visible.width, visible.height))
    zoom = Box.corners_box(max(0, visible.x-padding), max(0, visible.y-1.42*padding),
                           min(page.width, visible.x+visible.width+2.03*padding),
                           min(page.height, visible.y+visible.height+padding))
    # Avoid slicing drawing notes at the crop edge when a small expansion includes them.
    crossing = [box for box in page.text_bounds if intersects(box, zoom)
                and not all(zoom.distance(point) == 0 for point in box.corners())]
    if crossing:
        padded_text = [Box(box.x-3, box.y-3, box.width+6, box.height+6) for box in crossing
                       if box.width < padding*2 and box.height < padding*2]
        expanded = boundary([zoom, *padded_text])
        zoom = Box.corners_box(max(0, expanded.x), max(0, expanded.y),
                               min(page.width, expanded.x+expanded.width),
                               min(page.height, expanded.y+expanded.height))
    return buffer.getvalue(), zoom


def compose(page, stream):
    buffer = BytesIO()
    with page.source.open("rb") as handle:
        original = PdfReader(handle)
        result = PdfWriter()
        result.pdf_header = max("%PDF-1.4", original.pdf_header)
        target = result.add_page(original.pages[page.number-1])
        target.transfer_rotation_to_content()
        left = max(float(target.cropbox.left), float(target.mediabox.left))
        bottom = max(float(target.cropbox.bottom), float(target.mediabox.bottom))
        bounds = (left, bottom, left+page.width, bottom+page.height)
        target.mediabox = RectangleObject(bounds)
        target.cropbox = RectangleObject(bounds)
        target.merge_translated_page(PdfReader(BytesIO(stream)).pages[0], tx=left, ty=bottom)
        result.write(buffer)
    return buffer.getvalue()


def render_only_preview(page, stream):
    # Use the already displayed page for PNG previews of a restricted source.
    # The temporary composition is never offered as a replacement source PDF.
    base = BytesIO()
    canvas = Canvas(base, pagesize=(page.width, page.height))
    canvas.drawImage(ImageReader(page.image), 0, 0, page.width, page.height)
    canvas.save()
    writer = PdfWriter(clone_from=PdfReader(base))
    writer.pages[0].merge_page(PdfReader(BytesIO(stream)).pages[0])
    buffer = BytesIO()
    writer.write(buffer)
    return buffer.getvalue()


def approved_markup(page):
    items = [Proposal(label, box, 0, "Existing label", status="approved") for label, box in page.existing]
    for proposal in page.proposals:
        if proposal.status != "approved":
            continue
        matches = [item for item in items if duplicate(item.box, proposal.box)]
        if any(item.label != proposal.label for item in matches):
            raise ValueError(f"Page {page.number} has overlapping boxes with different labels. Review those boxes.")
        if not matches:
            items.append(proposal)
    if any(item.label not in LABELS or not item.box.inside(page.width, page.height) for item in items):
        raise ValueError(f"Page {page.number} has a markup box outside the page or with an invalid label.")
    return items


def merge_markup(target, page, stream):
    """Map the displayed overlay back to the source crop, preserving page rotation."""
    crop, media = target.cropbox, target.mediabox
    left = float(max(crop.left, media.left))
    bottom = float(max(crop.bottom, media.bottom))
    right = float(min(crop.right, media.right))
    top = float(min(crop.top, media.top))
    width, height = right-left, top-bottom
    rotation = target.rotation % 360
    if rotation in (90, 270):
        width, height = height, width
    sx, sy = width/page.width, height/page.height
    transform = {
        0: (sx, 0, 0, sy, left, bottom),
        90: (0, sx, -sy, 0, right, bottom),
        180: (-sx, 0, 0, -sy, right, top),
        270: (0, -sx, sy, 0, left, top),
    }[rotation]
    target.merge_transformed_page(PdfReader(BytesIO(stream)).pages[0], transform)


def write_approved_pdf(pages, output):
    """Save a copy of one source PDF with its approved markup drawn onto each reviewed page."""
    if not pages:
        raise ValueError("Open a drawing PDF first.")
    first = pages[0]
    if any((page.source, page.sha256) != (first.source, first.sha256) for page in pages):
        raise ValueError("Export pages from the same drawing version together.")
    output = Path(output).resolve()
    if output == first.source.resolve():
        raise ValueError("Choose a different filename to preserve the original PDF.")
    if len({page.number for page in pages}) != len(pages):
        raise ValueError("Export each reviewed page of the drawing once.")
    temp_path = None
    count = 0
    try:
        with first.source.open("rb") as source:
            if file_digest(source, "sha256").hexdigest() != first.sha256:
                raise ValueError("The original PDF changed after review. Reopen it to review the current version.")
            source.seek(0)
            reader = PdfReader(source)
            if pdf_copy_restricted(reader):
                raise ValueError("This source restricts copying or changes. Use an authorized editable PDF to export markup.")
            writer = PdfWriter(clone_from=reader)
            writer.pdf_header = max("%PDF-1.4", writer.pdf_header)
            for page in pages:
                items = approved_markup(page)
                if not items:
                    continue
                existing = len(page.existing)
                caption = f"{len(items)-existing} approved"
                if existing:
                    caption += f", {existing} existing"
                stream, _ = overlay(page, items, caption)
                merge_markup(writer.pages[page.number-1], page, stream)
                count += len(items)
            if not count:
                raise ValueError("Approve at least one box or load existing labels before exporting.")
            with NamedTemporaryFile(dir=output.parent, suffix=".tmp", delete=False) as temp:
                temp_path = Path(temp.name)
                writer.write(temp)
        temp_path.replace(output)
    finally:
        if temp_path is not None:
            temp_path.unlink(missing_ok=True)
    return count


def write_preview(page, output, include_pdf=False):
    items = [item for item in page.proposals if item.status != "rejected"]
    if not all(item.box.inside(page.width, page.height) for item in items):
        raise ValueError("A preview rectangle crosses the displayed page.")
    stream, zoom = overlay(page, items)
    document = render_only_preview(page, stream) if page.restricted_pdf else compose(page, stream)
    output.mkdir(parents=True, exist_ok=False)
    with pdfium.PdfDocument(document) as pdf, closing(pdf[0]) as annotated:
        with closing(annotated.render(scale=page.image.width/page.width)) as bitmap:
            bitmap.to_pil().save(output/"preview.png")
        if zoom and zoom.width < page.width*.96 and zoom.height < page.height*.96:
            crop = (zoom.x, page.height-zoom.y-zoom.height, page.width-zoom.x-zoom.width, zoom.y)
            with closing(annotated.render(scale=min(3, 2050/zoom.width), crop=crop)) as bitmap:
                bitmap.to_pil().save(output/"detail.png")
    if include_pdf and not page.restricted_pdf:
        (output/"preview.pdf").write_bytes(document)
    data = {
        "source": page.source.name, "sourceSha256": page.sha256, "page": page.number,
        "displayWidthPt": page.width, "displayHeightPt": page.height, "pdfRotation": page.rotation,
        "notes": page.notes, "callouts": page.callouts,
        "proposals": [asdict(item) for item in page.proposals],
    }
    (output/"proposals.json").write_bytes(json_bytes(data))
