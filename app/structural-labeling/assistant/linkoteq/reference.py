"""Apply locally registered reference traces on the exact source PDF and page."""

from dataclasses import replace
from math import atan2, degrees, hypot
from pathlib import Path
from uuid import uuid4
import json
import re

from .framing import section_joists, split_at_ridges
from .geometry import Box, Proposal


LIBRARY = Path(__file__).with_name("reference_data")


def load_reference(page, library=LIBRARY):
    path = library/f"{page.sha256}-p{page.number}.json"
    if not path.is_file():
        return None
    data = json.loads(path.read_text(encoding="utf-8"))
    if (data["sourceSha256"] != page.sha256 or data["page"] != page.number or
            max(abs(a-b) for a,b in zip(data["size"], (page.width,page.height))) > .01):
        return None
    return data


def member_kind(key, description):
    if key[0]=="R":
        return "beam", "Doubled hip rafter"
    if key[0]=="C":
        return "column", "Steel column" if re.search(r"pipe|lally|steel", description, re.I) else "Post"
    if key[0]=="W":
        return "wall", "Wall trace"
    if key[0] in "HGT":
        return "beam", {"H":"Header", "G":"Ledger", "T":"Trimmer"}[key[0]]
    for pattern,name in [(r"ridge board","Ridge board"),(r"ridge","Ridge beam"),(r"valley","Valley beam"),
                         (r"hip beam","Hip beam"),(r"drop|dropped","Dropped beam"),(r"transfer","Transfer beam")]:
        if re.search(pattern,description,re.I):
            return "beam", name
    return "beam", "Beam"


def trace_box(points, width):
    x,y,u,v = points
    dx,dy = u-x,v-y
    length = hypot(dx,dy)
    if length<.15:
        return None
    if abs(dx)<.1:
        return Box((x+u-width)/2,min(y,v),width,abs(dy))
    if abs(dy)<.1:
        return Box(min(x,u),(y+v-width)/2,abs(dx),width)
    return Box((x+u-length)/2,(y+v-width)/2,length,width,(degrees(atan2(dy,dx))+90)%180-90)


def supported_secondary(items, marks, zones, margin):
    import cv2
    import numpy as np
    polygons = [np.asarray(zone,np.float32) for zone in zones]
    roof_junctions = [p.box for p in marks if p.member in {"Hip beam","Valley beam","Ridge beam","Ridge board"}]
    for item in items:
        b = item.box
        axis = int(b.height>b.width)
        start = b.y if axis else b.x
        end = start+max(b.width,b.height)
        samples = np.linspace(start,end,max(9,round((end-start)/margin)+1))
        points = [(b.center[0],d) if axis else (d,b.center[1]) for d in samples]
        distances = np.array([max(cv2.pointPolygonTest(poly,pt,True) for poly in polygons) for pt in points])
        inside = samples[distances >= -margin]
        # Reference zones sometimes cover only a representative part of a slope.
        # A drawn jack ending on a tagged valley or hip also has direct support.
        if len(inside)<2 and not (item.member=="Roof rafter" and any(
                junction.distance(endpoint)<margin for junction in roof_junctions for endpoint in (points[0],points[-1]))):
            continue
        if len(inside) and item.member=="Floor joist":
            bearing_stations = [p.box.center[axis] for p in marks if p.label in ("wall","beam")
                                and p.box.rotation==0 and (p.box.height>p.box.width)!=axis
                                and abs(b.center[1-axis]-p.box.center[1-axis])<=max(p.box.width,p.box.height)/2]
            if distances[0]<-2.8*margin:
                bearings = [v for v in bearing_stations if start+margin<v<end and abs(v-inside[0])<3*margin]
                if bearings:
                    start=min(bearings,key=lambda v:abs(v-inside[0]))
            if distances[-1]<-2.8*margin:
                bearings = [v for v in bearing_stations if start<v<end-margin and abs(v-inside[-1])<3*margin]
                if bearings:
                    end=min(bearings,key=lambda v:abs(v-inside[-1]))
            if end-start<margin:
                continue
            b=Box(b.x,start,b.width,end-start) if axis else Box(start,b.y,end-start,b.height)
        yield replace(item,box=b)


