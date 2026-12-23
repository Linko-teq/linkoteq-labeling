"""Read scanned plan text with the installed Windows OCR engine."""

import json
from math import ceil, cos, sin, radians
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory

import cv2
import numpy as np

from .geometry import Box


def rotate_view(gray, angle, scale=1.0):
    height, width = gray.shape
    c, s = abs(cos(radians(angle))), abs(sin(radians(angle)))
    rotated_width, rotated_height = width*c + height*s, width*s + height*c
    size = ceil(rotated_width*scale), ceil(rotated_height*scale)
    matrix = cv2.getRotationMatrix2D((width/2, height/2), angle, scale)
    matrix[:, 2] += [(size[0]-width)/2, (size[1]-height)/2]
    normalized = cv2.warpAffine(gray, matrix, size, flags=cv2.INTER_CUBIC, borderValue=255)
    return normalized, cv2.invertAffineTransform(matrix)


def recognition_view(gray, angle):
    size = max(gray.shape) if angle % 90 == 0 else sum(gray.shape)*.74
    scale = min(1.6, 5800 / size)
    normalized, inverse = rotate_view(gray, angle, scale)
    # Printed plans often use near-white strokes. Strengthen their contrast for OCR.
    normalized = cv2.addWeighted(normalized, 1.65, normalized, 0, -165)
    return normalized, inverse, scale


def join_words(words):
    parts = []
    for word in sorted(words, key=lambda item: item["x"]):
        if parts:
            prev = parts[-1][-1]
            gap = word["x"]-prev["x"]-prev["w"]
            if gap < max(10, 1.2*max(word["h"], prev["h"])):
                parts[-1].append(word)
                continue
        parts.append([word])
    return parts


def read_scan_text(gray, angles, offset=(0, 0), *, individual_words=False):
    interpreter = shutil.which("powershell.exe")
    if not interpreter:
        raise OSError("Windows OCR is unavailable.")
    command = Path(__file__).with_name("windows_ocr.ps1").read_text(encoding="utf-8")
    views = {}
    with TemporaryDirectory(prefix="linkoteq-ocr-") as temp:
        for n, angle in enumerate(angles):
            image, inverse, scale = recognition_view(gray, angle)
            name = f"view-{n}.png"
            success, encoded = cv2.imencode(".png", image)
            if not success:
                raise ValueError("Could not prepare the drawing for local OCR.")
            Path(temp, name).write_bytes(encoded.tobytes())
            views[name] = (inverse, scale, angle)
        result = subprocess.run([interpreter, "-NoProfile", "-NonInteractive", "-Command", command],
                                env={**os.environ, "LINKOTEQ_OCR_INPUT_DIRECTORY": temp},
                                capture_output=True, encoding="utf-8", errors="replace", timeout=120,
                                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        if result.returncode:
            raise OSError("Windows OCR could not read the page. Check that English OCR is installed.")
        recognized = json.loads(result.stdout)
    spans = []
    for view in recognized:
        inverse, scale, angle = views[view["name"]]
        ocr_angle = float(view["angle"] or 0)
        unskew = cv2.getRotationMatrix2D((view["width"]/2, view["height"]/2), -ocr_angle, 1)
        for line in view["lines"]:
            parts = [[word] for word in line["words"]] if individual_words else join_words(line["words"])
            for part in parts:
                x0 = min(word["x"] for word in part)
                y0 = min(word["y"] for word in part)
                x1 = max(word["x"] + word["w"] for word in part)
                y1 = max(word["y"] + word["h"] for word in part)
                width, height = (x1-x0)/scale, (y1-y0)/scale
                if min(width, height) <= 0:
                    continue
                view_center = unskew @ np.array([(x0+x1)/2, (y0+y1)/2, 1])
                cx, cy = inverse @ np.array([*view_center, 1]) + offset
                text = " ".join(word["text"] for word in part)
                spans.append((text, Box(cx-width/2, cy-height/2, width, height, angle+ocr_angle)))
    return spans


def ridge_words(gray, candidates, scale, known_ridge):
    """Read the printed identifiers beside candidate ridges at member scale."""
    import re

    snippets = []
    for axis, run in candidates:
        width = min(round(680*scale), round(run.length)+2)
        height = max(24, round(47*scale))
        for along in np.linspace(run.start+width/2, run.end-width/2,
                                 max(1,ceil(run.length/(width*.78)))):
            center = (run.station, along) if axis else (along, run.station)
            patch = cv2.getRectSubPix(gray, (height,width) if axis else (width,height), center)
            if axis:
                snippets.extend((cv2.rotate(patch, rotation), axis, run, along, sign) for rotation, sign in
                                [(cv2.ROTATE_90_CLOCKWISE,-1), (cv2.ROTATE_90_COUNTERCLOCKWISE,1)])
            else:
                snippets.append((patch, axis, run, along, 1))
    snippets.sort(key=lambda s: s[-1])
    panels = []
    templates = []
    for first in range(0, len(snippets), 12):
        group = snippets[first:first+12]
        cell_w = max(patch.shape[1] for patch,*_ in group)+24
        cell_h = max(patch.shape[0] for patch,*_ in group)+22
        panel = np.full((ceil(len(group)/2)*cell_h, 2*cell_w), 255, np.uint8)
        for i,(patch,*_) in enumerate(group):
            x,y = i%2*cell_w+10, i//2*cell_h+10
            panel[y:y+patch.shape[0], x:x+patch.shape[1]] = patch
        ink = 255-panel
        rules = np.maximum(cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((1,30),np.uint8)),
                           cv2.morphologyEx(ink, cv2.MORPH_OPEN, np.ones((17,1),np.uint8)))
        clean = np.maximum(ink.astype(float)-rules*.96, ink*.10)
        clean = np.minimum(255, clean*3.6).astype(np.uint8)
        panels.append((clean, group, cell_w, cell_h))
        if len(templates)>=3:
            continue
        factor = 2
        printed = cv2.resize(np.where(clean>85, 0, 255).astype(np.uint8),None,fx=factor,fy=factor,
                             interpolation=cv2.INTER_CUBIC)
        for value, b in read_scan_text(printed, (0,), individual_words=True):
            word = value.strip(" .")
            if (not re.fullmatch(r"RID[G6]E", word, re.I)
                    and not (known_ridge and re.fullmatch(r"R[IJ]?DGE|NDGE", word, re.I))) or abs(b.rotation)>5:
                continue
            box = b.scale(1/factor)
            x,y = max(0,round(box.x)-1),max(0,round(box.y)-1)
            crop = clean[y:round(box.y+box.height)+1,x:round(box.x+box.width)+1]
            if 15*scale <= box.width <= 75*scale and crop.size:
                templates.append(crop.copy())
    # Match the locally recognized word in the same drawing's lettering. A
    # standalone OCR token can then identify identical labels interrupted by rafters.
    for panel, group, cell_w, cell_h in panels:
        for i,(patch, axis, run, along, sign) in enumerate(group):
            x,y = i%2*cell_w+10, i//2*cell_h+10
            region = panel[y:y+patch.shape[0],x:x+patch.shape[1]]
            for template in templates:
                if any(a>b for a,b in zip(template.shape, region.shape)):
                    continue
                corr = cv2.matchTemplate(region, template, cv2.TM_CCOEFF_NORMED)
                _, quality, _, point = cv2.minMaxLoc(corr)
                if quality < .73:
                    continue
                dx = point[0]+template.shape[1]/2-patch.shape[1]/2
                dy = point[1]+template.shape[0]/2-patch.shape[0]/2
                if abs(dy)<=16*scale:
                    yield axis, run, along+sign*dx, abs(dy), template.shape[1], "RIDGE"
                    break