def reference_markup(page, data, automatic):
    """The register supplies primary members. Drawing strokes supply each secondary member."""
    marks = []
    matches = [item.box for item in automatic if item.label=="column"]
    for entry in data["members"]:
        key, description = entry["id"], entry["description"]
        if "anchor" in entry:
            page.reference_anchors[key] = tuple(entry["anchor"])
        label, kind = member_kind(key, description)
        evidence = f"Marked reference p. {entry['referencePage']}, {key}. {description}"
        section = entry.get("view") == "section"
        if section:
            kind = {"column":"Support station (section)", "beam":"Steel roof beam (section)",
                    "wall":"Cripple wall (section)"}[label]
        if label=="column":
            cx,cy,size = entry["point"]
            if section:
                marks.append(Proposal(label,Box(cx-size/2,cy-size/2,size,size),.62,
                    evidence+" / location marker only. Verify the support type and extent.",
                    member=kind,reference_id=key))
                continue
            nearby = [b for b in matches if hypot(b.center[0]-cx,b.center[1]-cy) <= size*.55]
            b = min(nearby, key=lambda b:hypot(b.center[0]-cx,b.center[1]-cy),default=None)
            box = b if b else Box(cx-size/2,cy-size/2,size,size)
            marks.append(Proposal(label,box,.94 if b else .82,evidence+
                (" / matched post symbol" if b else " / box width estimated from the location marker"),
                member=kind,reference_id=key))
        else:
            if label=="wall" and not section:
                evidence += " / check bearing status against the structural callouts"
            for segment in entry["segments"]:
                b = trace_box(segment,entry["width"])
                if b:
                    detail = (" / registered footprint of the section symbol" if section and label=="beam"
                              else " / width estimated around the registered centerline")
                    marks.append(Proposal(label,b,.73 if label=="wall" else .90,evidence+detail,
                                          member=kind,reference_id=key))
    if data.get("scope")=="hip assemblies":
        hips=sum(p.member=="Doubled hip rafter" for p in marks)
        page.notes.append(f"Matched {hips} numbered hip assemblies to the factory roof panel in "
                          f"{data['referenceName']}. Each drawn field or jack rafter is a separate Beam.")
        if any(e.get("view")=="section" for e in data["members"]):
            page.notes.append("Section boxes show another view of the framing. Section support markers identify locations. "
                              "Check their member type and extent before approving a Column label.")
        if data.get("sectionJoistZones"):
            import numpy as np
            gray=np.asarray(page.image.convert("L"))
            sx,sy=page.image.width/page.width,page.image.height/page.height
            for zone in data["sectionJoistZones"]:
                bounds=np.array(zone["box"])*[sx,sy,sx,sy]
                cuts=list(section_joists(gray,bounds))
                if not cuts:
                    page.notes.append(f"Section zone {zone['id']} has a joist callout without a row of separately "
                                      "identifiable cuts. Check the extent in section.")
                for cut in cuts:
                    box=Box(cut.x/sx,cut.y/sy,cut.width/sx,cut.height/sy)
                    marks.append(Proposal("beam",box,.86,
                        f"Section, reference p. {zone['referencePage']}, zone {zone['id']} / individually "
                        "drawn joist cross-section between the section outlines",member="Section joist"))
        return [*marks,*(p for p in automatic if p.member!="Doubled hip rafter")]
    secondary = [item for item in automatic if item.repeated_framing]
    if data.get("framingZones"):
        secondary = list(supported_secondary(secondary,marks,data["framingZones"],min(page.width,page.height)*.006))
    ridges = [p for p in marks if p.member in {"Ridge beam","Ridge board"} and p.box.rotation==0]
    if ridges:
        secondary = list(split_at_ridges(secondary,ridges,page.width/3500))
    # A joist or rafter centerline can land on a tagged trimmer, girder or wall.
    # Drop the duplicate portion and retain any clearly separate span beyond it.
    result = []
    for item in secondary:
        box = item.box
        axis = int(box.height>box.width)
        lo = box.y if axis else box.x
        hi = lo+max(box.width,box.height)
        spans = [(lo,hi)]
        for mark in marks:
            b = mark.box
            if (mark.label=="column" or abs(b.rotation-box.rotation)>.5 or
                    (b.height>b.width)!=axis or abs(b.center[1-axis]-box.center[1-axis]) >
                    .5*min(b.width,b.height)+.35*min(box.width,box.height)):
                continue
            start = b.y if axis else b.x
            end = start+max(b.width,b.height)
            rem = []
            for a,z in spans:
                if min(end,z)-max(start,a) < max(1,.64*min(z-a,end-start)):
                    rem.append((a,z))
                else:
                    if start-a>max(3,2*min(box.width,box.height)):
                        rem.append((a,start))
                    if z-end>max(3,2*min(box.width,box.height)):
                        rem.append((end,z))
            spans = rem
        for a,z in spans:
            segment = Box(box.x,a,box.width,z-a) if axis else Box(a,box.y,z-a,box.height)
            result.append(replace(item,box=segment,id=str(uuid4())))
    page.notes.append(f"Matched {len(data['members'])} numbered items to the identical scan in "
                      f"{data['referenceName']}. Wall trace widths and bearing status need review.")
    return [*marks,*result]
